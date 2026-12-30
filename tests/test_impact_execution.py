from copy import deepcopy
from unittest.mock import Mock

import pytest
from lib import impact, reviewer, runtime, validation


CASE = 'checkout.spec.js::checkout adds shipping'
ASSERTION = "await expect(total).toHaveText('700')"


def audit(evidence, cwd='.', **overrides):
    answer = dict(id=evidence['impactRequirements'][0]['id'], case=CASE, verified=True,
                  file='@setup', assertion=ASSERTION, reason='checks total including shipping')
    answer.update(overrides)
    impact.audit(evidence, cwd, None, lambda prompt: {'checks': [answer]})


def case():
    row = impact.requirement('price.js', 'checkout.html', 'check shipping')
    test = dict(id='checkout', name='checkout', command='npx playwright test checkout.spec.js',
                covers=[row['id']], impactCases={row['id']: CASE}, scopeReason='check total', report='checkout.xml', required=True)
    plan = dict(testsApplicable=True, visualApplicable=False, tests=[test], setup=ASSERTION, browser='', start='',
                limitations=[], scenarios=[])
    evidence = dict(sha='abc', status='complete', testsApplicable=True, visualApplicable=False, impactRequirements=[row],
                    tests=[dict(test, status='passed', cases=[{'id': CASE, 'status': 'passed'}])], plan=plan)
    return row, plan, evidence


@pytest.mark.parametrize('change', [
    dict(required=False), dict(report=None), dict(scopeReason=''), dict(command='pytest'),
    dict(covers=[]), dict(status='baseline'), dict(cases=[]), dict(source='ci'),
    dict(cases=[{'id': CASE, 'status': 'skipped'}]), dict(requiredCases=['absent']),
    dict(reportError='broken'), dict(status='failed')])
def test_approval_requires_real_evidence(change):
    row, plan, evidence = case()
    assert not impact.plan_gaps(plan, [row])
    audit(evidence)
    assert not runtime.approval_block(evidence)
    evidence['tests'][0].update(change)
    assert '회귀' in runtime.approval_block(evidence)


def test_screen_needs_capture_for_this_scenario():
    row, plan, evidence = case()
    key = row['id']
    plan.update(tests=[], visualApplicable=True, browser=ASSERTION + "; await capture('%s')" % key,
                scenarios=['Buy and check total ' + key])
    evidence.update(tests=[], visualApplicable=True, testsApplicable=False, screenshots=['file.png'],
                    visual={'status': 'passed', 'complete': True})
    assert not impact.plan_gaps(plan, [row])
    assert runtime.approval_block(evidence)
    evidence['impactCaptures'] = [key]
    assert runtime.approval_block(evidence)
    audit(evidence, case='@browser', file='@browser')
    assert not runtime.approval_block(evidence)
    evidence['visual']['source'] = 'ci'
    assert runtime.approval_block(evidence)


def test_only_unconfirmed_candidates_can_be_excluded():
    row, plan, _ = case()
    plan.update(tests=[], unrelatedImpacts={row['id']: 'same name in another module'})
    assert impact.plan_gaps(plan, [row])
    assert not impact.plan_gaps(plan, [dict(row, candidate=True)])
    plan['unrelatedImpacts'][row['id']] = ''
    assert impact.plan_gaps(plan, [dict(row, candidate=True)])


def test_repair_and_policy_change_preserve_regression_obligation():
    row, plan, old = case()
    new = deepcopy(plan)
    new['tests'][0].pop('covers')
    new['tests'][0]['required'] = False
    carried = validation.carry(old)
    assert carried['impactRequirements'] == [row]
    assert 'tests' not in carried
    repaired, _ = validation.preserve(new, carried)
    assert not impact.plan_gaps(repaired, [row])


def test_rejected_plan_must_add_coverage_before_execution(tmp_path, monkeypatch):
    row, plan, _ = case()
    missing = deepcopy(plan)
    missing['tests'][0].pop('covers')
    model = Mock(side_effect=[missing, plan])
    monkeypatch.setattr(reviewer, '_run', model)
    meta = dict(_repo='o/r', _number=2, headRefOid='a', _impact=[row], _ci_evidence={'state': 'none'})
    accepted, _, _ = runtime._checked_plan(meta, [], tmp_path, {}, [], None, lambda _: None)
    assert model.call_count == 2 and row['id'] in model.call_args_list[0].args[0]
    assert '필수 회귀 검증' in model.call_args.args[0]
    assert not impact.plan_gaps(accepted, [row])


