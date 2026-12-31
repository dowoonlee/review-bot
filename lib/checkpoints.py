"""Durable same-revision review evidence and bounded CI rejudging."""
import hashlib
import json
from pathlib import Path
import time

from lib import store, config, agents, validation, policy


# 무엇을 검토하는지가 아니라 어떻게 돌리는지만 정하는 설정.
EXECUTION_ONLY = ('workers', 'parallel', 'timeoutSec', 'maxTurns', 'recoveryAttempts', 'followUp', 'verify',
                  'batchMaxFiles', 'batchMaxChars', 'maxDiffLines', 'maxChangedFiles',
                  'rereviewOnNewCommits', 'skipDrafts', 'incremental')


def _path(repo, number):
    key = hashlib.sha256(('%s#%s' % (repo, number)).encode()).hexdigest()
    return Path(store.STATE_DIR, 'checkpoints', key + '.json')


def digest(value, files=()):
    root = Path(__file__).resolve().parents[1]
    value_hash = hashlib.sha256(json.dumps(value, sort_keys=True).encode())
    for name in files:
        value_hash.update((root / name).read_bytes())
    return value_hash.hexdigest()


def identity(meta, cfg, account):
    review_cfg = {k: v for k, v in cfg.get('review', {}).items() if k != 'runtime'}
    definitions = {}
    for name in review_cfg.get('agents', []):
        try:
            definitions[name] = agents.role(name)
        except (agents.AgentError, OSError):
            definitions[name] = None
    review_key = digest({'config': review_cfg, 'roles': definitions, 'repomind': cfg.get('repomind')},
                        ('lib/reviewer.py', 'lib/pro_review.py', 'lib/rereview.py', 'lib/impact.py', 'lib/exploration.py',
                         'lib/batches.py', 'lib/agents.py', 'review-bot',
                         'prompts/review.md', 'prompts/verify.md'))
    # 새 커밋에서 이전 검토를 이어받아도 되는가. 봇 코드나 실행 방식(동시성·시간 제한)이
    # 바뀐 것은 이미 끝난 검토의 내용을 바꾸지 않으므로 넣지 않는다.
    criteria = digest({'config': {k: v for k, v in review_cfg.items() if k not in EXECUTION_ONLY},
                       'roles': definitions, 'repomind': cfg.get('repomind')}, ('prompts/review.md',))
    entry = (cfg.get('repos') or {}).get(meta.get('_repo')) or {}
    runtime_cfg = config._merge(cfg.get('review', {}).get('runtime') or {}, entry.get('runtime') or {})
    if review_cfg.get('profile') == 'pro':
        runtime_cfg['impactReview'] = True
    runtime_cfg.pop('minFreeDiskGiB', None)  # Admission capacity does not change completed evidence.
    runtime_key = digest({'config': runtime_cfg,
                          'scope': {k: review_cfg.get(k) for k in ('includeExts', 'excludeGlobs')}},
                         ('lib/runtime.py', 'lib/impact.py', 'lib/rereview.py', 'lib/validation.py', 'lib/obligations.py', 'lib/images.py', 'lib/extensions.py',
                          'lib/extension_runner/package.py', 'lib/extension_runner/browser.mjs', 'lib/dependencies.py', 'lib/vulnscan.py', 'lib/reviewer.py', 'review-bot',
                          'prompts/runtime.md'))
    post_cfg = {k: v for k, v in cfg.get('post', {}).items()
                if k not in ('dryRun', 'autoPost', 'polish', 'note', 'summaryComment')}
    decision_key = digest({'review': review_key, 'runtime': runtime_key, 'post': post_cfg},
                          ('lib/policy.py', 'prompts/verdict.md'))
    return {'head': meta.get('headRefOid'), 'base': meta.get('baseRefOid'),
            'account': account, 'criteria': criteria, 'review': review_key, 'runtime': runtime_key, 'decision': decision_key}


def load(repo, number, expected=None):
    try:
        value = json.loads(_path(repo, number).read_text())
        if expected is not None:
            original = value.get('identity') or {}
            if any(original.get(k) != expected.get(k) for k in ('head', 'base', 'account')):
                return None
            reuse = {k: bool(expected.get(k)) and original.get(k) == expected[k]
                     for k in ('review', 'runtime', 'decision')}
            if not reuse['review'] and not reuse['runtime']:
                return None  # Legacy checkpoints have no separable evidence identity.
            value['_reuse'] = reuse
        return value
    except (OSError, ValueError):
        return None


