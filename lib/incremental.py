"""새 커밋이 올라온 PR 에서 직전 리뷰 이후 diff 가 바뀐 파일만 다시 검토한다.

묶음이 아니라 파일 단위로 견준다. 파일 하나가 늘면 뒤 묶음의 경계가 전부 밀려서, 묶음이
같은지를 보면 바뀌지 않은 파일까지 다시 검토하게 된다.
"""
SUMMARY_CHARS = 8000
FINDING_FIELDS = ('path', 'line', 'severity', 'title', 'body', 'agent')


def complete(payload):
    """모든 묶음과 통합 검토가 끝난 결과인가 — 아니면 안 본 파일을 본 것으로 물려준다."""
    coverage = payload.get('coverage') or {}
    return bool(not payload.get('errors') and coverage
                and coverage.get('completed') == coverage.get('planned')
                and coverage.get('integrationCompleted') == coverage.get('integrationPlanned'))


def basis(checkpoint, identity):
    """이어받을 수 있는 가장 최근의 완전한 리뷰. 없으면 None."""
    for saved in (checkpoint, (checkpoint or {}).get('basis')):
        original = (saved or {}).get('identity') or {}
        if (original.get('criteria') and saved.get('files') and complete(saved.get('payload') or {})
                and all(original.get(k) == identity.get(k) for k in ('criteria', 'base', 'account'))):
            payload = saved['payload']
            return {'identity': original, 'files': saved['files'],
                    'payload': {k: payload.get(k) for k in ('summary', 'findings', 'errors', 'coverage')}}
    return None


def _fingerprint(item):
    return tuple(item.get(k) for k in ('patch', 'sha', 'status', 'previous_filename'))


def delta(basis, files):
    """직전 리뷰와 견줘 다시 볼 파일과, 그대로 물려받을 지적을 가른다."""
    before = {f['filename']: f for f in basis['files']}
    now = {f['filename']: f for f in files}
    changed = sorted(p for p, f in now.items() if p not in before or _fingerprint(f) != _fingerprint(before[p]))
    removed = sorted(set(before) - set(now))
    kept = set(now) - set(changed)
    payload = basis['payload']
    return {'head': basis['identity']['head'], 'changed': changed, 'removed': removed,
            'patches': {p: before[p].get('patch') or '' for p in changed + removed if p in before},
            # 판정·반증 표시는 떼고 가져온다. 현재 코드에서 다시 반증한다.
            'findings': [{k: f.get(k) for k in FINDING_FIELDS}
                         for f in payload.get('findings') or [] if f.get('path') in kept],
            'summary': payload.get('summary') or ''}
