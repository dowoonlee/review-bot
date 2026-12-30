"""Required checks derived from the head diff, not from a generated plan.

What a PR must prove follows from what it changes. The planner still writes the
repository-specific commands, but it cannot leave out a check this module demands,
and approval cannot pass without a passing test that covers it. Because the checks
are recomputed from the current head every run, a new commit neither inherits stale
obligations nor escapes new ones.
"""
import posixpath
import json
import re
import shlex
import subprocess
from pathlib import Path
from lib import extensions, dependencies, validation

MIGRATION = 'migration-roundtrip'
CONFIG = 'config-contract'
VISUAL = 'visual'
RUST = 'cargo-test'
IMAGE = 'image-build'
VULNERABILITY = 'image-vulnerability'

MIGRATION_PATH = re.compile(r'(^|/)(alembic|migrations)/versions/[^/]+\.py$')
_REVISION = re.compile(r'^revision(?:\s*:\s*[^=]+)?\s*=\s*(["\'])([0-9a-zA-Z_]+)\1', re.M)
_DOWN_REVISION = re.compile(r'^down_revision(?:\s*:\s*[^=]+)?\s*=\s*(.+)$', re.M)
_IDENTIFIER = re.compile(r'["\']([0-9a-zA-Z_]+)["\']')
# Deployment and runtime configuration. Repositories usually pin these with static
# contract tests that name the file; those tests are what proves such a change.
CONFIG_PATH = re.compile(r'^(k8s|helm|charts|deploy)/|(^|/)(nginx[^/]*\.conf|docker-compose[^/]*\.ya?ml|Dockerfile[^/]*)$'
                         r'|^\.github/workflows/')
TEST_FILE = re.compile(r'(^|/)(test_[^/]+\.py|[^/]+_test\.py|[^/]+\.(test|spec)\.(js|jsx|ts|tsx|mjs))$')
MAX_TEST_BYTES = 400_000
DOCKERFILE_PATH = re.compile(r'(^|/)(Dockerfile[^/]*|[^/]+\.Dockerfile)$')
RUST_PATH = re.compile(r'(\.rs|(^|/)Cargo\.(toml|lock)|(^|/)rust-toolchain(\.toml)?)$')


def visual_required_paths(files):
    """Obvious production UI changes cannot be waived by a generated plan."""
    excluded = {'docs', 'tests', 'test', '__tests__', '__fixtures__', 'fixtures',
                'e2e', 'mock-e2e', 'browser-tests', '__snapshots__'}
    extensions = {'.tsx', '.jsx', '.vue', '.svelte', '.css', '.scss', '.sass', '.less', '.html', '.svg'}
    result = []
    for item in files:
        path = Path(item.get('filename') or '')
        if (path.suffix.lower() not in extensions or
                excluded.intersection(p.lower() for p in path.parts) or
                re.search(r'\.(test|spec|stories)\.', path.name, re.I)):
            continue
        if item.get('status') == 'renamed' and item.get('additions') == item.get('deletions') == 0:
            continue
        result.append(str(path))
    return result


def migration_revisions(files, cwd):
    """New or changed Alembic revisions in the worktree, with the revisions they build on."""
    root = Path(cwd).resolve()
    found = []
    for item in files:
        name = item.get('filename') or ''
        if item.get('status') == 'removed' or not MIGRATION_PATH.search(name):
            continue
        path = root / name
        entry = {'path': name, 'revision': None, 'downRevisions': []}
        if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root):
            text = path.read_text(errors='replace')[:20000]
            match = _REVISION.search(text)
            if match:
                entry['revision'] = match.group(2)
            down = _DOWN_REVISION.search(text)
            if down:
                entry['downRevisions'] = _IDENTIFIER.findall(down.group(1))
        found.append(entry)
    return found


def rust_crates(files, cwd):
    """Changed Rust sources and the crates (nearest Cargo.toml) that build them."""
    root = Path(cwd).resolve()
    changed, crates = [], set()
    for item in files:
        name = item.get('filename') or ''
        if not RUST_PATH.search(name):
            continue
        parent = posixpath.dirname(name)
        while True:
            manifest = root / parent / 'Cargo.toml'
            if not manifest.is_symlink() and manifest.is_file():
                crates.add(parent or '.')
                changed.append(name)
                break
            if not parent:
                break
            parent = posixpath.dirname(parent)
    return changed, sorted(crates)


def _tracked(cwd):
    proc = subprocess.run(['git', '-C', str(cwd), 'ls-files', '-z'], capture_output=True, text=True, timeout=30)
    return [] if proc.returncode else [p for p in proc.stdout.split('\0') if p]


