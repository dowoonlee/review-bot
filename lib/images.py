"""Bot-run image builds for a PR whose product is a Dockerfile.

The validation sandbox has no Docker daemon, so a test command can never build an
image. Here the bot itself builds the head's Dockerfile on the host daemon and then
runs the planner's check inside the result with no network. The plan only declares
paths and build arguments: nothing it writes reaches a host shell, the build context
is a `git archive` of the head piped to the builder, and the host's registry logins
are not passed on. Off unless `runtime.imageBuild.enabled` is set for the repository,
because the Dockerfile's RUN steps execute with network access and outside the
sandbox's memory and capability limits.
"""
import json
import os
import posixpath
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from lib import resources, vulnscan

_PATH = re.compile(r'[A-Za-z0-9._@+-]+(/[A-Za-z0-9._@+-]+)*')
_ARG = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_REFERENCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/:@-]*')
_FROM = re.compile(r'^[ \t]*FROM[ \t]+((?:--\S+[ \t]+)*)(\S+)(?:[ \t]+AS[ \t]+(\S+))?', re.I | re.M)
_HEREDOC = re.compile(r'(?<!<)<<(-?)[ \t]*([\'"]?)([A-Za-z_][A-Za-z0-9_.-]*)\2')
# The builder could not get what it needs from outside; says nothing about the Dockerfile.
_UNREACHABLE = re.compile(
    r'pull access denied|unauthorized|authentication required|denied: requested access'
    r'|failed to resolve source metadata|manifest unknown|not found: manifest|no such host'
    r'|i/o timeout|TLS handshake timeout|connection refused|connection reset|certificate verify failed'
    r'|x509: certificate|toomanyrequests|Temporary failure in name resolution|Could not resolve host'
    r'|EAI_AGAIN|ENOTFOUND|ETIMEDOUT|Cannot connect to the Docker daemon|no space left on device', re.I)
CA_PATH = '/etc/review-bot-ca.pem'
CA_VARIABLES = ('SSL_CERT_FILE', 'CURL_CA_BUNDLE', 'PIP_CERT', 'REQUESTS_CA_BUNDLE',
                'NODE_EXTRA_CA_CERTS', 'CARGO_HTTP_CAINFO')
MAX_BASES = 2


class PlanError(ValueError):
    """The declaration cannot be built as written; the planner has to change it."""


class Unavailable(Exception):
    """The host could not build or pull; the image stays unverified."""


def settings(cfg):
    return (cfg or {}).get('imageBuild') or {}


def enabled(cfg):
    return bool(settings(cfg).get('enabled'))


def _path(value, what, root=False):
    if value == '.' and root:
        return value
    if (not isinstance(value, str) or not _PATH.fullmatch(value) or value.startswith('-')
            or any(part in ('.', '..') for part in value.split('/'))):
        raise PlanError('%s 는 저장소 기준 상대 경로여야 합니다: %r' % (what, value))
    return value


def _inside(dockerfile, context):
    if context == '.':
        return dockerfile
    if not dockerfile.startswith(context + '/'):
        raise PlanError('Dockerfile 은 빌드 컨텍스트 안에 있어야 합니다: %s (context=%s)' % (dockerfile, context))
    return dockerfile[len(context) + 1:]


