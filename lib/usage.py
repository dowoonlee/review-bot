"""누가 리뷰를 요청했고 그 리뷰에 토큰이 얼마나 들었는지 쌓아 두는 장부.

실행 이력(runs.jsonl)과 따로 둔다. 이력은 앱에서 통째로 비울 수 있고 줄 수로
잘리는데, 사용량은 한 달 창으로 돌아봐야 해서 그 둘에 딸려 사라지면 안 된다.

장부 한 줄은 둘 중 하나다.
  request — 나에게 온 리뷰 요청 한 건. `at` 은 GitHub 이 기록한 요청 시각이다.
  review  — 그 PR 을 한 번 처리하는 데 든 토큰. `at` 은 처리가 끝난 시각이다.
  verdict — 그 PR 에 게시한 리뷰 판정(APPROVE·REQUEST_CHANGES·COMMENT) 한 건.
시각은 모두 UTC(`...Z`)로 적어 앱이 한 가지 형식만 읽게 한다.
"""
import calendar
import fcntl
import json
import math
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import threading
import time
from contextlib import contextmanager

from lib import store

TOKEN_FIELDS = ("input", "output", "cacheRead", "cacheWrite")
_MODEL_KEYS = {"input": "inputTokens", "output": "outputTokens",
               "cacheRead": "cacheReadInputTokens", "cacheWrite": "cacheCreationInputTokens"}
_USAGE_KEYS = {"input": "input_tokens", "output": "output_tokens",
               "cacheRead": "cache_read_input_tokens",
               "cacheWrite": "cache_creation_input_tokens"}

_LOCK = threading.Lock()
_METER = None       # 지금 처리 중인 PR 의 누계. PR 밖에서 쓴 토큰은 세지 않는다.


def path():
    return os.path.join(store.STATE_DIR, "usage.jsonl")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def spent(envelope):
    """claude 결과 봉투 하나가 쓴 토큰과 비용.

    `modelUsage` 를 먼저 본다 — 서브에이전트가 다른 모델로 쓴 몫까지 들어 있다.
    `usage` 는 주 세션의 것뿐이라 그게 없을 때만 쓴다.
    """
    envelope = envelope if isinstance(envelope, dict) else {}
    out = dict.fromkeys(TOKEN_FIELDS, 0)
    models = envelope.get("modelUsage")
    if isinstance(models, dict) and models:
        for row in models.values():
            for field, key in _MODEL_KEYS.items():
                out[field] += int((row or {}).get(key) or 0)
    else:
        row = envelope.get("usage") or {}
        for field, key in _USAGE_KEYS.items():
            out[field] += int(row.get(key) or 0)
    out["cost_usd"] = float(envelope.get("total_cost_usd") or 0.0)
    return out


def begin(repo, number, profile="standard"):
    global _METER
    with _LOCK:
        _METER = dict(dict.fromkeys(TOKEN_FIELDS, 0), cost_usd=0.0, calls=0,
                      repo=repo, number=number, by="", author="", profile=profile, stages={})


class RateLimited(RuntimeError):
    """Provider admission refusal, not a review token budget or model failure."""

    def __init__(self, reason, retry_at=None, account=None, kind="rate_limit", observed_at=None):
        self.reason = reason
        self.retry_at = retry_at
        self.account = account
        self.kind = kind
        self.observed_at = time.time() if observed_at is None else observed_at
        super().__init__(reason)

    def record(self):
        return dict(reason=self.reason, retry_at=self.retry_at, account=self.account,
                    kind=self.kind, observed_at=self.observed_at)


def _reset_time(value, observed_at):
    if isinstance(value, bool) or value is None:
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            stamp = parsed.timestamp()
        except (ValueError, OverflowError):
            return None
    return stamp if math.isfinite(stamp) and stamp > observed_at else None