def config_contract_tests(files, cwd, tracked=None):
    """Changed config files and the head's test files that name them by exact path."""
    changed = [item['filename'] for item in files
               if item.get('status') != 'removed' and CONFIG_PATH.search(item.get('filename') or '')]
    if not changed:
        return [], []
    root = Path(cwd).resolve()
    tests = []
    for name in sorted(tracked if tracked is not None else _tracked(cwd)):
        if not TEST_FILE.search(name):
            continue
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_TEST_BYTES:
            continue
        text = path.read_text(errors='replace')
        if any(f in text for f in changed):
            tests.append(name)
    return changed, tests


def changed_dockerfiles(files):
    return [item['filename'] for item in files
            if item.get('status') != 'removed' and DOCKERFILE_PATH.search(item.get('filename') or '')]


def required_checks(files, cwd, image_build=False):
    """`image_build` is the repository's opt-in to bot-run image builds (lib/images.py)."""
    checks = extensions.checks(files, cwd) + dependencies.checks(files, cwd)
    dockerfiles = changed_dockerfiles(files) if image_build else []
    if dockerfiles:
        checks.append({
            'kind': IMAGE, 'paths': dockerfiles,
            'needs': '바뀐 Dockerfile 마다 그것을 image.dockerfile(또는 image.bases[].dockerfile)로 빌드하는 '
                     'required 테스트. image 항목의 command 는 빌드된 이미지 안에서 네트워크 없이 도는 점검이고 '
                     'covers=["%s"] 를 적으세요.' % IMAGE})
    if image_build and any((f.get('filename') or '').startswith('docs/security/') or
                           re.search(r'\bCVE-\d{4}-\d+\b', f.get('patch') or '')
                           for f in files):
        targets = set(dockerfiles)
        for f in files:
            name = f.get('filename') or ''
            if dependencies.is_lock(name):
                candidate = posixpath.join(posixpath.dirname(name), 'Dockerfile')
                if (Path(cwd) / candidate).is_file():
                    targets.add(candidate)
        if targets:
            expected_cves = sorted({cve for f in files if f.get('filename') in targets
                                    for line in (f.get('patch') or '').splitlines() if line.startswith('+') and not line.startswith('+++')
                                    for cve in re.findall(r'\bCVE-\d{4}-\d+\b', line)})
            checks.append({'kind': VULNERABILITY, 'paths': sorted(targets), 'expectedCves': expected_cves,
                           'needs': '각 경로를 최종 image.dockerfile로 지정한 required image 검사에 covers=["image-build","image-vulnerability"]를 선언하세요. 봇이 같은 DB로 base/head를 스캔합니다. 서비스 Dockerfile의 ARG 베이스는 image.bases에 선언하세요.'})
    changed, tests = config_contract_tests(files, cwd)
    if tests:
        checks.append({
            'kind': CONFIG, 'paths': changed, 'tests': tests,
            'needs': '바뀐 설정 파일을 경로로 직접 가리키는 테스트 파일 전부를 required 테스트로 실행하세요. '
                     '명령 인자에 각 파일(또는 그 상위 디렉터리)을 넣고 covers=["%s"] 를 적으세요.' % CONFIG})
    migrations = migration_revisions(files, cwd)
    if migrations:
        checks.append({
            'kind': MIGRATION,
            'paths': [m['path'] for m in migrations],
            'revisions': [m['revision'] for m in migrations if m['revision']],
            'downRevisions': sorted({r for m in migrations for r in m['downRevisions']}),
            'needs': '일회용 Postgres에서 새 리비전 아래로 downgrade 한 뒤 upgrade head 까지 되돌리는 왕복. '
                     'services=["postgres"], requires=["postgres"], required=true, covers=["%s"]. '
                     '봇이 이 명령에만 ALLOW_DESTRUCTIVE_MIGRATION=1 을 넣습니다.' % MIGRATION})
    rust, crates = rust_crates(files, cwd)
    if crates:
        checks.append({
            'kind': RUST, 'paths': rust, 'crates': crates,
            'needs': '바뀐 Rust 크레이트마다 그 디렉터리에서 cargo test 를 실행하는 required 테스트. '
                     'setup 에서 CI 가 고정한 툴체인을 rustup 으로 설치하고 cargo fetch --locked 로 의존성을 받은 뒤, '
                     '테스트는 `cd <크레이트> && cargo test --locked --offline ...` 로 실행하고 covers=["%s"] 를 적으세요. '
                     '봇이 rustup 과 C 링커를 준비하므로 툴체인 부재는 limitations 사유가 아닙니다.' % RUST})
    visual = visual_required_paths(files)
    if visual:
        checks.append({'kind': VISUAL, 'paths': visual,
                       'needs': 'visualApplicable=true 와 실제 화면을 조작하는 browser 계획.'})
    return checks


