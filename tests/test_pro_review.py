import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
import runpy

import pytest

from lib import config, pro_review, reviewer

AGENTS = ['code-reviewer', 'security-reviewer', 'silent-failure-hunter']
META = {'_repo': 'o/r', '_number': 1}


def file(name, line):
    return dict(filename=name, patch='@@ -0,0 +1 @@\n+' + line, additions=1)


def test_default_and_pro_settings_are_independent():
    cfg = config._merge(config.DEFAULTS, {'review': {'profile': 'pro', 'maxTurns': 12}})
    assert pro_review.configure(config.DEFAULTS) is config.DEFAULTS
    pro = pro_review.configure(cfg)
    assert pro['review']['model'] == pro['post']['judgeModel'] == 'sonnet'
    assert pro['review']['verify']['enabled'] and pro['review']['maxTurns'] == 12
    assert not pro['post']['polish']['enabled'] and cfg['post']['polish']['enabled']
    assert pro['review']['runtime'] == cfg['review']['runtime']


def test_specialists_get_only_selected_files():
    regular = file('invoice.py', 'return total')
    auth = file('login.py', 'check_permission(user)')
    retry = file('db.py', 'rollback()')
    group = [regular, auth, retry]
    plan = pro_review.plan(group, AGENTS + ['custom'])
    assert plan == {AGENTS[0]: group, AGENTS[1]: [auth], AGENTS[2]: [retry], 'custom': group}
    assert list(pro_review.plan([regular], AGENTS)) == AGENTS[:1]
    assert list(pro_review.plan([regular, {'filename': 'binary'}], AGENTS)) == AGENTS
    assert AGENTS[1] in pro_review.plan([dict(regular, patch='-check_permission()')], AGENTS)
    assert AGENTS[1] in pro_review.plan([dict(regular, previous_filename='auth.py')], AGENTS)


def test_sensitive_display_and_multiline_error_handlers_get_independent_review():
    display = file('panel.tsx', 'showRecipients(approval)')
    error = file('worker.py', 'except IOError as exc:\n+    mark_done()')
    plan = pro_review.plan([display, error], AGENTS)
    assert plan[AGENTS[1]] == [display]
    assert plan[AGENTS[2]] == [error]


def test_deferred_deletion_routes_both_sides_without_generic_ui_deletes():
    recorder = file('common/disposal_ledger/recorder.py', 'record(now)')
    storage = file('worker.py', 'return deferDeletion(key)')
    removed = dict(file('jobs.py', ''), patch='-if retention_until: return')
    ui = file('ui.ts', 'delete items[id]')
    completion = file('queue.py', 'mark_done(job)')
    plan = pro_review.plan([recorder, storage, removed, ui, completion], AGENTS)
    assert plan[AGENTS[1]] == [recorder, storage, removed]
    assert plan[AGENTS[2]] == [recorder, storage, removed, completion]


def test_shared_head_anchors_reach_each_pass_without_replacing_recon(tmp_path, monkeypatch):
    head = 'a' * 40
    searches, calls = [], {}
    files = [file('disposal_ledger/recorder.py', 'def record_disposal(job):'),
             file('storage.py', 'record_disposal(job)')]
    def search(cwd, revision, names):
        searches.append((revision, list(names)))
        return {'storage.py': {18: 'if erased:', 19: '    record_disposal(job)'},
                'tests/test_storage.py': {4: 'record_disposal(job)', 5: 'assert job.closed'}}
    def run(prompt, cwd, model, turns, timeout, tag, **kw):
        calls[tag] = prompt
        assert kw['mcp'] is mcp
        return {'findings': [], 'reviewComplete': True}
    mcp = type('MCP', (), {'tools': ['mcp__repomind__impact']})()
    monkeypatch.setattr(reviewer.exploration, '_contexts', search)
    monkeypatch.setattr(reviewer.agents_mod, 'role', lambda name: name)
    monkeypatch.setattr(reviewer, '_run', run)
    result = reviewer.review(dict(META, headRefOid=head), files, AGENTS, str(tmp_path), mcp=mcp,
                             batching={'profile': 'pro', 'batchMaxFiles': 1})
    assert result['coverage']['complete']
    assert searches == [(head, ['record_disposal'])]
    assert 'batch-001-silent-failure-hunter' in calls and 'integration-code-reviewer' in calls
    for prompt in calls.values():
        assert 'storage.py:19' in prompt and 'if erased:' in prompt and 'assert job.closed' in prompt
        assert '사전 정찰 — RepoMind' in prompt and '물리 삭제' in prompt


