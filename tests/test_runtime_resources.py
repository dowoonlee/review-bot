import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from lib import runtime


class RuntimeResourceTests(unittest.TestCase):
    def container(self, directory):
        container = runtime.Container(directory, {})
        container.command = mock.Mock(return_value={'status': 'passed', 'exitCode': 0, 'output': ''})
        container.shell = mock.Mock(return_value={'status': 'passed', 'exitCode': 0, 'output': ''})
        return container

    def test_repository_script_heap_is_read_without_changing_the_command(self):
        with tempfile.TemporaryDirectory() as directory:
            container = self.container(directory)
            container.command.return_value['output'] = json.dumps({
                'type-check': 'pnpm run check:types',
                'check:types': 'NODE_OPTIONS=--max-old-space-size=8192 tsc --noEmit',
                'unrelated': 'node --max-old-space-size=16384 build.js'})
            command = 'cd services/frontend && pnpm run type-check'
            self.assertEqual(runtime._node_heap(container, command), 8192)
            args = container.command.call_args.args[0]
            self.assertEqual(args[:5], ['docker', 'exec', '-w', '/work/services/frontend', container.name])
            self.assertNotIn('--max-old-space-size', args[-1])

    def test_eight_gib_heap_gets_ten_gib_only_during_exact_command_execution(self):
        gib = runtime._GIB
        with tempfile.TemporaryDirectory() as directory:
            container = self.container(directory)
            spec = {'id': 'types', 'name': 'types', 'command': 'cd frontend && pnpm type-check'}
            original = {'Memory': 6 * gib, 'MemorySwap': 12 * gib}
            def execute(actual, test, cfg, environment):
                self.assertEqual(test['command'], spec['command'])
                self.assertEqual(container.command.call_count, 1)
                self.assertEqual(container.command.call_args.args[0][3], str(10 * gib))
                return dict(test, status='passed', exitCode=0)
            with mock.patch.object(runtime, '_node_heap', return_value=8192), \
                    mock.patch.object(runtime, '_memory_snapshot', return_value=(original, 12 * gib)), \
                    mock.patch.object(runtime, '_execute_test', side_effect=execute):
                result = runtime._run_test(container, spec, {})
            self.assertEqual(result['command'], spec['command'])
            self.assertEqual(result['resourcePolicy']['allocatedBytes'], 10 * gib)
            self.assertEqual(container.command.call_args.args[0], [
                'docker', 'update', '--memory', str(6 * gib), '--memory-swap', str(12 * gib), container.name])

    def test_insufficient_capacity_reports_infrastructure_without_running_or_rewriting(self):
        gib = runtime._GIB
        with tempfile.TemporaryDirectory() as directory:
            container = self.container(directory)
            spec = dict(id='types', name='types', command='pnpm type-check', required=False)
            with mock.patch.object(runtime, '_node_heap', return_value=8192), \
                    mock.patch.object(runtime, '_memory_snapshot', return_value=(
                        {'Memory': 6 * gib, 'MemorySwap': 12 * gib}, 8 * gib)), \
                    mock.patch.object(runtime, '_execute_test') as execute:
                result = runtime._run_test(container, spec, {})
            execute.assert_not_called()
            container.command.assert_not_called()
            self.assertEqual((result['status'], result['failureKind']), ('not_run', 'infrastructure'))
            self.assertEqual(result['command'], spec['command'])
            self.assertFalse(result['required'])

    def test_memory_is_returned_when_execution_raises(self):
        gib = runtime._GIB
        with tempfile.TemporaryDirectory() as directory:
            container = self.container(directory)
            with mock.patch.object(runtime, '_node_heap', return_value=8192), \
                    mock.patch.object(runtime, '_memory_snapshot', return_value=(
                        {'Memory': 6 * gib, 'MemorySwap': 12 * gib}, 12 * gib)), \
                    mock.patch.object(runtime, '_execute_test', side_effect=RuntimeError('quota pause')):
                with self.assertRaisesRegex(RuntimeError, 'quota pause'):
                    runtime._run_test(container, {'command': 'pnpm type-check'}, {})
            self.assertEqual(container.command.call_args.args[0][3], str(6 * gib))

    def test_heap_above_cap_is_not_admitted_even_on_large_host(self):
        with tempfile.TemporaryDirectory() as directory:
            container = self.container(directory)
            with mock.patch.object(runtime, '_node_heap', return_value=16384), \
                    mock.patch.object(runtime, '_memory_snapshot') as snapshot, \
                    mock.patch.object(runtime, '_execute_test') as execute:
                result = runtime._run_test(container, {'command': 'pnpm type-check'}, {})
            snapshot.assert_not_called()
            execute.assert_not_called()
            self.assertEqual(result['failureKind'], 'infrastructure')

    def test_snapshot_reserves_host_vm_headroom_and_all_other_containers(self):
        gib = runtime._GIB
        current = {'Name': '/head', 'HostConfig': {'Memory': 6 * gib, 'MemorySwap': 12 * gib}}
        others = [{'Name': '/postgres', 'HostConfig': {'Memory': gib}},
                  {'Name': '/another-review', 'HostConfig': {'Memory': 6 * gib}}]
        with mock.patch.object(runtime, '_resource_json', side_effect=[16 * gib, [current, *others]]), \
                mock.patch.object(runtime.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='head postgres another-review\n')), \
                mock.patch.object(runtime, '_host_memory', return_value=(32 * gib, 16 * gib)):
            original, available = runtime._memory_snapshot('head')
        self.assertEqual(original, current['HostConfig'])
        self.assertEqual(available, 16 * gib - (16 * gib // 5) - 7 * gib)
        self.assertLess(available, 10 * gib)

    def test_busy_host_prevents_growth_even_when_docker_vm_has_capacity(self):
        gib = runtime._GIB
        current = {'Name': '/head', 'HostConfig': {'Memory': 6 * gib, 'MemorySwap': 12 * gib}}
        with mock.patch.object(runtime, '_resource_json', side_effect=[32 * gib, [current]]), \
                mock.patch.object(runtime.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='head\n')), \
                mock.patch.object(runtime, '_host_memory', return_value=(64 * gib, 8 * gib)):
            _, available = runtime._memory_snapshot('head')
        self.assertEqual(available, 6 * gib)
        self.assertLess(available, 10 * gib)

    def test_required_broad_infrastructure_is_covered_only_by_explicit_successful_local_scope(self):
        broad = dict(id='types', name='FE type-check', command='pnpm type-check', required=True,
                     status='failed', failureKind='test', exitCode=137, output='Killed',
                     scopeChecks=['changed-types'])
        scope = dict(id='changed-types', name='changed types', command='node tsc-changed.js',
                     required=True, status='passed')
        evidence = dict(status='complete', testsApplicable=True, visualApplicable=False, limitations=[])
        self.assertEqual(runtime.approval_block(dict(evidence, tests=[dict(broad), scope])), '')
        invalid = [
            (dict(broad, scopeChecks=[]), scope),
            (dict(broad), dict(scope, required=False)),
            (dict(broad), dict(scope, source='ci')),
            (dict(broad), dict(scope, status='failed')),
            (dict(broad, failureKind='test', exitCode=1, output='error TS2322: incorrect type'), scope),
            (dict(broad, cases=[dict(id='real::test', status='failed', message='AssertionError: wrong result')]), scope),
        ]
        for failed, proof in invalid:
            with self.subTest(failed=failed, proof=proof):
                self.assertTrue(runtime.approval_block(dict(evidence, tests=[failed, proof])))

    def test_same_name_pass_is_not_a_blanket_exemption_for_uncompared_infrastructure(self):
        original = dict(id='original', name='migration', status='failed', required=True,
                        failureKind='infrastructure', exitCode=137, output='Killed')
        rewrite = dict(id='rewrite', name='migration', status='passed', required=True)
        evidence = dict(status='complete', testsApplicable=True, visualApplicable=False, limitations=[])
        self.assertTrue(runtime.approval_block(dict(evidence, tests=[original, rewrite])))
        legacy_baseline = dict(original, status='baseline', exitCode=1, output='')
        self.assertEqual(runtime.approval_block(dict(evidence, tests=[legacy_baseline, rewrite])), '')

    def test_unlimited_other_container_prevents_unbounded_admission(self):
        gib = runtime._GIB
        running = [{'Name': '/head', 'HostConfig': {'Memory': 6 * gib}},
                   {'Name': '/unbounded', 'HostConfig': {'Memory': 0}}]
        with mock.patch.object(runtime, '_resource_json', side_effect=[16 * gib, running]), \
                mock.patch.object(runtime.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='head unbounded\n')), \
                mock.patch.object(runtime, '_host_memory', return_value=(32 * gib, 16 * gib)):
            with self.assertRaisesRegex(runtime.ExecutionError, '무제한'):
                runtime._memory_snapshot('head')
