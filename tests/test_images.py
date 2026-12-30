"""Bot-run image builds: opt-in obligation, plain declarations, unbuilt is not failed."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lib import images, obligations, runtime, validation

DOCKERFILE = 'svc/docker/offline.Dockerfile'
FILES = [{'filename': DOCKERFILE, 'status': 'added'}, {'filename': 'svc/app/x.py', 'status': 'modified'}]
ON = {'imageBuild': {'enabled': True}}


def item(**image):
    declaration = {'dockerfile': DOCKERFILE, 'context': 'svc'}
    declaration.update(image)
    return {'id': 'img', 'name': '오프라인 이미지', 'command': 'true', 'required': True,
            'covers': ['image-build'], 'image': declaration}


def plan(*tests):
    return {'testsApplicable': True, 'visualApplicable': False, 'tests': list(tests), 'scenarios': [],
            'limitations': [], 'setup': '', 'start': '', 'browser': '', 'services': [], 'databaseSetup': ''}


class ObligationTests(unittest.TestCase):
    def test_changed_dockerfile_is_required_only_when_the_repository_opted_in(self):
        self.assertEqual(obligations.required_checks(FILES, '/nonexistent'), [])
        checks = obligations.required_checks(FILES, '/nonexistent', image_build=True)
        self.assertEqual([(c['kind'], c['paths']) for c in checks], [('image-build', [DOCKERFILE])])

    def test_removed_dockerfile_needs_no_build(self):
        files = [{'filename': 'Dockerfile', 'status': 'removed'}]
        self.assertEqual(obligations.required_checks(files, '/nonexistent', image_build=True), [])

    def test_plan_must_build_every_changed_dockerfile_as_image_or_base(self):
        checks = obligations.required_checks(FILES, '/nonexistent', image_build=True)
        other = item(dockerfile='svc/docker/other.Dockerfile')
        self.assertTrue(obligations.plan_gaps(plan(other), checks))
        self.assertEqual(obligations.plan_gaps(plan(item()), checks), [])
        as_base = item(dockerfile='svc/docker/top.Dockerfile',
                       bases=[{'arg': 'BASE', 'dockerfile': DOCKERFILE, 'context': 'svc'}])
        self.assertEqual(obligations.plan_gaps(plan(as_base), checks), [])

    def test_plan_check_rejects_image_items_when_off_and_over_the_limit(self):
        with self.assertRaisesRegex(runtime.ExecutionError, '꺼져'):
            runtime._check_plan(plan(item()), FILES, '/nonexistent', {})
        runtime._check_plan(plan(item()), FILES, '/nonexistent', ON)
        many = [dict(item(), id='i%d' % n, name='n%d' % n) for n in range(3)]
        with self.assertRaisesRegex(runtime.ExecutionError, '최대 2개'):
            runtime._check_plan(plan(*many), FILES, '/nonexistent', {'imageBuild': {'enabled': True, 'maxImages': 2}})

    def test_the_limit_never_blocks_the_images_the_checks_demand(self):
        names = ['svc/docker/%d.Dockerfile' % n for n in range(6)]
        files = [{'filename': n, 'status': 'modified'} for n in names]
        files[0]['patch'] = '+# CVE-2026-0001'      # 취약점 검사는 이미지마다 별도 항목을 요구한다
        tests = [dict(item(dockerfile=n), id=n, name=n, covers=['image-build', 'image-vulnerability']) for n in names]
        runtime._check_plan(plan(*tests), files, '/nonexistent', ON)
        with self.assertRaisesRegex(runtime.ExecutionError, '계획에 없습니다'):
            runtime._check_plan(plan(*tests[:4]), files, '/nonexistent', ON)
        with self.assertRaisesRegex(runtime.ExecutionError, '최대 6개'):
            runtime._check_plan(plan(*tests, dict(tests[0], id='extra')), files, '/nonexistent', ON)
        with mock.patch.object(runtime.reviewer, '_run', return_value=plan(*tests)) as run:
            runtime._plan({'_ci_evidence': []}, files, '/nonexistent', ON)
        self.assertIn('최대 6개', run.call_args.args[0])

    def test_an_empty_report_means_no_report(self):
        test = {'id': 'a', 'name': 'a', 'command': 'true', 'required': True, 'report': ''}
        runtime._check_plan(plan(test), [], '/nonexistent', {})
        self.assertNotIn('report', test)

    def test_image_declaration_survives_a_retry(self):
        self.assertIn('image', validation._PLAN_FIELDS)


class DeclarationTests(unittest.TestCase):
    def test_plain_declaration_passes(self):
        images.validate(item(buildArgs={'NPM_VERSION': '11.21.3'}, user='0',
                             bases=[{'arg': 'BASE_IMAGE', 'dockerfile': 'svc/docker/preview.Dockerfile', 'context': 'svc/docker'}]))
        images.validate(item(dockerfile='Dockerfile', context='.'))

    def test_anything_that_could_reach_outside_the_archive_is_rejected(self):
        bad = [item(dockerfile='../Dockerfile'), item(dockerfile='/etc/Dockerfile'), item(context='-o'),
               item(context='svc/../..'), item(context='other'), item(dockerfile='svc/a b'),
               item(buildArgs={'A B': 'x'}), item(buildArgs={'A': 'x\ny'}), item(buildArgs={'A': 1}),
               item(user='root'), item(extra=1), item(bases=[{'arg': 'B', 'dockerfile': DOCKERFILE, 'context': 'svc'}] * 3),
               item(bases=[{'arg': '--x', 'dockerfile': DOCKERFILE, 'context': 'svc'}]),
               dict(item(), requires=['postgres']), dict(item(), report='r.xml')]
        for test in bad:
            with self.subTest(test=test), self.assertRaises(images.PlanError):
                images.validate(test)

    def test_external_bases_skip_stages_scratch_and_arguments(self):
        text = ('FROM node:22@sha256:abc AS node-bin\nFROM --platform=$BUILDPLATFORM cgr.dev/x/y:1\n'
                'FROM node-bin AS again\nFROM scratch\nARG BASE\nFROM ${BASE}\nfrom node:22@sha256:abc\n# FROM ignored:1\n')
        self.assertEqual(images.external_bases(text), ['node:22@sha256:abc', 'cgr.dev/x/y:1'])

    def test_external_bases_ignore_heredoc_bodies_and_continuation_lines(self):
        # co#13942: a Python file written by a heredoc was read as `FROM fastmcp...`.
        text = ('FROM python:3.12-slim AS runtime\n'
                "RUN cat > /usr/local/sitecustomize.py <<'EOF'\n"
                'try:\n'
                '    from fastmcp.client.transports.http import StreamableHttpTransport\n'
                'from os import path\n'
                'EOF\n'
                'RUN python - <<-PY && echo done\n'
                '\tfrom json import loads\n'
                '\tPY\n'
                'COPY <<one <<"two" /out/\n'
                'from first import x\n'
                'one\n'
                'from second import y\n'
                'two\n'
                'RUN echo start \\\n'
                '    # a comment between continued lines\n'
                '    from continued.line \\\n'
                '    && true\n'
                'RUN cat <<<"from herestring import z"\n'
                'FROM debian:13 AS last\n')
        self.assertEqual(images.external_bases(text), ['python:3.12-slim', 'debian:13'])

    def test_failure_kind_separates_unreachable_from_a_failing_step(self):
        self.assertEqual(images.failure_kind('ERROR: pull access denied for corp/base'), 'environment')
        self.assertEqual(images.failure_kind('process "/bin/sh -c test -s /x" did not complete successfully: exit code: 1'), 'test')


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name, 'repo')
        (self.repo / 'svc/docker').mkdir(parents=True)
        (self.repo / DOCKERFILE).write_text('ARG BASE\nFROM cgr.dev/x/y:1 AS a\nFROM ${BASE}\nRUN true\n')
        git = ['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid']
        subprocess.run(git + ['init', '-q'], check=True)
        subprocess.run(git + ['add', '.'], check=True)
        subprocess.run(git + ['commit', '-qm', 'x'], check=True)
        self.sha = subprocess.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout.strip()
        self.calls = []

    def docker(self, codes=None, output=b''):
        codes = dict(codes or {})
        real = subprocess.run
        def fake(args, **kwargs):
            if args[0] != 'docker':
                return real(args, **kwargs)
            self.calls.append((args, kwargs))
            kind = args[2] if args[1] == 'buildx' else args[1]
            code = codes.get(kind, 0)
            if kwargs.get('stdout') not in (None, subprocess.PIPE, subprocess.DEVNULL):
                kwargs['stdout'].write(output)
            return subprocess.CompletedProcess(args, code, stdout='linux/arm64\n', stderr='')
        return mock.patch.object(images.subprocess, 'run', side_effect=fake)

    def run_image(self, test, cfg=None):
        return images.run(test, self.sha, str(self.repo), cfg or {}, Path(self.temp.name, 'evidence'), set())

    def commands(self, kind):
        return [a for a, _ in self.calls if (a[2] if a[1] == 'buildx' else a[1]) == kind]

    def test_build_reads_the_archive_from_stdin_and_the_check_runs_without_network(self):
        with self.docker():
            result = self.run_image(item(buildArgs={'BASE': 'alpine:3'}))
        self.assertEqual((result['status'], result['built']['platform'], result['built']['network']),
                         ('passed', 'linux/arm64', 'none'))
        build = self.commands('build')[0]
        self.assertEqual(build[-1], '-')
        self.assertEqual(build[build.index('-f') + 1], 'docker/offline.Dockerfile')
        self.assertIn('BASE=alpine:3', build)
        self.assertNotIn('--build-context', build)  # No CA configured, nothing replaced.
        check = self.commands('run')[0]
        for flag in ('--network', 'none', '--cap-drop=ALL', '--security-opt=no-new-privileges'):
            self.assertIn(flag, check)
        self.assertEqual(check[check.index('--user') + 1], '1000:1000')
        self.assertEqual(check[-3:], [build[build.index('-t') + 1], '-ec', 'true'])
        self.assertTrue(self.commands('rmi'))
        # Registry logins of the host never reach the build.
        config = Path(self.calls[0][1]['env']['DOCKER_CONFIG'])
        self.assertNotEqual(config, Path.home() / '.docker')

    def test_configured_ca_replaces_only_pulled_bases(self):
        bundle = Path(self.temp.name, 'ca.pem')
        bundle.write_text('CA')
        with self.docker():
            result = self.run_image(item(buildArgs={'BASE': 'alpine:3'}), {'caBundle': str(bundle)})
        builds = self.commands('build')
        self.assertEqual(len(builds), 2)  # The CA variant of cgr.dev/x/y:1, then the image.
        context = builds[1][builds[1].index('--build-context') + 1]
        self.assertTrue(context.startswith('cgr.dev/x/y:1=docker-image://review-bot-image-'))
        self.assertEqual(result['built']['caInjectedInto'], ['cgr.dev/x/y:1'])

    def test_base_from_the_repository_is_built_first_and_passed_as_the_argument(self):
        (self.repo / 'svc/docker/base.Dockerfile').write_text('FROM scratch\n')
        git = ['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid']
        subprocess.run(git + ['add', '.'], check=True)
        subprocess.run(git + ['commit', '-qm', 'y'], check=True)
        self.sha = subprocess.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout.strip()
        with self.docker():
            self.run_image(item(bases=[{'arg': 'BASE', 'dockerfile': 'svc/docker/base.Dockerfile', 'context': 'svc/docker'}]))
        first, second = self.commands('build')
        self.assertIn('BASE=' + first[first.index('-t') + 1], second)

    def test_failing_step_is_the_prs_failure_and_unreachable_registry_is_not(self):
        with self.docker({'build': 1}, b'process "/bin/sh -c false" did not complete successfully: exit code: 1'):
            failed = self.run_image(item(buildArgs={'BASE': 'alpine:3'}))
        with self.docker({'build': 1}, b'ERROR: pull access denied for corp/base, repository does not exist'):
            unbuilt = self.run_image(item(buildArgs={'BASE': 'corp/base:1'}))
        self.assertEqual((failed['status'], failed['failureKind']), ('failed', 'test'))
        self.assertEqual((unbuilt['status'], unbuilt['failureKind']), ('failed', 'environment'))
        self.assertFalse(self.commands('run'))

    def test_failing_check_fails_and_missing_dockerfile_is_a_plan_error(self):
        with self.docker({'run': 3}):
            failed = self.run_image(item(buildArgs={'BASE': 'alpine:3'}))
        self.assertEqual((failed['status'], failed['exitCode'], failed['failureKind']), ('failed', 3, 'test'))
        with self.docker():
            missing = self.run_image(item(dockerfile='svc/docker/none.Dockerfile'))
        self.assertEqual(missing['failureKind'], 'plan')


class ApprovalTests(unittest.TestCase):
    def evidence(self, image_test, extra=True):
        tests = [image_test]
        if extra:
            tests.append({'id': 'unit', 'name': 'unit', 'command': 'pytest', 'status': 'passed', 'required': True})
        return {'status': 'complete', 'limitations': [], 'tests': tests, 'testsApplicable': True,
                'visualApplicable': False,
                'requiredChecks': obligations.required_checks(FILES, '/nonexistent', image_build=True)}

    def test_passed_build_satisfies_the_obligation(self):
        self.assertEqual(runtime.approval_block(self.evidence(dict(item(), status='passed'))), '')

    def test_failed_build_blocks_approval(self):
        self.assertIn('오프라인 이미지', runtime.approval_block(self.evidence(dict(item(), status='failed', failureKind='test'))))

    def test_image_the_host_could_not_build_is_reported_without_blocking(self):
        unbuilt = dict(item(), status='failed', failureKind='environment')
        self.assertEqual(runtime.approval_block(self.evidence(unbuilt)), '')

    def test_missing_image_item_still_blocks(self):
        evidence = self.evidence(dict(item(), status='passed'))
        evidence['tests'] = evidence['tests'][1:]
        self.assertIn('image-build', runtime.approval_block(evidence))


if __name__ == '__main__':
    unittest.main()
