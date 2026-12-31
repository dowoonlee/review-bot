"""Provider refusal is neither spent PR tokens nor permission to retry."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest import mock

import pytest

from lib import reviewer, store, usage


@pytest.fixture(autouse=True)
def meter(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'STATE_DIR', str(tmp_path))
    usage.begin('o/r', 1, 'pro')
    usage.set_budget(100)
    yield
    usage.finish()


def refusal(**fields):
    return dict(type='result', is_error=True, result="You've hit your 5-hour limit",
                usage={'input_tokens': 0, 'output_tokens': 0}, **fields)


def test_zero_token_refusal_stops_queued_workers_without_poisoning_meter():
    with mock.patch.object(reviewer, '_invoke', return_value=(json.dumps(refusal()), '', 1)) as invoke:
        with pytest.raises(usage.RateLimited):
            reviewer._run('prompt', '.', 'sonnet', 1, 10, 'first')
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reviewer._run, 'prompt', '.', 'sonnet', 1, 10, str(i))
                       for i in range(3)]
            for future in futures:
                with pytest.raises(usage.RateLimited):
                    future.result()
    assert invoke.call_count == 1
    assert usage._METER['calls'] == 1
    assert not usage._METER.get('unmetered')


def test_partial_rate_limited_call_accounts_tokens_and_preserves_real_budget():
    with pytest.raises(usage.BudgetExceeded) as raised:
        usage.add(refusal(modelUsage={'sonnet': {'inputTokens': 70, 'outputTokens': 40}}))
    assert not raised.value.unmetered
    assert usage._METER['input'] == 70 and usage._METER['output'] == 40
    assert not usage._METER.get('unmetered')
    with pytest.raises(usage.BudgetExceeded):
        usage.check_budget()


def test_partial_rate_limited_call_below_budget_still_accounts_tokens():
    with pytest.raises(usage.RateLimited):
        usage.add(refusal(modelUsage={'sonnet': {'inputTokens': 30, 'outputTokens': 20}}))
    assert usage._METER['input'] == 30 and usage._METER['output'] == 20
    assert not usage._METER.get('unmetered')
    with pytest.raises(usage.RateLimited):
        usage.check_budget()


@pytest.mark.parametrize('tokens', [-1, 'not-a-number'])
def test_provider_refusal_with_corrupt_usage_keeps_unknown_spending_closed(tokens):
    with pytest.raises(usage.BudgetExceeded) as raised:
        usage.add(refusal(modelUsage={'sonnet': {'inputTokens': tokens}}))
    assert raised.value.unmetered
    with pytest.raises(usage.BudgetExceeded):
        usage.check_budget()


def test_successful_review_limit_discussion_is_not_provider_metadata():
    usage.add({'type': 'result', 'result': '{"summary": "rate_limit: you have hit your limit"}',
               'usage': {'input_tokens': 5}})
    usage.check_budget()
    assert usage._METER['input'] == 5


@pytest.mark.parametrize('envelope', [None, {}, {'type': 'result', 'is_error': True,
                                                'result': 'Internal server error'},
                                      {'usage': {'input_tokens': 0}}])
def test_unknown_failures_remain_fail_closed(envelope):
    with pytest.raises(usage.BudgetExceeded) as raised:
        usage.add(envelope)
    assert raised.value.unmetered
    with pytest.raises(usage.BudgetExceeded):
        usage.check_budget()


def test_real_budget_still_blocks_new_calls():
    usage.add({'usage': {'input_tokens': 100}})
    with pytest.raises(usage.BudgetExceeded) as raised:
        usage.check_budget()
    assert not raised.value.unmetered


def test_api_event_in_stream_retains_result_usage_and_never_salvages():
    event = {'type': 'assistant', 'error': 'rate_limit', 'isApiErrorMessage': True,
             'message': {'content': [{'type': 'text', 'text': "You've hit your 5-hour limit"}]},
             'quotaLimits': {'resetsAt': 2000, 'rateLimitType': 'five_hour'}}
    final = {'type': 'result', 'is_error': True, 'stop_reason': 'tool_use',
             'session_id': 'failed', 'usage': {'input_tokens': 10}}
    with mock.patch.object(usage.time, 'time', return_value=1000), \
         mock.patch.object(reviewer, '_invoke', return_value=(json.dumps(event) + '\n' + json.dumps(final), '', 1)) as invoke:
        with pytest.raises(usage.RateLimited) as raised:
            reviewer._run('prompt', '.', 'sonnet', 1, 10, 'stream')
    assert raised.value.retry_at == 2000 and raised.value.kind == 'five_hour'
    assert invoke.call_count == 1
    assert usage._METER['input'] == 10


@pytest.mark.parametrize('reset', [2000, '1970-01-01T00:33:20Z'])
def test_explicit_provider_reset(reset):
    with mock.patch.object(usage.time, 'time', return_value=1000):
        limited = usage.rate_limit(refusal(error={'type': 'rate_limit_error', 'reset_at': reset,
                                                  'account': 'me'}))
    assert limited.retry_at == 2000 and limited.account == 'me'


def test_preserved_cli_error_local_reset_has_explicit_timezone():
    observed = datetime(2026, 12, 30, 23, 55, tzinfo=timezone.utc).timestamp()
    event = {'type': 'assistant', 'error': 'rate_limit', 'isApiErrorMessage': True,
             'message': {'content': [{'type': 'text', 'text':
                 "You've hit your 5-hour limit · resets 1:30am (Asia/Seoul)"}]}}
    with mock.patch.object(usage.time, 'time', return_value=observed):
        limited = usage.rate_limit(event)
    assert limited.retry_at == datetime(2026, 12, 31, 16, 30, tzinfo=timezone.utc).timestamp()


def held(reason, at='1970-01-01T00:16:40+00:00'):
    return {'o/r#1': {'pending': True, 'sha': 'head', 'at': at, 'requestedAt': 'request',
                     'decision': {'reasons': [dict(message='hold', account='me', base='base',
                                                    limit=100, **reason)]}}}


def hold(data, path=None, now=1400, **kw):
    return store.budget_hold(data, 'o/r', 1, 'head', 'base', 'me', 'request', 100,
                             cfg={'review': {'usageSnapshots': str(path)}} if path else None,
                             now=now, **kw)


def snapshot(path, stamp=1350, pct=10):
    path.write_text(json.dumps({'takenAt': datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                               'sevenDayPct': pct, 'fiveHourPct': 10}) + '\n')


def test_no_reset_requires_cooldown_and_new_healthy_snapshot(tmp_path):
    path = tmp_path / 'quota.jsonl'
    data = held({'code': 'PROVIDER_RATE_LIMIT', 'observedAt': 1000, 'retryAt': None})
    snapshot(path, stamp=1100)
    assert hold(data, path, now=1200) == 'hold'
    assert hold(data, now=1400) == 'hold'
    snapshot(path, stamp=1000)
    assert hold(data, path) == 'hold'
    snapshot(path, pct=95)
    assert hold(data, path) == 'hold'
    snapshot(path)
    assert hold(data, path) is None


@pytest.mark.parametrize('stamp', [None, 'invalid', float('nan'), float('inf')])
def test_provider_hold_without_valid_observation_cannot_resume(stamp, tmp_path):
    path = tmp_path / 'quota.jsonl'
    snapshot(path)
    assert hold(held({'code': 'PROVIDER_RATE_LIMIT', 'observedAt': stamp}), path) == 'hold'


@pytest.mark.parametrize('contents', [
    'not-json\n',
    json.dumps({'takenAt': 'invalid', 'sevenDayPct': 0, 'fiveHourPct': 0}) + '\n',
    json.dumps({'takenAt': '1970-01-01T00:58:21Z', 'sevenDayPct': 0, 'fiveHourPct': 0}) + '\n',
    json.dumps({'takenAt': '1970-01-01T00:22:30Z', 'sevenDayPct': None, 'fiveHourPct': 0}) + '\n',
])
def test_corrupt_or_future_quota_never_releases_provider_hold(contents, tmp_path):
    path = tmp_path / 'quota.jsonl'
    path.write_text(contents)
    assert hold(held({'code': 'PROVIDER_RATE_LIMIT', 'observedAt': 1000}), path) == 'hold'


def test_stale_quota_never_releases_provider_hold(tmp_path):
    path = tmp_path / 'quota.jsonl'
    snapshot(path)
    assert hold(held({'code': 'PROVIDER_RATE_LIMIT', 'observedAt': 1000}), path, now=4000) == 'hold'


def test_explicit_reset_cannot_be_bypassed_by_snapshot(tmp_path):
    path = tmp_path / 'quota.jsonl'
    snapshot(path)
    data = held({'code': 'PROVIDER_RATE_LIMIT', 'observedAt': 1000, 'retryAt': 1500})
    assert hold(data, path) == 'hold'
    assert hold(data, path, now=1500) == 'hold'
    snapshot(path, stamp=1500)
    assert hold(data, path, now=1500) == 'hold'
    snapshot(path, stamp=1501)
    assert hold(data, path, now=1501) is None


@pytest.mark.parametrize('reason', [
    {'code': 'TOKEN_BUDGET', 'unmetered': False},
    {'code': 'TOKEN_BUDGET', 'unmetered': True, 'meterVersion': 2},
    {'code': 'TOKEN_METERING_UNKNOWN', 'unmetered': True, 'meterVersion': 2},
])
def test_new_unknown_and_true_spending_holds_never_clear_from_quota(reason, tmp_path):
    path = tmp_path / 'quota.jsonl'
    snapshot(path)
    assert hold(held(reason), path) == 'hold'


def test_legacy_unmetered_hold_requires_provider_error_provenance_to_recover(tmp_path):
    path = tmp_path / 'quota.jsonl'
    data = held({'code': 'TOKEN_BUDGET', 'unmetered': True})
    assert hold(data) == 'hold'
    snapshot(path, stamp=1000)
    assert hold(data, path) == 'hold'
    snapshot(path, stamp=1350)
    assert hold(data, path) == 'hold'
    assert hold(held({'code': 'TOKEN_BUDGET', 'unmetered': True}, at='invalid'), path) == 'hold'


def test_new_request_or_coordinates_do_not_inherit_provider_hold(tmp_path):
    data = held({'code': 'PROVIDER_RATE_LIMIT', 'observedAt': 1000})
    for index, value in [(3, 'other-head'), (4, 'other-base'), (5, 'other-account'), (6, 'new-request')]:
        args = [data, 'o/r', 1, 'head', 'base', 'me', 'request', 100]
        args[index] = value
        assert store.budget_hold(*args, now=1100) is None