def rate_limit(envelope):
    """Only CLI error metadata is authoritative; successful review prose is not."""
    if not isinstance(envelope, dict):
        return None
    error = envelope.get("error")
    detail = error if isinstance(error, dict) else {}
    kind = detail.get("type") or detail.get("code") or error
    trusted = kind in ("rate_limit", "rate_limit_error", "usage_limit", "usage_limit_reached")
    failed = envelope.get("is_error") is True or envelope.get("type") == "error"
    if not trusted and not failed:
        return None
    message = envelope.get("message")
    if isinstance(message, dict):
        message = "\n".join(part.get("text", "") for part in message.get("content", [])
                            if isinstance(part, dict) and part.get("type") == "text")
    reason = str(detail.get("message") or envelope.get("result") or message or "")
    if not trusted and not re.search(
            r"(?:you(?:'ve| have) (?:hit|reached) your (?:(?:usage|5-hour|weekly) )?limit|"
            r"usage limit (?:reached|exceeded)|rate[ _-]limit(?:ed|_error| exceeded))",
            reason, re.I):
        return None
    observed = time.time()
    retry = None
    quota = envelope.get("quotaLimits") or envelope.get("rateLimitInfo") or {}
    for source in (detail, quota, envelope):
        for key in ("retry_at", "retryAt", "resets_at", "reset_at", "resetAt", "resetsAt"):
            retry = _reset_time(source.get(key), observed)
            if retry is not None:
                break
        if retry is not None:
            break
        delay = source.get("retry_after", source.get("retryAfter"))
        if type(delay) in (int, float) and math.isfinite(delay) and delay > 0:
            retry = observed + delay
            break
    # The CLI prints a local wall-clock reset, with its explicit timezone.
    match = re.search(r"resets?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)", reason, re.I)
    if retry is None and match:
        try:
            zone = ZoneInfo(match[4])
            local = datetime.fromtimestamp(observed, zone)
            hour = int(match[1]) % 12 + (12 if match[3].lower() == "pm" else 0)
            reset = local.replace(hour=hour, minute=int(match[2] or 0), second=0, microsecond=0)
            if reset <= local:
                reset += timedelta(days=1)
            retry = reset.timestamp()
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return RateLimited(reason or "공급자 사용 한도 갱신 대기", retry,
                       detail.get("account") or envelope.get("account"),
                       detail.get("kind") or quota.get("rateLimitType") or
                       (str(kind) if trusted else "rate_limit"), observed)


class BudgetExceeded(RuntimeError):
    """Not a model failure: never retry, salvage, or substitute another model."""

    def __init__(self, meter):
        self.consumed = sum(meter[field] for field in TOKEN_FIELDS)
        self.limit = meter["tokenBudget"]
        self.unmetered = meter.get("unmetered", False)
        reason = "사용량 확인 불가" if self.unmetered else "예산 소진"
        super().__init__("Pro 토큰 %s (확인된 사용량 %d / 한도 %d)" %
                         (reason, self.consumed, self.limit))


def set_budget(limit):
    if type(limit) is not int or limit <= 0:
        raise ValueError("토큰 한도는 양의 정수여야 합니다")
    with _LOCK:
        if _METER is not None and _METER["profile"] == "pro":
            _METER["tokenBudget"] = limit


def check_budget():
    """Admit against completed calls; already running workers still settle in add()."""
    with _LOCK:
        if _METER is not None and "tokenBudget" in _METER:
            if _METER.get("unmetered") or sum(_METER[k] for k in TOKEN_FIELDS) >= _METER["tokenBudget"]:
                raise BudgetExceeded(_METER)
        if _METER is not None and _METER.get("rateLimited"):
            raise RateLimited(**_METER["rateLimited"])