def test_no_new_credit_for_earlier_pass(tmp_path, monkeypatch):
    row, plan, old = case()
    old = deepcopy(old)
    old['tests'][0]['covers'] = []
    old['plan']['tests'][0]['covers'] = []
    monkeypatch.setattr(reviewer, 'STATE_DIR', str(tmp_path))
    monkeypatch.setattr(runtime, '_provision', lambda *a, **kw: {})
    monkeypatch.setattr(runtime.Container, 'close', lambda self: None)
    run = Mock(return_value=dict(plan['tests'][0], status='passed', cases=[dict(id=CASE, status='passed')]))
    monkeypatch.setattr(runtime, '_test', run)
    meta = dict(_repo='o/r', _number=1, headRefOid='abc', _impact=[row])
    result = runtime._collect_once(meta, [], tmp_path, {'baseline': False}, previous=old, fixed_plan=plan)
    run.assert_called_once()
    again = runtime._collect_once(meta, [], tmp_path, {'baseline': False}, previous=result, fixed_plan=plan)
    run.assert_called_once()
    audit(again)
    assert again['tests'][0]['reused'] and not runtime.approval_block(again)


def test_followup_runs_only_new_case_with_original_environment(tmp_path, monkeypatch):
    row, plan, old = case()
    old['plan']['setup'] = 'mkdir results\npip install tools'
    extra = impact.requirement('price.js', 'tax.py', 'apply tax')
    tax = dict(name='tax', command='pytest tax.py', covers=[extra['id']], required=True,
               scopeReason='total with tax', report='tax.xml', impactCases={extra['id']: 'tax::total'})
    monkeypatch.setattr(reviewer, 'STATE_DIR', str(tmp_path))
    monkeypatch.setattr(reviewer, '_run', Mock(return_value={'tests': [tax]}))
    monkeypatch.setattr(runtime, '_provision', lambda *a, **kw: {})
    monkeypatch.setattr(runtime.Container, 'close', lambda self: None)
    run = Mock(return_value=dict(tax, status='passed', cases=[dict(id='tax::total', status='passed')]))
    monkeypatch.setattr(runtime, '_test', run)
    meta = dict(_repo='o/r', _number=1, headRefOid='abc', _impact=[row, extra], _impactFollowUp=[extra])
    result = runtime._collect_once(meta, [], tmp_path, {'baseline': False}, previous=old)
    assert result['plan']['setup'] == old['plan']['setup']
    assert result['tests'][0]['reused']
    assert [call.args[1]['command'] for call in run.call_args_list] == ['pytest tax.py']
    assert not impact.plan_gaps(result['plan'], [row, extra])


def test_followup_replans_when_environment_changes(tmp_path, monkeypatch):
    row, plan, old = case()
    new = impact.requirement('price.js', 'tax.py', 'tax')
    full = deepcopy(plan)
    full['setup'] = 'install tax'
    full['tests'].append(dict(name='tax', command='pytest', covers=[new['id']], report='tax.xml',
                              scopeReason='tax', impactCases={new['id']: 'tax::total'}))
    monkeypatch.setattr(reviewer, '_run', Mock(side_effect=[{'tests': [], 'setup': 'install tax'}, full]))
    meta = dict(headRefOid='abc', _impact=[row, new], _impactFollowUp=[new], _ci_evidence={'state': 'none'})
    accepted, _, _ = runtime._checked_plan(meta, [], tmp_path, {}, [], old, lambda _: None)
    assert accepted['setup'] == 'install tax'
    assert not impact.plan_gaps(accepted, [row, new])


def test_focus_overrules_planner_exclusion(tmp_path):
    row, plan, old = case()
    old['impactRequirements'] = [dict(row, candidate=True)]
    plan['unrelatedImpacts'] = {row['id']: 'not related'}
    check = dict(source=row['source'], path=row['path'], status='ok', after='checkout adds shipping')
    payload = dict(runtime=old, coverage={'focus': {'impactChecks': [check]}})
    added = impact.additions(payload, [], tmp_path)
    assert len(added) == 1 and not added[0]['candidate'] and added[0]['browser']