def validate(test):
    """Reject a declaration that is not plain paths and plain build arguments."""
    image = test.get('image')
    if not isinstance(image, dict):
        raise PlanError('image 는 객체여야 합니다')
    unknown = set(image) - {'dockerfile', 'context', 'buildArgs', 'bases', 'user'}
    if unknown:
        raise PlanError('image 에 모르는 키가 있습니다: ' + ', '.join(sorted(unknown)))
    _inside(_path(image.get('dockerfile'), 'image.dockerfile'), _path(image.get('context'), 'image.context', root=True))
    arguments = image.get('buildArgs') or {}
    if not isinstance(arguments, dict) or any(
            not isinstance(k, str) or not _ARG.fullmatch(k) or not isinstance(v, str) or len(v) > 300
            or re.search(r'[\x00-\x1f]', v) for k, v in arguments.items()):
        raise PlanError('image.buildArgs 는 이름→한 줄 문자열 객체여야 합니다')
    bases = image.get('bases') or []
    if not isinstance(bases, list) or len(bases) > MAX_BASES:
        raise PlanError('image.bases 는 최대 %d개의 배열입니다' % MAX_BASES)
    for base in bases:
        if not isinstance(base, dict) or set(base) - {'arg', 'dockerfile', 'context', 'buildArgs'}:
            raise PlanError('image.bases 항목은 arg, dockerfile, context(, buildArgs) 입니다')
        if not isinstance(base.get('arg'), str) or not _ARG.fullmatch(base['arg']) or base['arg'] in arguments:
            raise PlanError('image.bases[].arg 는 buildArgs 와 겹치지 않는 build-arg 이름이어야 합니다')
        validate({'image': {k: base.get(k) for k in ('dockerfile', 'context', 'buildArgs') if k in base}})
    user = image.get('user', '1000:1000')
    if not isinstance(user, str) or not re.fullmatch(r'\d{1,6}(:\d{1,6})?', user):
        raise PlanError('image.user 는 숫자 uid[:gid] 입니다')
    if test.get('requires') or test.get('report') or test.get('requiredCases'):
        raise PlanError('image 항목에는 requires·report·requiredCases 를 쓸 수 없습니다')


def dockerfiles(test):
    image = test.get('image') or {}
    return [image.get('dockerfile')] + [b.get('dockerfile') for b in image.get('bases') or [] if isinstance(b, dict)]


def _instruction_starts(text):
    """The lines that begin an instruction: no heredoc body, no continuation line.

    A script written into the image is not Dockerfile text. co#13942 writes a Python file
    with `from fastmcp.client.transports.http import ...` in a heredoc; read as a FROM, it
    became a base image to pull and the build never started.
    """
    pending, continued = [], False
    for line in text.splitlines():
        if pending:
            strip_tabs, word = pending[0]
            if (line.lstrip('\t') if strip_tabs else line) == word:
                pending.pop(0)
            continue
        if not line.strip() or line.lstrip().startswith('#'):
            continue  # Neither ends a continued instruction.
        if not continued:
            yield line
        pending = [(bool(dash), word) for dash, _, word in _HEREDOC.findall(line)]
        continued = line.rstrip().endswith(('\\', '`')) and not pending


def external_bases(text):
    """Image references the Dockerfile pulls: not an earlier stage, scratch or an ARG."""
    stages, found = set(), []
    for _, reference, name in _FROM.findall('\n'.join(_instruction_starts(text))):
        if (reference.lower() not in stages and reference.lower() != 'scratch' and '$' not in reference
                and _REFERENCE.fullmatch(reference) and reference not in found):
            found.append(reference)
        if name:
            stages.add(name.lower())
    return found


def ca_bundle(cfg):
    """The configured extra CA after the host's roots, or None when none is configured."""
    if not (cfg or {}).get('caBundle'):
        return None
    extra = Path(cfg['caBundle']).expanduser().read_bytes()
    for candidate in ('/etc/ssl/cert.pem', ssl.get_default_verify_paths().cafile):
        if candidate and Path(candidate).is_file():
            return Path(candidate).read_bytes() + b'\n' + extra
    return extra