def image_limit(checks, configured):
    """How many image items a plan may hold: never fewer than the derived checks demand.

    A cap below the obligations makes every plan invalid (co#13933: nine images, cap four).
    """
    required = {path for check in checks if check['kind'] in (IMAGE, VULNERABILITY) for path in check['paths']}
    return max(configured, len(required))


def unbuilt_image(test):
    """An image the host could not build or pull (registry access, network, timeout)."""
    return bool(test.get('image')) and test.get('status') == 'failed' and test.get('failureKind') == 'environment'


def covers(test, kind):
    return kind in (test.get('covers') or [])


def _covering_tests(plan, check):
    return [t for t in plan.get('tests', []) if covers(t, check['kind']) and t.get('required', True)]


def command_paths(command):
    """Repository-relative path arguments of a shell command, following `cd`."""
    paths, directory = set(), ''
    for segment in re.split(r'\s*(?:&&|;|\|\|)\s*', command):
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        if words[:1] == ['cd'] and len(words) > 1:
            directory = posixpath.normpath(posixpath.join(directory, words[1].replace('/work', '', 1).lstrip('/')))
            continue
        for word in words:
            if word.startswith('-') or '=' in word:
                continue
            word = word.split('::', 1)[0]
            target = word.replace('/work/', '', 1) if word.startswith('/work/') else posixpath.join(directory, word)
            paths.add(posixpath.normpath(target).lstrip('/'))
    return paths


def _runs(test_file, paths):
    return any(test_file == p or p == '.' or test_file.startswith(p.rstrip('/') + '/') for p in paths)


def plan_gaps(plan, checks):
    """Why a plan does not satisfy the derived checks; empty when it does."""
    gaps = []
    for check in checks:
        if check['kind'] == VISUAL:
            continue  # Enforced through visualApplicable and the browser plan.
        tests = _covering_tests(plan, check)
        label = '%s (%s)' % (check['kind'], ', '.join(check['paths']))
        if not tests:
            gaps.append('%s 를 covers 로 선언한 required 테스트가 없습니다' % label)
            continue
        if check['kind'] in (extensions.PACKAGE, extensions.BROWSER):
            expected = extensions.spec(check)
            if not any(t.get('id') == expected['id'] and t.get('command') == expected['command'] for t in tests):
                gaps.append('%s: 봇의 확장 검사 명령이 없습니다' % label)
        if check['kind'] == extensions.SCENARIO and not any(extensions.scenario_matches(t, check) for t in tests):
            gaps.append('%s: 실제 확장 runner의 scenario 모듈이 필요합니다' % label)
        if check['kind'] == dependencies.CHECK and not any(dependencies.matches(t, check, command_paths) for t in tests):
            gaps.append('%s: 해당 서비스의 실행 테스트가 없습니다' % label)
        if check['kind'] == VULNERABILITY:
            declared = {(t.get('image') or {}).get('dockerfile') for t in tests if isinstance(t.get('image'), dict)}
            if set(check['paths']) - declared:
                gaps.append('%s: 각 최종 이미지를 직접 스캔하는 항목이 필요합니다' % label)
        if check['kind'] == IMAGE:
            built = {b.get('dockerfile') for t in tests if isinstance(t.get('image'), dict)
                     for b in [t['image']] + [x for x in t['image'].get('bases') or [] if isinstance(x, dict)]}
            missing = [f for f in check['paths'] if f not in built]
            if missing:
                gaps.append('%s: 이 Dockerfile 을 빌드하는 image 항목이 없습니다: %s' % (label, ', '.join(missing)))
        if check['kind'] == CONFIG:
            paths = set().union(*(command_paths(t.get('command') or '') for t in tests))
            missing = [f for f in check.get('tests', []) if not _runs(f, paths)]
            if missing:
                gaps.append('%s: 이 테스트 파일이 명령에 없습니다: %s' % (label, ', '.join(missing[:12]) +
                                                              (' 외 %d개' % (len(missing) - 12) if len(missing) > 12 else '')))
        if check['kind'] == RUST:
            commands = [t.get('command') or '' for t in tests
                        if re.search(r'\bcargo\s+(?:\+\S+\s+)?test\b', t.get('command') or '')]
            missing = [c for c in check.get('crates', []) if not any(c == '.' or c in command for command in commands)]
            if missing:
                gaps.append('%s: 이 크레이트에서 cargo test 를 실행하는 명령이 없습니다: %s' % (label, ', '.join(missing)))
        if check['kind'] == MIGRATION:
            identifiers = set(check.get('revisions', [])) | set(check.get('downRevisions', []))
            for test in tests:
                command = test.get('command') or ''
                if 'postgres' not in plan.get('services', []) or 'postgres' not in (test.get('requires') or []):
                    gaps.append('%s: 계획의 services 배열과 이 테스트 항목("%s")의 requires 배열 양쪽에 "postgres" 가 '
                                '있어야 합니다 (현재 services=%s, 이 항목의 requires=%s)'
                                % (label, test.get('name', ''), json.dumps(plan.get('services', [])),
                                   json.dumps(test.get('requires') or [])))
                if 'downgrade' not in command or 'upgrade' not in command:
                    gaps.append('%s: 명령에 downgrade 와 upgrade 가 모두 있어야 합니다' % label)
                if identifiers and not any(i in command for i in identifiers):
                    gaps.append('%s: 명령이 새 리비전이나 그 down_revision(%s) 을 가리켜야 합니다'
                                % (label, ', '.join(sorted(identifiers))))
    return gaps


