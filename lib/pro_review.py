"""Claude Pro review planning. The ordinary profile does not use these limits."""
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re

# A request to delete data and proof of its physical deletion can live in
# different batches. Route both sides, including removed code and old paths.
_DISPOSAL = (
    r'(?:disposal|delet(?:e|ion)|purge|erasure)[_-]?(?:ledger|record|audit|receipt|proof|certificat)|'
    r'retention|legal[_-]?hold|(?:defer(?:red)?|pending|schedul(?:e|ed)|async|soft)[_-]?(?:delet|purg|dispos|eras)|'
    r'(?:delet(?:e|ion)|purge|disposal|erasure)[_-]?(?:defer|pending|schedul|complet|finish|status|job)|'
    r'(?:storage|blob|object)[_.-]?(?:delet|purg)|(?:delete|purge)[_-]?(?:storage|blob|object)|'
)
SECURITY = re.compile(
    r'auth(?!or(?:s|\b))|password|credential|permission|privilege|secret|jwt|'
    r'csrf|cors|cookie|webhook|tenant|access.control|security|crypto|'
    r'approval|recipient|redact|ownership|shared[_-]?(?:asset|bundle)|'
    r'(?:access|refresh|session|api|id)[_-]?(?:token|key)|bearer\s|'
    r'\b(?:acl|rbac|iam|sudo|eval|exec|subprocess|pickle|encrypt|decrypt)\b|'
    r'innerhtml|dangerouslyset|\.github/workflows|dockerfile|\.env\b|'
    + _DISPOSAL + r'package(-lock)?\.json|requirements[^/]*\.txt|\.lock\b', re.I)
FAILURE = re.compile(
    r'rollback|transaction|migration|ignore_errors|promise\.allsettled|'
    r'\bexcept\b[^:\n]*:|\bcatch\s*\(|\b(?:logger|logging)\.(?:warning|error|exception)\s*\(|'
    r'\b(?:fallback|throttl\w*|unwrap_or\w*)\b|(?:^|[_/])recovery[_.]|'
    r'\b(?:drop|truncate)\s+table|\bdelete\s+from\b|'
    + _DISPOSAL + r'(?:mark|record|report|set)[_-]?(?:complet|succeed|done)|'
    r'\bcatch\s*\{\s*(?:\}|return\b)|\b(?:commit|retry|recover)\s*\(', re.I)
CORE = 'code-reviewer'
SPECIALISTS = {'security-reviewer': SECURITY, 'silent-failure-hunter': FAILURE}

COMPLETION = """
삭제·보존·비동기 작업은 요청→예약/큐 등록→실제 저장소 처리→원장 기록→소비자 순으로 추적하세요.
보존 기간·법적 보류로 삭제가 유예되거나 일부만 처리된 경우, 예외 없이 반환해도 물리 삭제가
끝난 것은 아닙니다. 원장의 완료 시각·증명·집계가 무엇을 보장하는지, 실제 완료 콜백과
실패·재시도 때 갱신되는지 확인하세요. 논리 삭제만을 뜻하는 계약은 오탐으로 구분하세요.
"""
COMBINED = """
# 통합 검토
역할별 점검 항목을 모두 적용하세요. 전문 리뷰어는 선별된 파일만 추가 검토합니다.
각 역할의 범위 제외나 위임 지시보다 이 통합 검토 범위를 우선하세요.
변경된 경로마다 정상 동작과 회귀, 권한·입력 경계와 정보 노출,
예외가 사라지거나 실패가 성공으로 보고되는 경로를 함께 확인하세요.
실패 시 복구와 데이터 정합성도 추적하세요. 근거가 있는 지적만 한 번씩 작성하세요.
"""


SPECIALIST_SCOPE = {
    'security-reviewer': '권한·신뢰 경계, 민감 데이터 노출·보존과 삭제 증명, 입력·실행·의존성 위험',
    'silent-failure-hunter': '실패 은폐, 오류 전파, 복구·재시도, 지연 작업의 거짓 완료와 부분 성공·데이터 정합성',
}


def token_budget(files, configured=None):
    """Admission threshold for measured input, output and both cache counters."""
    if configured is not None and (type(configured) is not int or configured < 0):
        raise ValueError('review.tokenBudget 는 0 이상의 정수여야 합니다')
    return configured or min(40_000_000, 8_000_000 + 750_000 * len(files))


def turn_limit(files, name, configured):
    """Size the whole PR, not a small specialist slice of a large change."""
    ceiling = min(configured or 40, 40)
    if name not in (CORE, *SPECIALISTS) or len(files) > 12 or any(not f.get('patch') for f in files):
        return ceiling
    chars = sum(len(f['patch']) for f in files)
    if len(files) <= 5 and chars <= 12000:
        return min(ceiling, 28 if name == CORE else 18)
    if chars <= 48000:
        return min(ceiling, 34 if name == CORE else 26)
    return ceiling


def plan(group, agents):
    """Keep every file in the primary pass, focus additional independent passes."""
    if CORE not in agents or any(not f.get('patch') for f in group):
        return {a: group for a in agents}
    evidence = []
    for item in group:
        lines = [item['filename'], item.get('previous_filename') or '']
        lines.extend(line[1:] for line in item['patch'].splitlines()
                     if line.startswith(('+', '-')))
        evidence.append('\n'.join(lines))
    result = {}
    for name in agents:
        pattern = SPECIALISTS.get(name)
        selected = group if not pattern else [
            f for f, text in zip(group, evidence) if pattern.search(text)]
        if selected:
            result[name] = selected
    return result


def configure(cfg):
    """Derive options without rewriting the user's saved config or defaults."""
    review = cfg['review']
    if review.get('profile') != 'pro':
        return cfg
    verify = dict(review.get('verify', {}), enabled=True, model='sonnet', batchSize=4)
    review = dict(review, model='sonnet', integrationMode='single', verify=verify,
                  maxTurns=min(review.get('maxTurns') or 40, 40), recoveryAttempts=0)
    post = dict(cfg['post'], judgeModel='sonnet', polish={'enabled': False})
    return dict(cfg, review=review, post=post)


def quota_reason(path, now=None, after=None):
    """Optional local AIUsage gate. Invalid telemetry cannot authorize a new PR."""
    if isinstance(now, (int, float)):
        now = datetime.fromtimestamp(now, timezone.utc)
    now = now or datetime.now(timezone.utc)
    try:
        with Path(path).expanduser().open('rb') as stream:
            stream.seek(max(0, stream.seek(0, 2) - 16384))
            row = json.loads(stream.read().splitlines()[-1])
        stamp = datetime.fromisoformat(row['takenAt'].replace('Z', '+00:00'))
        if not 0 <= (now - stamp).total_seconds() <= 1800:
            return 'AIUsage 사용량 갱신 대기'
        if after is not None and stamp.timestamp() <= after:
            return 'AIUsage 사용량 갱신 대기'
        for key, label in [('sevenDayPct', '주간'), ('fiveHourPct', '5시간')]:
            # Ultra reports a weekly limit without a five-hour window.
            if key == 'fiveHourPct' and row.get('planName') == 'Ultra' and key not in row:
                continue
            pct = row[key]
            if type(pct) not in (int, float) or not math.isfinite(pct) or not 0 <= pct <= 100:
                raise ValueError
            if pct >= 95:
                return 'Claude %s 한도 %.1f%% 사용, 갱신 대기' % (label, pct)
    except (OSError, IndexError, ValueError, KeyError, TypeError, AttributeError):
        return 'AIUsage 사용률 확인 대기'
    return ''