class _Session:
    """One image test: its logs, its tags and the Docker configuration it runs with."""

    def __init__(self, directory, cfg, live):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.cfg, self.live = cfg, live
        self.step = len(list(self.directory.glob('*.log')))
        self.identity = uuid.uuid4().hex[:16]
        self.tags, self.count = [], 0
        self.owner = resources.owner()
        self.work = Path(tempfile.mkdtemp(prefix='work-', dir=str(self.directory)))
        self.environment = dict(os.environ, DOCKER_CONFIG=str(self._docker_config()), DOCKER_BUILDKIT='1')
        self.last = None

    def _docker_config(self):
        """The host's context and plugins without its registry logins."""
        source = Path(os.environ.get('DOCKER_CONFIG') or Path.home() / '.docker')
        target = self.work / 'docker'
        target.mkdir()
        config = {}
        try:
            saved = json.loads((source / 'config.json').read_text())
            config = {k: saved[k] for k in ('currentContext',) if isinstance(saved.get(k), str)}
        except (OSError, ValueError, AttributeError):
            pass
        (target / 'config.json').write_text(json.dumps(config))
        for name in ('contexts', 'cli-plugins'):
            if (source / name).is_dir():
                (target / name).symlink_to(source / name)
        return target

    def labels(self):
        pairs = {'review-bot.image': 'true', 'review-bot.instance': self.owner['instance'],
                 'review-bot.owner-pid': str(self.owner['pid']),
                 'review-bot.owner-start': self.owner['processStarted'] or ''}
        return [arg for key, value in pairs.items() for arg in ('--label', key + '=' + value)]

    def tag(self):
        self.count += 1
        name = 'review-bot-image-%s:%d' % (self.identity, self.count)
        self.tags.append(name)
        return name

    def run(self, args, timeout, stage, stdin=None, environment=None):
        self.step += 1
        path = self.directory / ('%03d.log' % self.step)
        started = time.monotonic()
        with path.open('wb') as log:
            try:
                proc = subprocess.run(args, stdin=stdin or subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                      timeout=timeout, env=environment or self.environment)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                code = None
        with path.open('rb') as log:
            log.seek(max(0, path.stat().st_size - 12000))
            tail = log.read().decode('utf-8', errors='replace')
        self.last = {'exitCode': code, 'log': str(path), 'output': tail, 'stage': stage,
                     'durationSec': round(time.monotonic() - started, 2)}
        if code is None:
            raise Unavailable('시간 초과: %s (%ss)' % (stage, timeout))
        return self.last

    def close(self):
        if self.tags:
            subprocess.run(['docker', 'rmi', '-f'] + self.tags, capture_output=True, timeout=120,
                           env=self.environment)
        shutil.rmtree(self.work, ignore_errors=True)  # Never follows the plugin/context links.


def _git(cwd, args, env=None):
    return subprocess.run(['git', '-C', str(cwd)] + args, capture_output=True, timeout=120, env=env)


def _ca_image(session, reference, bundle):
    """The same base image with the extra CA trusted; the Dockerfile stays untouched."""
    context = Path(tempfile.mkdtemp(prefix='ca-', dir=str(session.work)))
    (context / 'review-ca.pem').write_bytes(bundle)
    (context / 'Dockerfile').write_text(
        'FROM %s\nCOPY --chmod=444 review-ca.pem %s\nENV %s\n'
        % (reference, CA_PATH, ' '.join('%s=%s' % (name, CA_PATH) for name in CA_VARIABLES)))
    tag = session.tag()
    result = session.run(['docker', 'buildx', 'build', '--load', '--progress=plain', '-t', tag]
                         + session.labels() + _platform(session.cfg) + [str(context)],
                         settings(session.cfg).get('timeoutSec', 1200), '바탕 이미지 준비: ' + reference)
    if result['exitCode']:
        raise Unavailable('바탕 이미지를 받지 못했습니다: ' + reference)
    return tag


def _platform(cfg):
    platform = settings(cfg).get('platform')
    return ['--platform', platform] if platform else []