def test_environment(test, container_environment):
    """Extra environment for one test command; never for setup or app start."""
    if covers(test, MIGRATION) and container_environment.get('DB_HOST'):
        # The guard protects shared databases; this one is disposable and loopback-only.
        return {'ALLOW_DESTRUCTIVE_MIGRATION': '1'}
    return {}


def approval_gaps(evidence, satisfied):
    """Derived checks without a passing, covering test block approval."""
    gaps = []
    tests = evidence.get('tests') or []
    for check in evidence.get('requiredChecks') or []:
        if check['kind'] == VISUAL:
            continue
        covering = [t for t in tests if covers(t, check['kind'])]
        if check['kind'] == IMAGE and covering and all(unbuilt_image(t) for t in covering if not satisfied(t)):
            continue  # The host could not build it; reported as unverified, not as a failure.
        if check['kind'] in (extensions.PACKAGE, extensions.BROWSER):
            expected = extensions.spec(check)
            covering = [t for t in covering if t.get('id') == expected['id'] and t.get('command') == expected['command'] and t.get('required', True) and t.get('source') != 'ci']
        if check['kind'] == extensions.SCENARIO:
            covering = [t for t in covering if extensions.scenario_matches(t, check) and t.get('source') != 'ci']
        if check['kind'] == dependencies.CHECK:
            covering = [t for t in covering if dependencies.matches(t, check, command_paths) and t.get('source') != 'ci']
        if check['kind'] == VULNERABILITY:
            verified = {(t.get('image') or {}).get('dockerfile') for t in covering if t.get('required', True) and t.get('source') != 'ci' and satisfied(t) and (t.get('vulnerabilityScan') or {}).get('status') == 'passed'}
            missing = set(check['paths']) - verified
            if missing:
                gaps.append('image-vulnerability 미검증: ' + ', '.join(sorted(missing)))
                continue
            scans = [t.get('vulnerabilityScan', {}) for t in covering if (t.get('image') or {}).get('dockerfile') in verified]
            for cve in check.get('expectedCves', []):
                rows = [row for scan in scans for row in scan.get('targets', {}).get('cves', []) if row['id'] == cve]
                if any(row['head'] for row in rows):
                    gaps.append('%s: head에도 검출되어 취약점 제거 미확인' % cve)
                elif not any(row['base'] for row in rows):
                    gaps.append('%s: 동일 DB에서 base 검출 결과가 없어 제거 효과 미확인' % cve)
            for lock in evidence.get('dependencyChanges', []):
                if not lock.get('changes'):
                    continue
                packages = {item['package'] for item in lock['changes'] if item['before'] != item['after']}
                if not packages:
                    continue
                dockerfile = posixpath.join(posixpath.dirname(lock['path']), 'Dockerfile')
                matching = [t.get('vulnerabilityScan', {}) for t in covering if (t.get('image') or {}).get('dockerfile') == dockerfile]
                if not matching:
                    continue
                rows = [row for scan in matching for row in scan.get('targets', {}).get('packages', []) if row['package'] in packages]
                if not any(set(map(tuple, row['base'])) - set(map(tuple, row['head'])) for row in rows):
                    gaps.append('%s: 변경 의존성의 취약점 제거가 동일 DB에서 재현되지 않았습니다' % lock['path'])
            continue
        if check['kind'] == CONFIG and any(t.get('status') == 'baseline' and t.get('cases') and not any(c.get('status') in ('failed', 'flaky') or c.get('baselineDiffers') for c in t['cases']) and validation.required_cases(t) and validation.required_cases(t) <= {c['id'] for c in t['cases'] if c['status'] == 'passed'} for t in covering):
            continue
        if not any(satisfied(t) for t in covering):
            state = ', '.join('%s: %s' % (t.get('name'), t.get('status')) for t in covering) or '검증 항목 없음'
            gaps.append('%s (%s) — %s' % (check['kind'], ', '.join(check['paths']), state))
    return gaps