def test_additional_checks_are_data_only(tmp_path):
    (tmp_path / 'checkout.html').write_text('<div></div>')
    row = dict(source='prices.js', path='checkout.html', behavior='verify total', browser=False,
               command='should never run')
    payload = {'_tasks': {'core': {'regressionChecks': [row, row]}}}
    files = [{'filename': 'prices.js'}]
    added = impact.additions(payload, files, tmp_path)
    assert len(added) == 1 and 'command' not in added[0] and added[0]['browser']
    row['path'] = '../checkout.html'
    with pytest.raises(ValueError):
        impact.additions(payload, files, tmp_path)


def test_unbound_hint_does_not_block_but_focus_confirmation_requires_fresh_proof(tmp_path):
    row, plan, evidence = case()
    hint = impact.requirement('price.js', 'test_release_data_proxy.py', 'helper name only', candidate=True)
    evidence['impactRequirements'].append(hint)
    audit(evidence)
    assert not impact.plan_gaps(plan, [row, hint])
    assert not impact.missing(evidence) and not runtime.approval_block(evidence)
    assert impact.retained(evidence) == [row, hint]
    check = dict(source=hint['source'], path=hint['path'], after='failure still reports 503', status='ok')
    required = impact.additions(dict(runtime=evidence, coverage={'focus': {'impactChecks': [check]}}), [], tmp_path)
    assert len(required) == 1 and not required[0]['candidate']
    evidence['impactRequirements'].extend(required)
    assert impact.missing(evidence) == required
    assert impact.plan_gaps(plan, required) == [required[0]['id']]
    assert runtime.approval_block(evidence)


@pytest.mark.parametrize('binding', ['case', 'screen', 'proof', 'capture', 'previous', 'replay'])
def test_incomplete_or_rejected_candidate_stays_mandatory(binding):
    row, plan, evidence = case()
    key = row['id']
    evidence.update(impactRequirements=[dict(row, candidate=True)], tests=[])
    plan.update(tests=[], unrelatedImpacts={key: 'same name'})
    if binding == 'case':
        plan['tests'] = [dict(impactCases={key: CASE})]
    elif binding == 'screen':
        plan['scenarios'] = [key + ' exercise checkout']
    elif binding == 'proof':
        evidence['impactProofs'] = {key: dict(verified=False)}
    elif binding == 'capture':
        evidence['impactCaptures'] = [key]
    elif binding == 'previous':
        evidence['requirements'] = [dict(covers=[key])]
    else:
        evidence['replayPlan'] = dict(tests=[dict(covers=[key])])
    assert runtime.approval_block(evidence)
    assert impact.retained(evidence) == [row]
    assert impact.plan_gaps(plan, impact.retained(evidence)) == [key]


def test_explicit_requirement_overrides_unrelated_static_hint():
    row, _, evidence = case()
    hint = dict(row, candidate=True)
    evidence.update(impactRequirements=impact.merge([hint], [row], [hint]), tests=[],
                    plan=dict(tests=[], unrelatedImpacts={row['id']: 'inventory file'}))
    assert impact.missing(evidence) == [row]
    assert runtime.approval_block(evidence)


def test_confirmed_candidate_cannot_be_excluded_on_retry():
    row, plan, evidence = case()
    hint = dict(row, candidate=True)
    evidence['impactRequirements'] = [hint]
    required = impact.merge(impact.retained(evidence), [hint])
    assert required == [row]
    assert impact.plan_gaps({'tests': [], 'unrelatedImpacts': {row['id']: 'ignore'}}, required)


def test_original_unrelated_navigation_case_cannot_approve():
    import runpy
    from pathlib import Path
    guard = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'review-bot'))['_guard_event']
    row, plan, evidence = case()
    plan['tests'][0].pop('impactCases')
    evidence['tests'][0].pop('impactCases')
    for test in (plan['tests'][0], evidence['tests'][0]):
        test.update(command='npx playwright test navigation.spec.ts', scopeReason='navigation smoke')
    evidence['tests'][0]['cases'] = [{'id': 'navigation.spec.ts::opens help', 'status': 'passed'}]
    assert impact.plan_gaps(plan, [row]) == [row['id']]
    assert guard('APPROVE', [], {'runtime': evidence}, {'allowedEvents': ['APPROVE', 'COMMENT']},
                 ci='success')[0] == 'COMMENT'