def _build(session, cwd, sha, declaration, arguments, bundle, env=None):
    dockerfile, context = declaration['dockerfile'], declaration['context']
    inner = _inside(dockerfile, context)
    shown = _git(cwd, ['show', '%s:%s' % (sha, dockerfile)], env)
    if shown.returncode:
        raise PlanError('이 커밋에 Dockerfile 이 없습니다: ' + dockerfile)
    archive = session.work / ('context-%d.tar' % (session.count + 1))
    packed = _git(cwd, ['archive', '--format=tar', '--output=' + str(archive),
                        sha if context == '.' else '%s:%s' % (sha, context)], env)
    if packed.returncode:
        raise PlanError('이 커밋에 빌드 컨텍스트가 없습니다: ' + context)
    command = ['docker', 'buildx', 'build', '--load', '--progress=plain', '-f', inner]
    replaced = []
    if bundle:
        for reference in external_bases(shown.stdout.decode('utf-8', errors='replace')):
            command += ['--build-context', '%s=docker-image://%s' % (reference, _ca_image(session, reference, bundle))]
            replaced.append(reference)
    tag = session.tag()
    command += ['-t', tag] + session.labels() + _platform(session.cfg)
    for name, value in arguments.items():
        command += ['--build-arg', '%s=%s' % (name, value)]
    try:
        with archive.open('rb') as stream:
            result = session.run(command + ['-'], settings(session.cfg).get('timeoutSec', 1200),
                                 '이미지 빌드: ' + dockerfile, stdin=stream)
    finally:
        archive.unlink(missing_ok=True)
    return tag, result, replaced


def failure_kind(output):
    return 'environment' if _UNREACHABLE.search(output or '') else 'test'


def _build_declared(session, cwd, sha, image, bundle, env=None):
    arguments, replaced = dict(image.get('buildArgs') or {}), []
    for base in image.get('bases') or []:
        tag, built, swapped = _build(session, cwd, sha, base, dict(base.get('buildArgs') or {}), bundle, env)
        replaced += swapped
        if built['exitCode']:
            raise _Failed(built, '바탕 이미지 빌드 실패: ' + base['dockerfile'])
        arguments[base['arg']] = tag
    tag, built, swapped = _build(session, cwd, sha, image, arguments, bundle, env)
    replaced += swapped
    if built['exitCode']:
        raise _Failed(built, '이미지 빌드 실패: ' + image['dockerfile'])
    inspected = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', tag],
                               capture_output=True, text=True, timeout=30, env=session.environment)
    return tag, inspected.stdout.strip() or None, replaced