def refresh_review(repo, number, expected):
    """Explicitly retain completed code analysis, never runtime or decision evidence.

    Unlike automatic load(), the caller chooses to preserve the old analysis
    across implementation-hash changes. Its nonempty criteria fingerprint still
    pins the reading roles, models, prompt and review configuration.
    """
    try:
        value = json.loads(_path(repo, number).read_text())
        if not isinstance(value, dict) or value.get('repo') != repo or value.get('number') != number:
            return None
        original = value.get('identity')
        if not isinstance(original, dict) or any(
                not original.get(k) or not expected.get(k) or original[k] != expected[k]
                for k in ('head', 'base', 'account', 'criteria')):
            return None
        if not isinstance(original.get('review'), str) or not original['review'].strip():
            return None
        # Partial .progress snapshots are never a substitute for a completed review.
        if value.get('stage') is not None:
            return None
        files = value.get('files')
        payload = value.get('payload')
        if (not isinstance(files, list) or not files
                or any(not isinstance(f, dict) or not isinstance(f.get('filename'), str)
                       or not f['filename'].strip() for f in files)
                or not isinstance(payload, dict) or payload.get('errors')):
            return None
        coverage = payload.get('coverage')
        if not isinstance(coverage, dict):
            return None
        counters = ('planned', 'completed', 'integrationPlanned', 'integrationCompleted')
        if (any(type(coverage.get(k)) is not int or coverage[k] < 0 for k in counters)
                or coverage['planned'] != coverage['completed']
                or coverage['integrationPlanned'] != coverage['integrationCompleted']):
            return None
        unavailable = coverage.get('unavailable') or []
        if not isinstance(unavailable, list) or any(not isinstance(item, dict) for item in unavailable):
            return None
        if coverage.get('complete') is not True and not unavailable:
            return None
        # The current policy must independently establish every binary artifact;
        # a saved judge's artifactEvidence mapping alone is not proof.
        if policy.coverage_block(payload):
            return None
        findings = payload.get('findings')
        if not isinstance(findings, list):
            return None
        for finding in findings:
            if not isinstance(finding, dict):
                return None
            verify = finding.get('_verify')
            if (any(not isinstance(finding.get(k), str) or not finding[k].strip()
                    for k in ('path', 'title', 'body'))
                    or finding.get('severity') not in config.SEVERITY_ORDER
                    or (finding.get('line') is not None
                        and (type(finding['line']) is not int or finding['line'] <= 0))
                    or not isinstance(verify, dict) or verify.get('error')
                    or verify.get('verdict') != 'TRUE_POSITIVE'
                    or verify.get('impact') not in ('concrete', 'maintainability', 'presentation')
                    or not isinstance(verify.get('reason'), str) or not verify['reason'].strip()
                    or type(verify.get('confidence')) is not int
                    or not 0 <= verify['confidence'] <= 100):
                return None
        value['_reuse'] = dict(review=True, runtime=False, decision=False)
        return value
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def obligations(repo, number, expected):
    """Required checks for this exact revision, even when no evidence is reusable.

    Any bot change invalidates earlier outcomes (and a change to review-bot itself
    invalidates both review and runtime, so load() returns None), but not what this
    PR must prove.
    """
    try:
        value = json.loads(_path(repo, number).read_text())
    except (OSError, ValueError):
        return None
    original = value.get('identity') or {}
    if any(original.get(k) != expected.get(k) for k in ('head', 'base', 'account')):
        return None
    return validation.carry((value.get('payload') or {}).get('runtime'))


