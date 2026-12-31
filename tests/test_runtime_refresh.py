import copy
import tempfile
import unittest
from unittest import mock

from lib import runtime


class RuntimeRefreshTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cwd = self.directory.name
        self.meta = {'headRefOid': 'fixed-head', 'baseRefOid': 'fixed-base',
                     '_ci_evidence': {'sha': 'fixed-head', 'state': 'success', 'checks': []}}
        self.cfg = {}

    def evidence(self, *tests, visual=False):
        specs = [{k: v for k, v in t.items() if k not in (
            'status', 'failureKind', 'output', 'cases', 'exitCode', 'source')} for t in tests]
        plan = {'testsApplicable': bool(tests), 'visualApplicable': visual,
                'tests': specs, 'setup': '', 'start': 'start-app' if visual else '',
                'browser': 'assert screen' if visual else '',
                'scenarios': ['changed state'] if visual else [], 'limitations': []}
        return {'sha': 'fixed-head', 'baseSha': 'fixed-base', 'status': 'complete',
                'plan': plan, 'tests': list(tests), 'testsApplicable': bool(tests),
                'visualApplicable': visual, 'changedFiles': [],
                'executionConfig': runtime._execution_config(self.cfg), 'limitations': []}

    def test_empty_ci_annotations_do_not_discard_recorded_local_outcomes(self):
        for status in ('passed', 'baseline', 'failed', 'not_run'):
            with self.subTest(status=status):
                prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py', status=status))
                prior['plan']['tests'][0].update(ciChecks=[], ciReason='')
                updated = runtime.refresh_ci(prior, self.meta)
                self.assertEqual(updated['tests'][0]['status'], status)
        prior['plan']['tests'][0]['ciChecks'] = ['different-ci']
        self.assertEqual(runtime.refresh_ci(prior, self.meta)['tests'][0]['status'], 'not_run')

    def test_executed_result_preserves_ci_mapping_for_later_identity_checks(self):
        from types import SimpleNamespace
        spec = dict(id='unit', name='unit', command='pytest test_unit.py', required=True,
                    ciChecks=['unit-ci'], ciReason='same behavior')
        with tempfile.TemporaryDirectory() as directory:
            container = SimpleNamespace(environment={}, directory=directory,
                                        shell=mock.Mock(return_value=dict(status='passed', exitCode=0, output='ok')))
            result = runtime._execute_test(container, spec, {})
        self.assertEqual(result['ciChecks'], spec['ciChecks'])
        self.assertEqual(result['ciReason'], spec['ciReason'])
        self.assertTrue(runtime._same_check(spec, result))
        self.assertFalse(runtime._same_check(dict(spec, command='pytest different.py'), result))

    def test_completed_facts_need_no_execution_or_paid_plan(self):
        prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'))
        before = copy.deepcopy(prior)
        with mock.patch.object(runtime, '_plan') as planner, mock.patch.object(runtime, 'Container') as container:
            refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
            self.assertFalse(needs)
            plan, required, cost = runtime._checked_plan(
                self.meta, [], self.cwd, self.cfg, [], refreshed, lambda _: None)
        planner.assert_not_called()
        container.assert_not_called()
        self.assertEqual(prior, before)
        self.assertEqual(refreshed['tests'][0]['status'], 'passed')
        self.assertEqual(plan['tests'][0]['command'], 'pytest test_unit.py')
        self.assertEqual(cost, 0)

    def test_missing_required_database_check_preserves_passed_sibling(self):
        prior = self.evidence(
            dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'),
            dict(id='db', name='db', command='pytest test_database.py', status='not_run', requires=['postgres']))
        prior['plan'].update(services=['postgres'], databaseSetup='prepare-database')
        prior['status'] = 'incomplete'
        prior['limitations'] = ['database setup did not finish']
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertTrue(needs)
        self.assertEqual([t['status'] for t in refreshed['tests']], ['passed', 'not_run'])

    def test_optional_infrastructure_does_not_force_execution(self):
        prior = self.evidence(
            dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'),
            dict(id='types', name='types', command='tsc', required=False,
                 status='failed', exitCode=134, output='Aborted'))
        prior['status'] = 'incomplete'
        prior['limitations'] = ['old container failure']
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertFalse(needs)
        self.assertEqual(refreshed['tests'][1]['status'], 'failed')
        self.assertEqual(runtime.approval_block(refreshed), '')

    def test_explicit_passing_scope_can_discharge_broad_infrastructure(self):
        prior = self.evidence(
            dict(id='types', name='types', command='tsc', status='failed', exitCode=134,
                 scopeChecks=['scope'], scopeReason='changed contract'),
            dict(id='scope', name='scope', command='pytest test_contract.py', status='passed'))
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertFalse(needs)
        self.assertEqual(runtime.approval_block(refreshed), '')

    def test_product_failure_is_retained_without_meaningless_retry(self):
        prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py',
                                   status='failed', exitCode=1, output='AssertionError: broken contract'))
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertFalse(needs)
        self.assertEqual(refreshed['tests'][0]['status'], 'failed')
        self.assertTrue(runtime.approval_block(refreshed))

    def test_actual_ui_failure_is_retained_even_with_successful_mapped_ci(self):
        prior = self.evidence(visual=True)
        prior['plan'].update(visualCiChecks=['browser'], visualCiReason='same scenario')
        prior.update(visual={'status': 'failed', 'summary': 'wrong label'},
                     browser={'status': 'failed', 'output': 'AssertionError: wrong label'})
        self.meta['_ci_evidence']['checks'] = [{'name': 'browser', 'conclusion': 'SUCCESS'}]
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertFalse(needs)
        self.assertEqual(refreshed['visual']['status'], 'failed')
        self.assertTrue(runtime.approval_block(refreshed))

    def test_changed_environment_invalidates_success_without_fabricating_pass(self):
        prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'))
        refreshed, needs = runtime.refresh_evidence(
            self.meta, [], self.cwd, {'image': 'different-image'}, prior)
        self.assertTrue(needs)
        self.assertEqual(refreshed['tests'][0]['status'], 'not_run')
        self.assertEqual(refreshed['retainedTests'][0]['status'], 'passed')

    def test_new_current_obligation_rejects_old_plan_before_any_paid_call(self):
        prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'))
        files = [{'filename': 'crate/src/lib.rs', 'status': 'modified'}]
        from pathlib import Path
        Path(self.cwd, 'crate').mkdir()
        Path(self.cwd, 'crate/Cargo.toml').write_text('[package]\nname="crate"\nversion="0.1.0"\n')
        with mock.patch.object(runtime, '_plan') as planner:
            _, needs = runtime.refresh_evidence(self.meta, files, self.cwd, self.cfg, prior)
        self.assertTrue(needs)
        self.assertIn('planError', self.meta['_evidenceRefresh'])
        planner.assert_not_called()

    def test_same_id_is_not_permission_to_reuse_changed_command_or_binding(self):
        result = dict(id='unit', name='unit', command='pytest old.py', status='passed',
                      report='old.xml', covers=['reg-one'], impactCases={'reg-one': 'test_old'})
        for change in ({'command': 'pytest new.py'}, {'report': 'new.xml'},
                       {'required': False}, {'impactCases': {'reg-one': 'test_new'}},
                       {'image': {'dockerfile': 'Dockerfile', 'context': '.'}}):
            with self.subTest(change=change):
                self.assertFalse(runtime._same_check(dict(result, **change), result))

    def test_legacy_requires_recorded_resolved_image_and_toolchain(self):
        prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'))
        prior.pop('executionConfig')
        prior.update(image={'image': runtime.DEFAULT_IMAGE, 'playwright': runtime.BROWSER_VERSION,
                            'source': 'config', 'repositoryPlaywright': None},
                     toolchain={'status': 'passed'}, tools={})
        with mock.patch.object(runtime, 'repository_playwright', return_value=None), \
                mock.patch.object(runtime, 'repository_tools', return_value={}), \
                mock.patch.object(runtime, 'required_test_tools', return_value=[]):
            refreshed, needs = runtime.refresh_evidence(
                self.meta, [], self.cwd,
                {'caBundle': '/bootstrap-trust-bundle', 'imageBuild': {'enabled': True}}, prior)
            self.assertFalse(needs)
            self.assertEqual(refreshed['tests'][0]['status'], 'passed')
            prior.pop('toolchain')
            refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
            self.assertTrue(needs)
            self.assertEqual(refreshed['tests'][0]['status'], 'not_run')

    def test_repair_planner_is_bounded_to_one_call_for_refresh(self):
        prior = self.evidence(dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'))
        refreshed, _ = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.meta['_runtime_retry'] = {'failures': 'setup failed'}
        with mock.patch.object(runtime, '_plan', return_value=copy.deepcopy(prior['plan'])) as planner:
            runtime._checked_plan(self.meta, [], self.cwd, self.cfg, [], refreshed, lambda _: None)
            with self.assertRaisesRegex(runtime.ExecutionError, '1회'):
                runtime._checked_plan(self.meta, [], self.cwd, self.cfg, [], refreshed, lambda _: None)
        self.assertEqual(planner.call_count, 1)

    def test_plan_cannot_drop_measured_product_failure(self):
        broken = dict(id='regression', name='regression', command='pytest test_regression.py',
                      required=False, status='failed', output='AssertionError: broken product')
        prior = self.evidence(
            dict(id='unit', name='unit', command='pytest test_unit.py', status='passed'), broken)
        prior['plan']['tests'] = prior['plan']['tests'][:1]
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertTrue(any(t['id'] == 'regression' and t['status'] == 'failed'
                            for t in refreshed['tests']))
        self.assertFalse(needs)
        self.assertTrue(runtime.approval_block(refreshed))

    def test_new_head_is_refused_instead_of_falling_back(self):
        prior = self.evidence()
        prior['sha'] = 'other-head'
        with self.assertRaises(runtime.ExecutionError):
            runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)

    def test_current_ci_can_fill_not_run_but_not_replace_local_failure(self):
        spec = dict(id='unit', name='unit', command='pytest test_unit.py',
                    ciChecks=['unit'], ciReason='same command')
        self.meta['_ci_evidence']['checks'] = [{'name': 'unit', 'conclusion': 'SUCCESS'}]
        prior = self.evidence(dict(spec, status='not_run'))
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertFalse(needs)
        self.assertEqual(refreshed['tests'][0]['source'], 'ci')
        prior = self.evidence(dict(spec, status='failed', output='AssertionError'))
        refreshed, needs = runtime.refresh_evidence(self.meta, [], self.cwd, self.cfg, prior)
        self.assertFalse(needs)
        self.assertEqual(refreshed['tests'][0]['status'], 'failed')