def test_shared_execution_keeps_missing_and_failed_cases_without_repeating_logs(tmp_path, monkeypatch):
    test = dict(name='contract', command='pytest all', status='failed', output='noisy setup' * 3000,
                requiredCases=['checkout', 'missing'], cases=[dict(id='checkout', status='failed')])
    meta = dict(META, _runtime=dict(status='complete', tests=[test], screenshots=['screen.png']))
    seen = []
    def run(prompt, *args, **kwargs):
        assert 'noisy setup' * 100 not in prompt
        assert 'screen.png' in prompt and 'checkout' in prompt and 'missing' in prompt
        assert '\"requiredMissingCount\": 2' in prompt
        details, = tmp_path.glob('.review-bot-material-*/check-000.json')
        assert json.loads(details.read_text()) == test
        seen.append(details)
        return dict(findings=[], reviewComplete=True)
    monkeypatch.setattr(reviewer, '_run', run)
    monkeypatch.setattr(reviewer.agents_mod, 'role', lambda name: name)
    reviewer.review(meta, [file('auth.py', 'permission()')], AGENTS, str(tmp_path),
                    batching={'profile': 'pro'}, parallel=False)
    assert len(seen) == 2 and seen[0] == seen[1] and not seen[0].exists()


def test_automatic_budget_scales_but_is_bounded_and_override_is_exact():
    small, medium, large = (pro_review.token_budget([{}] * n) for n in (8, 32, 56))
    assert 6_900_000 < small < medium < large
    assert medium > 23_600_000 and large == pro_review.token_budget([{}] * 500, 0)
    assert pro_review.token_budget([{}] * 56, 100) == 100
    for bad in (-1, True, 0.5, '100'):
        with pytest.raises(ValueError):
            pro_review.token_budget([], bad)