def review_context(checkpoint, expected):
    """Historical notes are context, even when revision or bot changes prevent reuse."""
    identity = (checkpoint or {}).get('identity') or {}
    if not identity or identity.get('account') != expected.get('account'):
        return None
    payload = checkpoint.get('payload') or {}
    tests = (payload.get('runtime') or {}).get('tests') or []
    unresolved = [t for t in tests if not validation.satisfied(t)]
    return {
        'sameRevision': all(identity.get(k) == expected.get(k) for k in ('head', 'base')),
        'head': identity.get('head'),
        'base': identity.get('base'),
        'summary': (payload.get('summary') or '')[:2600],
        'priorFindings': [{k: str(f.get(k) or '')[:300] for k in ('path', 'line', 'title', 'severity')}
                          for f in (payload.get('findings') or [])[:12]],
        'unresolvedChecks': [{
            'name': t.get('name'), 'status': t.get('status'),
            'detail': (t.get('diagnosis') or t.get('output') or '')[:1000],
        } for t in unresolved[:6]],
        'generatedProbes': [
            line.strip()[:240] for t in tests for line in (t.get('command') or '').splitlines()
            if 'test_zz_review_' in line and '<<' in line
        ][:6],
    }


def save(repo, number, value):
    path = _path(repo, number)
    path.parent.mkdir(parents=True, exist_ok=True)
    value = dict(value, repo=repo, number=number, updated=time.time())
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False))
    temporary.replace(path)


def watching(cfg):
    result = []
    for path in Path(store.STATE_DIR, 'checkpoints').glob('*.progress'):
        try:
            if time.time() - path.stat().st_mtime > 7 * 86400:
                path.unlink(missing_ok=True)
        except OSError:
            continue
    for path in Path(store.STATE_DIR, 'checkpoints').glob('*.json'):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        age = time.time() - data.get('created', 0)
        if age > 30 * 86400:
            path.unlink(missing_ok=True)
        elif data.get('watchCI') and age < 7 * 86400 and data['repo'] in cfg.get('repos', {}):
            result.append({'repo': data['repo'], 'number': data['number'],
                           'title': data.get('title', ''), '_rejudge': True})
    return result


def stop(repo, number):
    value = load(repo, number)
    if value:
        value['watchCI'] = False
        save(repo, number, value)


def unchanged_wait(value, ci, now=None):
    now = time.time() if now is None else now
    return (all(value.get('_reuse', {'decision': True}).values()) and value.get('ci') == ci and
            (not value.get('waiting') or now - value.get('waitingSince', now) < 86400))


def judgment_key(identity, payload, candidates, ci):
    meaningful = ('path', 'line', 'title', 'body', 'severity', 'agent', '_scope', '_why', '_verify')
    return digest({'policy': identity['decision'], 'ci': ci,
                   'evidence': {k: payload.get(k) for k in ('summary', 'errors', 'coverage', 'runtime')},
                   'findings': [{k: f.get(k) for k in meaningful} for f in candidates]})


def saved_judgment(checkpoint, key):
    saved = (checkpoint or {}).get('judgment') or {}
    if saved.get('key') != key:
        return None
    verdict = json.loads(json.dumps(saved['verdict']))
    for field in ('placements', 'dispositions'):
        verdict[field] = {int(k): v for k, v in (verdict.get(field) or {}).items()}
    verdict['cost_usd'] = 0
    return verdict


def progress_path(repo, number):
    # Deliberately outside the *.json CI watcher. A partial run can never be posted.
    return _path(repo, number).with_suffix('.progress')


def save_progress(repo, number, identity, requested_at, stage, files, payload):
    path = progress_path(repo, number)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(repo=repo, number=number, identity=identity, requestedAt=requested_at,
                updated=time.time(), stage=stage, files=files, payload=payload)
    tmp = path.with_suffix('.progress.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def latest_progress(repo, number, identity, requested_at):
    """Only exact revisions and policy matches are reusable. Other heads supply notes."""
    try:
        item = json.loads(progress_path(repo, number).read_text(encoding='utf-8'))
        old = item['identity']
        if (item['repo'] != repo or item['number'] != number or not old.get('account')
                or old['account'] != identity.get('account') or time.time() - item['updated'] > 7 * 86400
                or item.get('stage') not in ('runtime', 'review', 'verify', 'judge')
                or not isinstance(item.get('payload'), dict) or not item.get('files')):
            return None
        if old != identity or item.get('requestedAt') != requested_at or not old.get('head') or not old.get('base'):
            return item
        runtime = item['payload'].get('runtime') or {}
        if runtime.get('sha') and runtime['sha'] != old['head']:
            return item
        item['_reuse'] = dict(review=item['stage'] == 'judge', runtime=bool(runtime), decision=False)
        return item
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