def run(test, sha, cwd, cfg, directory, live=None, env=None, base_sha=None, security_targets=None):
    """Build the declared image from `sha` and run the check in it without a network."""
    result = {k: test[k] for k in ('id', 'name', 'command', 'required', 'scopeReason', 'covers', 'image') if k in test}
    result.update(status='failed', exitCode=None, output='', durationSec=0)
    started = time.monotonic()
    session = None
    try:
        validate(test)
        image = test['image']
        session = _Session(directory, cfg, live)
        bundle = ca_bundle(cfg)
        tag, platform, replaced = _build_declared(session, cwd, sha, image, bundle, env)
        result['built'] = {'platform': platform, 'network': 'none',
                           'user': image.get('user', '1000:1000'),
                           'caInjectedInto': sorted(set(replaced))}
        if replaced:
            # Present only so the build can reach registries through the TLS-inspecting proxy.
            result['built']['note'] = ('바탕 이미지에 봇의 CA 파일(%s)과 환경변수 %s 를 더해 빌드했습니다. '
                                       '이 값들은 PR 이 넣은 것이 아닙니다.' % (CA_PATH, ', '.join(CA_VARIABLES)))
        name = 'review-bot-' + uuid.uuid4().hex
        if live is not None:
            live.add(name)
        try:
            checked = session.run(
                ['docker', 'run', '--rm', '--name', name, '--network', 'none', '--cap-drop=ALL',
                 '--security-opt=no-new-privileges', '--memory', cfg.get('memory', '6g'),
                 '--cpus', str(cfg.get('cpus', 4)), '--pids-limit', '512',
                 '--user', image.get('user', '1000:1000'),
                 '--label', 'review-bot.runtime=true'] + session.labels() +
                ['--entrypoint', 'sh', tag, '-ec', test['command']],
                cfg.get('testTimeoutSec', 900), '이미지 안 점검: ' + test.get('name', ''))
        finally:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=60)
            if live is not None:
                live.discard(name)
        result.update({k: checked[k] for k in ('exitCode', 'log', 'output')})
        result['status'] = 'passed' if checked['exitCode'] == 0 else 'failed'
        if result['status'] == 'failed':
            result['failureKind'] = 'test'
        if result['status'] == 'passed' and 'image-vulnerability' in test.get('covers', []):
            try:
                if not base_sha:
                    raise vulnscan.ScanError('기준선 커밋 없음')
                base_tag, base_platform, _ = _build_declared(session, cwd, base_sha, image, bundle, env)
                if not platform or base_platform != platform:
                    raise vulnscan.ScanError('base/head 이미지 아키텍처 불일치')
                result['vulnerabilityScan'] = vulnscan.compare(session, base_tag, tag, bundle, platform, security_targets)
                result['vulnerabilityScan'].update(baseSha=base_sha, headSha=sha)
                if result['vulnerabilityScan']['status'] == 'failed':
                    result.update(status='failed', failureKind='test', exitCode=1, diagnosis='새 High/Critical 취약점 또는 등급 상승')
            except (vulnscan.ScanError, _Failed, Unavailable, PlanError, OSError, ValueError, subprocess.SubprocessError) as exc:
                result['vulnerabilityScan'] = {'status': 'incomplete', 'reason': str(exc)[:1500]}
                result.update(status='failed', failureKind='environment', diagnosis='취약점 비교 미완료: ' + str(exc)[:500])
    except _Failed as exc:
        result.update({k: exc.result[k] for k in ('exitCode', 'log', 'output')})
        result['failureKind'] = failure_kind(exc.result['output'])
        result['diagnosis'] = str(exc)
    except PlanError as exc:
        result.update(failureKind='plan', diagnosis=str(exc), output=str(exc))
    except (Unavailable, OSError, subprocess.SubprocessError) as exc:
        last = (session.last if session else None) or {}
        result.update({k: last[k] for k in ('log', 'output') if k in last})
        result.update(failureKind='environment', diagnosis=str(exc)[:500])
    finally:
        if session:
            try:
                session.close()
            except (OSError, subprocess.SubprocessError):
                pass
    result['durationSec'] = round(time.monotonic() - started, 2)
    return result


class _Failed(Exception):
    def __init__(self, result, message):
        super().__init__(message)
        self.result = result


def sweep():
    """Remove images an earlier, dead run of this instance left behind. Others stay."""
    removed, errors = [], []
    try:
        listed = subprocess.run(['docker', 'images', '-q', '--filter', 'label=review-bot.image=true'],
                                capture_output=True, text=True, timeout=15)
        if listed.returncode:
            return {'removed': removed, 'errors': errors}  # The container sweep reports the daemon.
        for identifier in sorted(set(listed.stdout.split())):
            inspection = subprocess.run(['docker', 'image', 'inspect', identifier], capture_output=True, text=True, timeout=15)
            if inspection.returncode:
                continue
            labels = (json.loads(inspection.stdout)[0].get('Config') or {}).get('Labels') or {}
            record = {'pid': labels.get('review-bot.owner-pid'), 'processStarted': labels.get('review-bot.owner-start')}
            if labels.get('review-bot.instance') != resources.instance_id() or resources.alive(record):
                continue
            removal = subprocess.run(['docker', 'rmi', '-f', identifier], capture_output=True, text=True, timeout=60)
            if removal.returncode and 'No such image' not in removal.stderr:
                errors.append('이미지 회수 실패: ' + identifier)
            else:
                removed.append(identifier)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
        errors.append(str(exc)[:250])
    return {'removed': removed, 'errors': errors}