def test_risk_batch_coverage_and_retry(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(reviewer.agents_mod, 'role', lambda name: 'role-' + name)

    def run(prompt, cwd, model, turns, timeout, tag, **kw):
        calls.append(tag)
        if tag.endswith('code-reviewer'):
            assert '통합 검토' in prompt
            assert all('role-' + name in prompt for name in AGENTS)
        if tag.endswith('security-reviewer') and calls.count(tag) == 1:
            raise reviewer.ReviewError('timeout')
        return {'findings': [], 'reviewComplete': True, '_meta': {'cost_usd': 1}}

    monkeypatch.setattr(reviewer, '_run', run)
    def review(saved=None):
        return reviewer.review(META, [file('a.py', 'x'), file('b.py', 'permission()')],
                               AGENTS, str(tmp_path), parallel=False, previous_tasks=saved,
                               batching={'profile': 'pro', 'batchMaxFiles': 1, 'recoveryAttempts': 0})
    first = review()
    assert first['coverage']['planned'] == 3 and not first['coverage']['complete']
    calls.clear()
    calls.append('batch-002-security-reviewer')
    second = review(first['_tasks'])
    assert calls[1:] == ['batch-002-security-reviewer', 'integration-code-reviewer']
    assert second['coverage']['complete'] and second['_meta']['cost_usd'] == 2
    calls.clear()
    assert review(second['_tasks'])['_meta']['cost_usd'] == 0 and not calls


@pytest.mark.parametrize('complete', [None, False, 'true'])
def test_incomplete_budget_cannot_authorize_review(tmp_path, monkeypatch, complete):
    def run(prompt, cwd, model, turns, timeout, tag, **kwargs):
        return {'findings': [], 'reviewComplete': complete, '_meta': {'cost_usd': 1}}
    monkeypatch.setattr(reviewer, '_run', run)
    with pytest.raises(reviewer.ReviewError, match='완료 확인 누락'):
        reviewer.review(META, [file('a.py', 'return 1')], AGENTS, str(tmp_path),
                        batching={'profile': 'pro', 'recoveryAttempts': 0})


def test_pro_budget_uses_whole_pr_and_respects_configured_cap(tmp_path, monkeypatch):
    calls = {}
    def run(prompt, cwd, model, turns, timeout, tag, **kwargs):
        calls[tag] = turns
        return {'findings': [], 'reviewComplete': True}
    monkeypatch.setattr(reviewer, '_run', run)
    def limits(files, cap):
        reviewer.review(META, files, AGENTS, str(tmp_path), max_turns=cap, batching={'profile': 'pro'})
        return calls['batch-001-code-reviewer'], calls['batch-001-security-reviewer']
    small = [file('auth.py', 'return token')]
    core, specialist = limits(small, 40)
    assert 0 < specialist < core < 40
    assert limits(small, 6) == (6, 6)
    medium = small + [file('other.py', 'a' * 14000)]
    mid_core, mid_specialist = limits(medium, 40)
    assert core < mid_core < 40 and specialist < mid_specialist < 40
    assert limits(small + [file('other.py', 'a' * 49000)], 40) == (40, 40)


def finding(i, severity='suggestion'):
    return dict(path='a.py', line=i, title=str(i), severity=severity, body='test')


def answer(i, keep=True):
    return dict(id=i, verdict='TRUE_POSITIVE' if keep else 'FALSE_POSITIVE',
                reason='line', confidence=85 if keep else 10, severity='suggestion',
                impact='concrete' if keep else 'none')


def test_corroborated_blockers_share_one_read_and_preserve_evidence_on_resume(tmp_path, monkeypatch):
    first = dict(finding(8, 'blocking'), agent=AGENTS[0], body='`api.py:51` loses state')
    second = dict(first, agent=AGENTS[1], title='data loss', body='`api.py:51` save before commit')
    calls, cache = [], {}
    def run(prompt, *args, key):
        calls.append(key)
        return {'results': [dict(answer(1), duplicateOf=0), answer(0)]}
    monkeypatch.setattr(reviewer, '_run', run)
    for _ in range(2):
        kept, rejected, _ = reviewer.verify([first, second], META, str(tmp_path), batch_size=4, evidence=cache)
        unique, duplicates = reviewer.consolidate_verified(kept)
        assert not rejected and len(unique) == len(duplicates) == 1
        assert unique[0]['_verify']['corroboration'][0]['body'] == second['body']
    assert calls == ['results']
    # No live representative: a cached alias must survive by itself.
    kept, _, _ = reviewer.verify([second], META, str(tmp_path), batch_size=4, evidence=cache)
    assert reviewer.consolidate_verified(kept)[0] == kept


@pytest.mark.parametrize('target', [None, True, 7, 1])
def test_distinct_failures_on_the_same_line_survive(tmp_path, monkeypatch, target):
    items = [dict(finding(8), agent=role, body=body) for role, body in
             zip(AGENTS, ['`api.py:51` loses state', '`api.py:51` exposes another user'])]
    monkeypatch.setattr(reviewer, '_run', lambda *a, **kw: {'results': [answer(0), dict(answer(1), duplicateOf=target)]})
    kept, _, _ = reviewer.verify(items, META, str(tmp_path), batch_size=4)
    unique, duplicates = reviewer.consolidate_verified(kept)
    assert len(unique) == 2 and not duplicates
    bot = runpy.run_path(str(Path(reviewer.ROOT, 'review-bot')))
    inline, _ = bot['_validate'](unique, {'a.py': {'postable': {8}}}, {})
    assert len(inline) == 2


def test_verify_group_restores_ids_and_keeps_blockers_separate(tmp_path, monkeypatch):
    calls = []
    def run(prompt, *args, key):
        calls.append(key)
        assert prompt.count('marker-123') == 1
        return dict({'results': [answer(2, False), answer(0)]} if key == 'results' else answer(1),
                    _meta={'cost_usd': 2})
    monkeypatch.setattr(reviewer, '_run', run)
    kept, rejected, spent = reviewer.verify([finding(1), finding(2, 'blocking'), finding(3)],
        META, str(tmp_path), batch_size=4, patches={'a.py': '+marker-123'})
    assert sorted(calls) == ['results', 'verdict'] and spent == 4
    assert [f['line'] for f in kept] == [1, 2] and rejected[0]['line'] == 3


@pytest.mark.parametrize('rows', [[answer(0)], [answer(0), answer(0)], [answer(0), answer(3)],
                                  [answer(0), answer(True)], [answer(0), {}], None])
def test_incomplete_verification_does_not_drop_findings(tmp_path, monkeypatch, rows):
    monkeypatch.setattr(reviewer, '_run', lambda *a, **kw: {'results': rows, '_meta': {'cost_usd': 1}})
    kept, rejected, spent = reviewer.verify([finding(1), finding(2)], META, str(tmp_path), batch_size=4)
    assert len(kept) == 2 and not rejected and spent == 1
    assert all(f['_verify']['error'] for f in kept)


def test_ultra_weekly_gate_and_reset(tmp_path):
    path = tmp_path / 'snapshots.jsonl'
    now = datetime.now(timezone.utc)
    def check(**fields):
        row = dict(planName='Ultra', sevenDayPct=94.9, takenAt=now.isoformat())
        with path.open('a') as out:
            out.write(json.dumps(dict(row, **fields)) + '\n')
        return pro_review.quota_reason(path, now)
    assert '주간' in check(sevenDayPct=95)
    assert not check(sevenDayPct=0)
    assert '5시간' in check(fiveHourPct=95)
    assert check(fiveHourPct=None)
    assert check(planName='Pro')
    assert check(sevenDayPct=None)
    assert check(takenAt=(now - timedelta(minutes=31)).isoformat())
    assert not check(takenAt=(now - timedelta(minutes=30)).isoformat())


def test_quota_gate(tmp_path, monkeypatch):
    file_path = tmp_path / 'snapshots.jsonl'
    now = datetime.now(timezone.utc)
    def write(**kw):
        row = dict(takenAt=now.isoformat(), fiveHourPct=30, sevenDayPct=40)
        file_path.write_text(json.dumps(dict(row, **kw)) + '\n')
    assert pro_review.quota_reason(file_path)
    write()
    assert not pro_review.quota_reason(file_path, now)
    assert pro_review.quota_reason(file_path, now + timedelta(minutes=31))
    write(sevenDayPct=95)
    assert '주간' in pro_review.quota_reason(file_path)
    write(fiveHourPct=99)
    assert '5시간' in pro_review.quota_reason(file_path)
    bot = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'review-bot'))
    cfg = config._merge(config.DEFAULTS, {'repos': {'o/r': {'enabled': True}},
                        'review': {'profile': 'pro', 'usageSnapshots': str(file_path)}})
    for name, value in [('active_account', 'me'), ('env_for', {}), ('last_review_request', None),
                        ('pr_meta', {'state': 'OPEN', 'headRefOid': 'abc'})]:
        monkeypatch.setattr(bot['gh'], name, lambda *a, v=value, **kw: v)
    monkeypatch.setattr(bot['gh'], 'pr_files', lambda *a, **kw: pytest.fail('gate bypassed'))
    result = bot['process_pr']({'repo': 'o/r', 'number': 1}, cfg, {})
    assert result['deferred'] and not result['posted']