def _record(tag, now):
    """Called under _LOCK. Unknown calls count towards every applicable bucket."""
    stage = tag.split("-", 1)[0]
    meters = [_METER, _METER["stages"].setdefault(stage, dict.fromkeys((*TOKEN_FIELDS, "cost_usd", "calls"), 0))]
    if stage in ('batch', 'integration'):
        role = tag.split('-', 2)[-1] if stage == 'batch' else tag.partition('-')[2]
        roles = _METER.setdefault('reviewers', {})
        if role not in roles:
            roles[role] = dict.fromkeys((*TOKEN_FIELDS, 'cost_usd', 'calls'), 0)
        meters.append(roles[role])
    for meter in meters:
        meter["calls"] += 1
        if now is None:
            meter["unmetered"] = True
        else:
            for field in TOKEN_FIELDS:
                meter[field] += now[field]
            meter["cost_usd"] += now["cost_usd"]


def _unmetered(tag):
    with _LOCK:
        if _METER is not None and "tokenBudget" in _METER:
            _record(tag, None)
            raise BudgetExceeded(_METER)


def add(envelope, resumed_from=None, tag="other"):
    """봉투 하나를 누계에 더한다. 에이전트들이 스레드로 돌아 잠그고 더한다.

    `resumed_from` 은 같은 세션을 이어 붙이기 전의 봉투다. 이어 붙인 봉투가 누적인지
    증분인지는 claude 버전마다 달라, 비용과 같은 규칙으로 가른다 — 앞의 것보다
    크거나 같으면 누적으로 보고 차이만 더한다.
    """
    limited = rate_limit(envelope)
    if limited:
        with _LOCK:
            if _METER is not None:
                _METER["rateLimited"] = limited.record()
        # A rejected zero-token call is measured, not an unknown expenditure.
        # Nonzero usage from a partially completed request still settles normally.
        try:
            now = spent(envelope)
        except (AttributeError, TypeError, ValueError, OverflowError):
            with _LOCK:
                if _METER is not None:
                    _record(tag, None)
                    if "tokenBudget" in _METER:
                        raise BudgetExceeded(_METER)
            raise limited
        with _LOCK:
            if _METER is not None:
                if any(now[k] < 0 for k in TOKEN_FIELDS):
                    _record(tag, None)
                    if "tokenBudget" in _METER:
                        raise BudgetExceeded(_METER)
                else:
                    if resumed_from:
                        before = spent(resumed_from)
                        if before["cost_usd"] > 0 and now["cost_usd"] >= before["cost_usd"]:
                            now = {k: max(0, now[k] - before[k]) for k in now}
                    _record(tag, now)
        check_budget()
        raise limited
    if not envelope:
        _unmetered(tag)
        return
    try:
        now = spent(envelope)
    except (AttributeError, TypeError, ValueError, OverflowError):
        _unmetered(tag)
        raise
    if not any(now[k] for k in TOKEN_FIELDS) or any(now[k] < 0 for k in TOKEN_FIELDS):
        _unmetered(tag)
    if resumed_from:
        before = spent(resumed_from)
        if before["cost_usd"] > 0 and now["cost_usd"] >= before["cost_usd"]:
            now = {k: max(0, now[k] - before[k]) for k in now}
    with _LOCK:
        if _METER is None:
            return
        _record(tag, now)


def note_request(repo, number, requested, author):
    """이 PR 의 리뷰 요청을 장부에 한 번만 적고, 지금 쓰는 토큰이 누구 몫인지 정한다.

    요청자를 모르면(자동 지정 등) 작성자 몫으로 친다. 요청 시각을 못 읽었으면 요청은
    세지 않는다 — 같은 요청을 틱마다 다시 세지 않으려면 그 시각이 열쇠여야 한다.
    """
    by = (requested or {}).get("by") or author or ""
    with _LOCK:
        if _METER is not None:
            _METER.update(by=by, author=author or "")
    at = (requested or {}).get("at")
    if not at:
        return
    with _ledger() as rows:
        if any(r.get("kind") == "request" and r.get("repo") == repo
               and r.get("number") == number and r.get("at") == at for r in rows):
            return
        _append({"kind": "request", "at": at, "repo": repo, "number": number,
                 "by": by, "author": author or ""})


