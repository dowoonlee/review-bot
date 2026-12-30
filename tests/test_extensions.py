from lib import extensions, obligations, policy, runtime, validation


def test_extension_checks_only_when_relevant(tmp_path):
    manifest = tmp_path / extensions.ROOT / 'manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{}')
    for path in ('README.md', 'services/frontend/src/App.tsx', extensions.ROOT + 'README.md',
                 extensions.ROOT + 'tests/cdpExecutor.test.mjs'):
        assert not extensions.checks([{'filename': path}], tmp_path)
    checks = extensions.checks([{'filename': extensions.ROOT + 'src/cdpExecutor.mjs'}], tmp_path)
    assert len(checks) == 1 and checks[0]['mouse'] and not checks[0]['archive']


def test_each_changed_distribution_requires_its_own_real_check(tmp_path):
    manifest = tmp_path / extensions.ROOT / 'manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{}')
    files = [{'filename': extensions.ROOT + 'src/cdpExecutor.mjs'}] + [
        {'filename': extensions.DOWNLOADS + asset + suffix}
        for asset in extensions.ASSETS for suffix in ('.zip', '.release.json')]
    checks = extensions.checks(files, tmp_path)
    assert len(checks) == 4
    plan = {'tests': [], 'testsApplicable': False}
    extensions.add_checks(plan, files, tmp_path)
    extensions.add_checks(plan, files, tmp_path)
    assert plan['testsApplicable'] and len(plan['tests']) == 4
    assert not obligations.plan_gaps(plan, checks)
    evidence = {'status': 'complete', 'testsApplicable': True, 'visualApplicable': False,
                'requiredChecks': checks, 'tests': [dict(t, status='passed') for t in plan['tests']]}
    assert not runtime.approval_block(evidence)
    evidence['tests'].pop()
    assert runtime.approval_block(evidence)
    plan['tests'][0]['command'] = 'true'
    assert obligations.plan_gaps(plan, checks)


def test_missing_node_executable_is_environment_repair():
    case = {'status': 'failed', 'message': 'Error: spawnSync unzip ENOENT'}
    assert validation.missing_tool(case) == 'unzip'
    assert validation.failure_kind({'status': 'failed', 'cases': [case]}) == 'plan'


def test_feature_change_requires_real_scenario_and_not_just_load(tmp_path):
    manifest = tmp_path / extensions.ROOT / 'manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{}')
    files = [{'filename': extensions.ROOT + 'src/background.js'}]
    plan = {'tests': [], 'testsApplicable': False}
    extensions.add_checks(plan, files, tmp_path)
    checks = extensions.checks(files, tmp_path)
    assert obligations.plan_gaps(plan, checks)
    plan['tests'].append({'name': 'feature', 'required': True, 'covers': [extensions.SCENARIO],
                          'scopeReason': 'real background behavior', 'command':
                          'xvfb-run -a node /opt/review-extension/browser.mjs services/chrome-extension scenario /work/probe.mjs'})
    assert not obligations.plan_gaps(plan, checks)
    plan['tests'][-1]['command'] = 'true'
    assert obligations.plan_gaps(plan, checks)


def test_fixed_package_check_is_artifact_evidence_without_judge_mapping(tmp_path):
    manifest = tmp_path / extensions.ROOT / 'manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{}')
    path = extensions.DOWNLOADS + extensions.ASSETS[0] + '.zip'
    checks = extensions.checks([{'filename': path}], tmp_path)
    tests = [dict(extensions.spec(check), status='passed') for check in checks]
    payload = {'ci_evidence': {'sha': 'head'}, 'runtime': {'sha': 'head', 'status': 'complete',
               'tests': tests, 'requiredChecks': checks}}
    assert path in policy.artifact_checks(payload)
    tests[0]['command'] = 'true'
    assert path not in policy.artifact_checks(payload)


def test_scenario_may_enter_the_directory_it_already_runs_in():
    check = {'inputs': ['services/chrome-extension']}
    run = 'xvfb-run -a node /opt/review-extension/browser.mjs services/chrome-extension scenario /work/probe.mjs'
    matches = lambda command: extensions.scenario_matches({'command': command, 'scopeReason': 'x'}, check)
    assert matches(run) and matches('cd /work && ' + run)
    assert not matches('cd /tmp && ' + run) and not matches('true && ' + run) and not matches(run + ' || true')