def test_meter_splits_phases_without_double_counting():
    from lib import usage
    usage.begin('o/r', 1, 'pro')
    first = {'usage': {'output_tokens': 10}, 'total_cost_usd': 1}
    usage.add(first, tag='batch-001-code-reviewer')
    usage.add({'usage': {'output_tokens': 15}, 'total_cost_usd': 2},
              resumed_from=first, tag='batch-001-code-reviewer')
    usage.add(first, tag='verify-group-0')
    usage.add(first, tag='integration-code-reviewer')
    usage.add(first, tag='batch-002-silent-failure-hunter')
    usage.finish()
    row = usage.read()[0]
    assert row['profile'] == 'pro' and row['output'] == 45
    assert row['stages']['batch']['output'] == 25
    assert row['reviewers']['code-reviewer']['output'] == 25
    assert row['reviewers']['silent-failure-hunter']['output'] == 10
    assert row['stages']['verify']['calls'] == 1


def test_retry_verifies_only_missing_or_changed_findings(tmp_path, monkeypatch):
    evidence = {}
    calls = []
    def run(prompt, cwd, model, turns, timeout, tag, **kwargs):
        calls.append(tag)
        if tag == 'verify-1' and calls.count(tag) == 1:
            raise reviewer.ReviewError('timeout')
        return dict(answer(0), _meta={'cost_usd': 1})
    monkeypatch.setattr(reviewer, '_run', run)
    items = [finding(1, 'blocking'), finding(2, 'blocking')]
    def run_verify():
        return reviewer.verify(items, META, str(tmp_path), batch_size=4, evidence=evidence, workers=1)
    assert run_verify()[0][1]['_verify']['error']
    assert run_verify()[2] == 1
    assert run_verify()[2] == 0
    items[0]['body'] = 'different claim'
    assert run_verify()[2] == 1
    assert calls == ['verify-0', 'verify-1', 'verify-1', 'verify-0']


