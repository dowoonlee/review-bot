"""`--no-cov` without pytest-cov stops pytest before any test; the flag alone is dropped."""
import tempfile
import unittest
from unittest import mock

from lib import runtime


USAGE = ('ERROR: usage: pytest [options] [file_or_dir] [file_or_dir] [...]\n'
         'pytest: error: unrecognized arguments: %s\n  inifile: /work/svc/pytest.ini\n')
SPEC = {'id': 'aw', 'name': 'aw', 'report': 'results/aw.xml',
        'command': 'cd svc && uv run pytest tests/test_a.py -p no:cacheprovider --no-cov --junitxml=/work/results/aw.xml'}


def unstarted(arguments='--no-cov', code=4):
    return {'status': 'failed', 'exitCode': code, 'output': USAGE % arguments, 'reportError': 'no report'}


def passed():
    return {'status': 'passed', 'exitCode': 0, 'output': '', 'cases': [{'id': 'a', 'status': 'passed'}]}


class NoCovRepairTests(unittest.TestCase):
    def run_test(self, *attempts, spec=SPEC):
        with tempfile.TemporaryDirectory() as tmp:
            container = runtime.Container(tmp, {})
            with mock.patch.object(runtime, '_run_test', side_effect=list(attempts)) as run:
                result = runtime._test(container, spec, {})
        return result, run

    def test_unknown_no_cov_is_dropped_and_the_command_runs_once_more(self):
        result, run = self.run_test(unstarted(), passed())
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['commandRepair'], {'removed': ['--no-cov'],
                                                   'firstAttempt': {'status': 'failed', 'exitCode': 4}})
        self.assertEqual(run.call_args_list[1].args[1]['command'],
                         'cd svc && uv run pytest tests/test_a.py -p no:cacheprovider --junitxml=/work/results/aw.xml')
        self.assertEqual(run.call_args_list[1].args[1]['id'], 'aw')

    def test_trailing_flag_is_dropped(self):
        spec = dict(SPEC, command='cd svc && uv run pytest tests/test_a.py --no-cov')
        _, run = self.run_test(unstarted(), passed(), spec=spec)
        self.assertEqual(run.call_args_list[1].args[1]['command'], 'cd svc && uv run pytest tests/test_a.py')

    def test_a_repaired_command_that_fails_stays_failed(self):
        failing = {'status': 'failed', 'exitCode': 1, 'output': '', 'cases': [{'id': 'a', 'status': 'failed', 'message': 'assert 1 == 2'}]}
        result, run = self.run_test(unstarted(), failing)
        self.assertEqual((result['status'], result['failureKind'], run.call_count), ('failed', 'test', 2))

    def test_other_unknown_arguments_are_left_to_the_replan(self):
        for arguments in ('--no-cov --desktop-pg-url-env=DATABASE_URL', '--desktop-pg-url-env=DATABASE_URL'):
            result, run = self.run_test(unstarted(arguments))
            self.assertEqual((run.call_count, result['failureKind']), (1, 'plan'))
            self.assertNotIn('commandRepair', result)

    def test_only_a_pytest_usage_error_triggers_the_repair(self):
        result, run = self.run_test(unstarted(code=1))
        self.assertEqual(run.call_count, 1)
        self.assertNotIn('commandRepair', result)


if __name__ == '__main__':
    unittest.main()