@pytest.mark.parametrize('cases', [
    [dict(id='help::navigation', status='passed')],
    [dict(id='help::navigation', status='passed'), dict(id=CASE, status='skipped', skipReason='not today')],
    [dict(id=CASE, status='passed', ambiguousId=True)],
    [dict(id=CASE, status='passed'), dict(id=CASE, status='passed')],
    [dict(id=CASE, status='flaky')]])
def test_wrong_or_unreliable_cases_never_reach_audit(cases):
    row, plan, evidence = case()
    audit(evidence)
    evidence['tests'][0]['cases'] = cases
    assert runtime.approval_block(evidence)
    run = Mock()
    impact.audit(evidence, '.', None, run)
    run.assert_not_called()


@pytest.mark.parametrize('change', [
    dict(case='wrong::name'), dict(verified=False), dict(verified='true'), dict(reason=''),
    dict(file='../outside.js'), dict(assertion='expect(a).toBe(9999)'), dict(file='@browser')])
def test_unsubstantiated_proof_is_not_a_pass(tmp_path, change):
    _, _, evidence = case()
    audit(evidence, tmp_path, **change)
    assert runtime.approval_block(evidence)


def test_audit_reuses_only_identical_evidence(tmp_path):
    row, plan, evidence = case()
    (tmp_path / 'checkout.spec.js').write_text(ASSERTION)
    audit(evidence, tmp_path, file='checkout.spec.js')
    assert not runtime.approval_block(evidence)
    cached = deepcopy(evidence)
    model = Mock(return_value={'checks': []})
    impact.audit(evidence, tmp_path, cached, model)
    model.assert_not_called()
    assert not runtime.approval_block(evidence)
    for change in ['sha', 'command', 'behavior', 'setup', 'case']:
        changed = deepcopy(cached)
        if change == 'sha':
            changed['sha'] = 'new'
        elif change == 'behavior':
            changed['impactRequirements'][0]['behavior'] = 'check refunds'
        elif change == 'setup':
            changed['plan']['setup'] = 'other setup'
        elif change == 'command':
            for test in (changed['plan']['tests'][0], changed['tests'][0]):
                test['command'] += ' --grep another'
        else:
            changed['tests'][0]['cases'][0]['id'] = 'other::case'
        assert runtime.approval_block(changed)
        impact.audit(changed, tmp_path, cached, model)
        assert runtime.approval_block(changed)


def test_repair_cannot_swap_the_case_to_a_passing_one():
    row, plan, evidence = case()
    newer = deepcopy(plan)
    newer['tests'][0]['impactCases'][row['id']] = 'navigation.spec.ts::opens help'
    repaired, _ = validation.preserve(newer, evidence)
    assert repaired['tests'][0]['impactCases'][row['id']] == CASE


def test_verifier_failure_does_not_grant_credit(tmp_path, monkeypatch):
    row, _, evidence = case()
    monkeypatch.setattr(runtime, '_collect_once', lambda *a, **kw: evidence)
    monkeypatch.setattr(reviewer, '_run', Mock(side_effect=reviewer.ReviewError('timeout')))
    result = runtime.collect({'_impact': [row], 'headRefOid': 'abc'}, [], tmp_path, {'recoveryAttempts': 0})
    assert runtime.approval_block(result)
    assert any('timeout' in problem for problem in result['limitations'])


def test_rejected_binding_can_be_corrected_without_dropping_original_test():
    row, plan, evidence = case()
    audit(evidence, verified=False)
    corrected = deepcopy(plan['tests'][0])
    corrected.update(id='corrected', name='shipping', command='npx playwright test shipping.spec.ts',
                     impactCases={row['id']: 'shipping.spec.ts::adds shipping'})
    repaired, _ = validation.preserve(dict(plan, tests=[corrected]), evidence)
    assert not impact.plan_gaps(repaired, [row])
    old = next(t for t in repaired['tests'] if t['id'] == 'checkout')
    assert old['required'] and old['requiredCases'] == [CASE] and not old['covers']
    assert not impact.retained(evidence)[0]['candidate']


def test_mixed_or_duplicate_case_bindings_are_rejected():
    row, plan, evidence = case()
    plan['tests'] *= 2
    assert impact.plan_gaps(plan, [row])
    assert runtime.approval_block(evidence)
    plan['tests'].pop()
    plan['tests'][0]['impactCases'][row['id']] = '*::shipping'
    assert impact.plan_gaps(plan, [row])