def finish():
    """처리 한 번이 끝났다. 토큰을 썼으면 한 줄로 남긴다 — 실패한 리뷰도 돈은 들었다."""
    global _METER
    with _LOCK:
        meter, _METER = _METER, None
    if not meter or not meter["calls"]:
        return
    meter["cost_usd"] = round(meter["cost_usd"], 4)
    if not meter["by"]:
        meter["by"] = meter["author"]
    with _ledger():
        _append(dict(meter, kind="review", at=_now()))


EVENTS = ("REQUEST_CHANGES", "COMMENT", "APPROVE")


def note_verdict(result):
    """게시까지 간 리뷰의 판정을 적는다. 초안으로 남은 것은 아직 판정이 아니다."""
    if not result.get("posted") or result.get("event") not in EVENTS:
        return
    repo, number = result.get("repo"), result.get("number")
    with _ledger() as rows:
        known = [r for r in rows if r.get("repo") == repo and r.get("number") == number
                 and r.get("kind") in ("request", "review")]
        last = known[-1] if known else {}
        _append({"kind": "verdict", "at": _now(), "repo": repo, "number": number,
                 "event": result["event"], "by": last.get("by") or last.get("author") or "",
                 "author": last.get("author") or ""})


def _epoch(at):
    try:
        return calendar.timegm(time.strptime(at or "", "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def backfill(repo, number, history, since):
    """GitHub 에 남은 요청·판정으로 장부의 빈 과거를 채운다. 채운 (요청, 판정) 수를 돌려준다.

    봇이 그때그때 적은 판정은 게시를 마친 시각이라 GitHub 의 제출 시각과 몇 초
    어긋난다. 같은 PR·같은 판정이 가까이 있으면 같은 것으로 본다 — 그래야 두 번
    돌려도 늘지 않는다.
    """
    author, added = history.get("author") or "", [0, 0]
    asked = sorted((r for r in history.get("requests") or []), key=lambda r: r["at"])
    with _ledger() as rows:
        mine = [r for r in rows if r.get("repo") == repo and r.get("number") == number]
        for req in asked:
            if req["at"] < since or any(r.get("kind") == "request" and r.get("at") == req["at"]
                                         for r in mine):
                continue
            _append({"kind": "request", "at": req["at"], "repo": repo, "number": number,
                     "by": req.get("by") or author, "author": author})
            added[0] += 1
        verdicts = [r for r in mine if r.get("kind") == "verdict"]
        for rev in history.get("reviews") or []:
            when = _epoch(rev["at"])
            if rev["at"] < since or when is None:
                continue
            if any(v.get("event") == rev["event"] and _epoch(v.get("at")) is not None
                   and abs(_epoch(v.get("at")) - when) <= 300 for v in verdicts):
                continue
            before = [r for r in asked if r["at"] <= rev["at"]]
            row = {"kind": "verdict", "at": rev["at"], "repo": repo, "number": number,
                   "event": rev["event"], "author": author,
                   "by": (before[-1].get("by") if before else "") or author}
            _append(row)
            verdicts.append(row)
            added[1] += 1
    return tuple(added)


def read():
    try:
        with open(path(), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def prune(days):
    """`days` 일보다 오래된 줄을 버린다. 버린 줄 수를 돌려준다."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    with _ledger() as rows:
        keep = [r for r in rows if (r.get("at") or "") >= cutoff]
        if len(keep) == len(rows):
            return 0
        tmp = path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for row in keep:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, path())
        return len(rows) - len(keep)


@contextmanager
def _ledger():
    """장부를 잠그고 지금 내용을 건넨다. 틱과 수동 리뷰가 동시에 적을 수 있다."""
    os.makedirs(store.STATE_DIR, exist_ok=True)
    with open(path() + ".lock", "a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield read()


def _append(row):
    with open(path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