def test_interrupted_reviewer_keeps_prior_task_without_repeating_it(tmp_path, monkeypatch):
    monkeypatch.setattr(reviewer.agents_mod, 'role', lambda name: name)
    calls = []
    progress = {}
    def run(prompt, cwd, model, turns, timeout, tag, **kw):
        calls.append(tag)
        return {'findings': [], 'reviewComplete': True, '_meta': {'cost_usd': 1}}
    def stop(tasks, focus):
        progress.update(tasks)
        raise KeyboardInterrupt
    monkeypatch.setattr(reviewer, '_run', run)
    args = (META, [file('a.py', 'return 1')], AGENTS, str(tmp_path))
    with pytest.raises(KeyboardInterrupt):
        reviewer.review(*args, batching={'profile': 'pro'}, task_saved=stop)
    out = reviewer.review(*args, batching={'profile': 'pro'}, previous_tasks=progress)
    assert out['coverage']['complete'] and out['_meta']['cost_usd'] == 0
    assert len(calls) == 1


def test_progress_does_not_cross_revision_or_account(tmp_path, monkeypatch):
    from lib import checkpoints, store
    monkeypatch.setattr(store, 'STATE_DIR', str(tmp_path))
    identity = dict(account='a', head='abc', base='def', review='x', runtime='y', decision='z')
    checkpoints.save_progress('o/r', 1, identity, 'when', 'review', [file('a', 'b')],
                              {'runtime': {'sha': 'abc'}, 'findings': [finding(1)]})
    for field in ('head', 'base', 'review', 'runtime', 'decision'):
        saved = checkpoints.latest_progress('o/r', 1, dict(identity, **{field: 'other'}), 'when')
        assert '_reuse' not in saved
    assert not checkpoints.latest_progress('o/r', 1, dict(identity, account='b'), 'when')
    assert '_reuse' not in checkpoints.latest_progress('o/r', 1, identity, 'another')
    assert not checkpoints.watching({'repos': {'o/r': {}}})
    assert checkpoints.latest_progress('o/r', 1, identity, 'when')['_reuse']['runtime']
