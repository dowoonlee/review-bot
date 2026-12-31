import unittest
import tempfile
from pathlib import Path

from lib import validation


class ValidationContractTests(unittest.TestCase):
    def previous(self, status='failed', kind='test'):
        test = {'id': 'contract', 'name': 'contract', 'command': 'pytest contract', 'required': True}
        return {'plan': {'tests': [test], 'scenarios': ['keep modal']},
                'tests': [dict(test, status=status, failureKind=kind)]}

    def test_dropped_or_optional_required_check_is_restored(self):
        for tests in ([], [{'id': 'contract', 'name': 'renamed', 'command': 'pytest contract', 'required': False,
                            'requiredCases': ['only-the-passing-case']}]):
            with self.subTest(tests=tests):
                plan, required = validation.preserve({'tests': tests, 'testsApplicable': False, 'scenarios': []}, self.previous())
                self.assertTrue(plan['testsApplicable'])
                self.assertTrue(plan['tests'][0]['required'])
                self.assertNotIn('requiredCases', plan['tests'][0])
                self.assertEqual(plan['scenarios'], ['keep modal'])
                self.assertEqual(required[0]['id'], 'contract')

    def test_product_failure_cannot_be_replaced_with_a_passing_command(self):
        plan, _ = validation.preserve({'tests': [{'id': 'contract', 'name': 'contract', 'command': 'true',
                                                'repairReason': 'skip failed test'}], 'scenarios': []}, self.previous())
        self.assertEqual(plan['tests'][0]['command'], 'pytest contract')

    def test_planner_failure_can_be_repaired_explicitly(self):
        repaired = {'id': 'contract', 'name': 'contract', 'command': 'pytest real_contract',
                    'repairReason': 'correct the nonexistent filename'}
        plan, _ = validation.preserve({'tests': [repaired], 'scenarios': []}, self.previous(kind='plan'))
        self.assertEqual(plan['tests'][0]['command'], 'pytest real_contract')
        repaired.pop('repairReason')
        # Unexplained: the obligation keeps its command and the rewrite runs beside it.
        plan, required = validation.preserve({'tests': [repaired], 'scenarios': []}, self.previous(kind='plan'))
        commands = {t['id']: t['command'] for t in plan['tests']}
        self.assertEqual(commands['contract'], 'pytest contract')
        self.assertIn('pytest real_contract', [c for i, c in commands.items() if i != 'contract'])
        self.assertEqual(len(commands), 2)
        self.assertIn('contract', [t['id'] for t in required])

    def test_rewrite_that_only_adds_environment_variables_is_not_run_twice(self):
        self.assertEqual(validation.command_core('export DB_SCHEMA_NAME=c2 && cd x && PYTHONPATH=.:app uv run pytest a.py'),
                         'cd x && uv run pytest a.py')
        rewritten = {'id': 'contract', 'name': 'contract', 'command': 'export DB_SCHEMA_NAME=c2 && pytest contract'}
        plan, _ = validation.preserve({'tests': [rewritten], 'scenarios': []}, self.previous(kind='plan'))
        self.assertEqual([t['command'] for t in plan['tests']], ['pytest contract'])
        different = dict(rewritten, command='export DB_SCHEMA_NAME=c2 && pytest other')
        plan, _ = validation.preserve({'tests': [different], 'scenarios': []}, self.previous(kind='plan'))
        self.assertEqual(len(plan['tests']), 2)

    def test_a_selector_that_matches_no_tests_is_a_plan_error(self):
        # Playwright's wording for a --grep that selects nothing.
        self.assertEqual(validation.failure_kind({'status': 'failed', 'output': 'Error: No tests found.\nMake sure'}), 'plan')

    def test_a_runner_that_cannot_be_spawned_is_a_plan_error(self):
        self.assertEqual(validation.failure_kind({'status': 'failed', 'output': 'error: Failed to spawn: `pytest`'}), 'plan')

    def test_missing_probe_configuration_is_not_a_product_failure(self):
        probe = dict(id='tests.test_zz_review_forward::test_transfer', status='failed',
                     message='ValueError: INTERNAL_API_TOKEN must be set to call internal APIs')
        real = dict(probe, id='tests.test_forward::test_transfer')
        self.assertEqual(validation.failure_kind({'cases': [probe]}), 'plan')
        self.assertEqual(validation.failure_kind({'cases': [real]}), 'test')
        self.assertEqual(validation.failure_kind({'cases': [probe, real]}), 'test')
        self.assertEqual(validation.failure_kind({'cases': [dict(probe, message='AssertionError: missing')]}), 'test')

    def test_duplicate_argument_is_repairable_only_in_the_generated_helper(self):
        setup = ("cat > services/c2-hub/review_pg/test_review_user_deletion_pg.py <<'PYEOF'\n"
                 "async def insert(engine, name, **values):\n    pass\nPYEOF\n")
        probe = dict(id='review_pg.test_review_user_deletion_pg::test_real_schema_check_and_handover',
                     status='failed', message="TypeError: insert() got multiple values for argument 'name'")
        result = dict(status='failed', command='pytest review_pg/test_review_user_deletion_pg.py', cases=[probe])
        self.assertEqual(validation.failure_kind(result, setup=setup), 'plan')
        self.assertEqual(validation.failure_kind(result), 'test')
        self.assertEqual(validation.failure_kind(result, setup=setup.replace('def insert', 'def seed')), 'test')
        real = dict(probe, id='tests.test_review_user_deletion_pg::test_insert')
        for cases in ([real], [probe, real], [probe, dict(probe, message='AssertionError: row missing')]):
            self.assertEqual(validation.failure_kind(dict(result, cases=cases), setup=setup), 'test')

    def test_node_probe_collection_is_repaired_without_losing_the_assertion(self):
        path = 'src/__tests__/zz_review_eslint_suppressions.test.ts'
        command = (f'cd services/frontend\nprobe={path}\ncat > "$probe" <<\'EOF\'\n'
                   '// @vitest-environment node\nEOF\npnpm exec vitest run "$probe" existing.test.ts')
        probe = dict(id=f'{path}::{path}', status='failed', message='window is not defined')
        real = dict(probe, id='existing.test.ts::existing.test.ts')
        target = path + '::lint'
        spec = dict(id='lint', name='lint', command=command, report='lint.xml', covers=['reg-lint'],
                    scopeReason='check lint', impactCases={'reg-lint': target})
        result = dict(spec, status='failed', cases=[probe, dict(real, id='existing::lint', status='passed')])
        self.assertEqual(validation.failure_kind(result), 'plan')
        self.assertFalse(validation.satisfied(result))
        for cases in ([real], [probe, real], [dict(probe, id=target)], [dict(probe, message='AssertionError')]):
            self.assertEqual(validation.failure_kind(dict(result, cases=cases)), 'test')
        self.assertEqual(validation.failure_kind(dict(result, command='vitest run ' + path)), 'test')
        previous = dict(plan={'tests': [spec]}, tests=[result])
        repair = dict(spec, command=command.replace('environment node', 'environment jsdom'),
                      repairReason='install DOM globals')
        plan, _ = validation.preserve({'tests': [repair]}, previous)
        self.assertEqual(plan['tests'][0]['command'], repair['command'])
        self.assertEqual(set(plan['tests'][0]['requiredCases']), {'existing::lint', target})

    def generated_failure(self, message, source=None, *, product_frame=False):
        source = source or ('async def seed(connection):\n'
                            '    await connection.execute(text("INSERT INTO members VALUES (:id, true)"))\n')
        command = "cat > tests/test_zz_review_active_count_pg.py <<'PY'\n" + source + 'PY\npytest tests'
        trace = 'tests/test_zz_review_active_count_pg.py:2: in seed\n'
        if product_frame:
            trace += 'app/users.py:41: in create_user\n'
        trace += '/opt/review-python/lib/site-packages/sqlalchemy/engine.py:90: in execute\n'
        case = dict(id='tests.test_zz_review_active_count_pg::test_count', status='failed',
                    message=message, traceback=trace, failurePhase='setup')
        return dict(id='probe', name='probe', status='failed', command=command, cases=[case])

    def test_generated_check_violation_requires_actual_source_and_innermost_frame(self):
        result = self.generated_failure('IntegrityError: row 123 violates check constraint "enabled_cancelled"')
        self.assertEqual(validation.failure_kind(result), 'plan')
        for changed in (
                self.generated_failure(result['cases'][0]['message'], product_frame=True),
                self.generated_failure(result['cases'][0]['message'],
                                       source='async def seed(connection):\n    await create_product_user()\n'),
                dict(result, command='pytest tests/test_zz_review_active_count_pg.py'),
                dict(result, cases=[dict(result['cases'][0], traceback='')])):
            self.assertEqual(validation.failure_kind(changed), 'test')
        mixed = dict(result, cases=result['cases'] + [dict(id='real::test', status='failed',
                                                          message='AssertionError: expected 2 users')])
        self.assertEqual(validation.failure_kind(mixed), 'test')

    def orm_failure(self, middle='', *, expected=False, product_frame=False):
        flush = ('    with pytest.raises(IntegrityError):\n        await session.flush()\n'
                 if expected else '    await session.flush()\n')
        source = ('async def test_active_counts_on_migrated_schema(session):\n'
                  '    session.add_all([recurring(a), recurring(a, cancelled_at=now)])\n'
                  + middle + flush +
                  '    assert await repository.count_active_by_kind(session) == expected_count\n')
        result = self.generated_failure('IntegrityError: row violates check constraint "enabled_cancelled"', source)
        line = next(i for i, text in enumerate(source.splitlines(), 1) if 'await session.flush()' in text)
        result['cases'][0].update(failurePhase='call', traceback=(
            f'tests/test_zz_review_active_count_pg.py:{line}: in test_active_counts_on_migrated_schema\n'
            + ('app/repository.py:41: in update\n' if product_frame else '')
            + '/opt/review-python/lib/site-packages/sqlalchemy/orm/session.py:90: in flush\n'))
        return result

    def test_generated_orm_fixture_flush_before_first_product_assertion_is_plan_error(self):
        result = self.orm_failure()
        self.assertEqual(validation.failure_kind(result), 'plan')
        validation.reclassify({'tests': [result]})
        proof = result['cases'][0]['probeFailure']
        self.assertIn('session.add_all', proof['source'])
        self.assertIn('cancelled_at=now', proof['source'])
        self.assertIn('session.flush()', proof['source'])
        self.assertEqual(proof['failureKind'], 'plan')

    def test_expected_constraint_assertions_and_product_mutations_are_not_orm_fixture_errors(self):
        for result in (self.orm_failure(expected=True),
                       self.orm_failure(middle='    assert await repository.count_active_by_kind(session) == 0\n'),
                       self.orm_failure(middle='    await repository.change_schedule(session)\n'),
                       self.orm_failure(product_frame=True)):
            with self.subTest(command=result['command']):
                self.assertEqual(validation.failure_kind(result), 'test')
        result = self.orm_failure()
        result['cases'][0]['message'] = 'AssertionError: cancelled schedule counted as active'
        self.assertEqual(validation.failure_kind(result), 'test')

    def test_orm_cleanup_finally_and_middle_junit_frame_preserve_fixture_provenance(self):
        from lib import runtime
        source = (
            'async def test_active_counts_on_migrated_schema(dsn):\n'
            '    async with engine.connect() as conn:\n'
            '        outer = await conn.begin()\n'
            '        try:\n'
            '            session = AsyncSession(bind=conn)\n'
            '            session.add_all([recurring(a), recurring(a, cancelled_at=now)])\n'
            '            await session.flush()\n'
            '            assert await repository.count_active_by_kind(session) == expected_count\n'
            '        finally:\n'
            '            await outer.rollback()\n')
        command = "cd service && cat > tests/test_zz_review_active_count_pg.py <<'EOF'\n" + source + 'EOF\npytest tests'
        message = 'IntegrityError: row violates check constraint enabled_cancelled'
        library = '.venv/lib/python3.12/site-packages/sqlalchemy/orm/session.py:100: in flush\n'
        trace = library * 180 + 'tests/test_zz_review_active_count_pg.py:7: in test_active_counts_on_migrated_schema\n' + library * 180
        xml = ('<testsuite tests="1" failures="1"><testcase classname="tests.test_zz_review_active_count_pg" '
               'name="test_active_counts_on_migrated_schema"><failure message="' + message + '">' +
               trace + '</failure></testcase></testsuite>').encode()
        parsed = runtime.parse_junit(xml)
        self.assertIn('test_zz_review_active_count_pg.py:7:', parsed[0]['traceback'])
        result = dict(id='probe', command=command, status='baseline', failureKind='test',
                      cases=[dict(parsed[0], status='baseline', traceback=trace[-12000:])])
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory, 'report.xml')
            artifact.write_bytes(xml)
            result['reportArtifact'] = str(artifact)
            validation.reclassify({'tests': [result]})
        self.assertEqual((result['status'], result['failureKind']), ('failed', 'plan'))
        self.assertEqual(result['cases'][0]['probeFailure']['line'], 7)
        self.assertLess(len(parsed[0]['traceback']), 12500)

    def test_imported_postgres_fixture_missing_database_is_environment_not_product_failure(self):
        message = 'asyncpg.exceptions.InvalidCatalogNameError: database "c2_review_tests" does not exist'
        command = ("cat > tests/test_zz_review_archived_orgs_pg.py <<'EOF'\n"
                   'from test_org_transfer_archive_pg import factory\n'
                   'async def test_archived_list(factory):\n'
                   '    assert await list_archived(factory) == []\nEOF\n'
                   'AUTH_PG_TEST_URL=postgresql+asyncpg://reviewer:local@127.0.0.1/c2_review_tests '
                   'pytest tests/test_zz_review_archived_orgs_pg.py --auth-pg-url-env=AUTH_PG_TEST_URL')
        case = dict(id='tests.test_zz_review_archived_orgs_pg::test_archived_list', status='failed',
                    failurePhase='setup', message='failed on setup with "' + message + '"',
                    traceback='tests/test_org_transfer_archive_pg.py:49: in factory\n'
                              '    async with engine.begin() as connection:\n'
                              '/usr/lib/python3.12/contextlib.py:210: in __aenter__\n')
        result = dict(status='failed', failureKind='test', command=command, cases=[case])
        validation.reclassify({'tests': [result]})
        self.assertEqual(result['failureKind'], 'infrastructure')
        self.assertNotIn('probeFailure', case)
        for changed in (dict(case, failurePhase='call', message=message),
                        dict(case, message='AssertionError: ' + message)):
            self.assertEqual(validation.failure_kind(dict(result, failureKind='test', cases=[changed])), 'test')

    def test_generated_missing_database_is_infrastructure_only_for_direct_setup(self):
        result = self.generated_failure('asyncpg.InvalidCatalogNameError: database "c2_review_tests" does not exist',
                                        source='async def seed(engine):\n    await engine.connect()\n')
        self.assertEqual(validation.failure_kind(result), 'infrastructure')
        self.assertEqual(validation.failure_kind(self.generated_failure(
            result['cases'][0]['message'], source='async def seed(engine):\n    await login_product()\n')), 'test')
        self.assertEqual(validation.failure_kind(self.generated_failure(
            result['cases'][0]['message'], source='async def seed(engine):\n    await engine.connect()\n',
            product_frame=True)), 'test')

    def test_saved_generated_constraint_baseline_is_restored_even_when_only_uuid_differs(self):
        result = self.generated_failure('IntegrityError: 893dbfe8-124b-466a-bbe4-888222999111 violates check constraint "ck"')
        result.update(status='baseline', failureKind='test')
        result['cases'][0].update(status='baseline', baselineDiffers=True,
                                 baselineMessage='IntegrityError: b8d7206b-b794-48bc-ace8-111222333444 violates check constraint "ck"')
        evidence = {'tests': [result]}
        validation.reclassify(evidence)
        self.assertEqual((result['status'], result['failureKind']), ('failed', 'plan'))
        self.assertEqual(result['cases'][0]['status'], 'failed')
        self.assertNotIn('baselineDiffers', result['cases'][0])
        self.assertEqual(result['cases'][0]['probeFailure']['line'], 2)
        self.assertEqual(result['generatedProbes'][0]['path'], 'tests/test_zz_review_active_count_pg.py')

    def test_saved_probe_can_use_its_own_stdout_but_not_another_case_traceback(self):
        result = self.generated_failure('IntegrityError: row violates check constraint "ck"')
        result['output'] = result['cases'][0].pop('traceback')
        self.assertEqual(validation.failure_kind(result), 'plan')
        validation.reclassify({'tests': [result]})
        self.assertEqual(result['cases'][0]['probeFailure']['failureKind'], 'plan')
        other = self.generated_failure('IntegrityError: row violates check constraint "ck"')
        other['cases'][0].pop('traceback')
        other['cases'].append(dict(id='real::test_other', status='failed', message='IntegrityError: bad row'))
        other['output'] = result['output']
        self.assertEqual(validation.failure_kind(other), 'test')

    def test_saved_probe_recovers_frames_from_the_retained_junit_artifact(self):
        result = self.generated_failure('IntegrityError: row violates check constraint "ck"')
        result['cases'][0].pop('traceback')
        result.update(status='baseline', failureKind='test')
        result['cases'][0]['status'] = 'baseline'
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory, 'report.xml')
            artifact.write_text('''<testsuite tests="1" errors="1"><testcase
                classname="tests.test_zz_review_active_count_pg" name="test_count"><error
                message='IntegrityError: row violates check constraint "ck"'>tests/test_zz_review_active_count_pg.py:2: in seed
/opt/review-python/lib/site-packages/sqlalchemy/engine.py:90: in execute</error></testcase></testsuite>''')
            result['reportArtifact'] = str(artifact)
            validation.reclassify({'tests': [result]})
        self.assertEqual((result['status'], result['failureKind']), ('failed', 'plan'))

    def test_product_head_cannot_keep_a_baseline_from_failed_environment_on_base(self):
        head = dict(id='probe', name='probe', command='pytest test_a.py', status='baseline', failureKind='test',
                    cases=[dict(id='real::test', status='baseline', message='AssertionError: wrong result')])
        base = dict(id='probe', command=head['command'], status='failed', failureKind='test', exitCode=137,
                    output='Killed')
        validation.reclassify({'tests': [head], 'baseline': {'tests': [base]}})
        self.assertEqual(base['failureKind'], 'infrastructure')
        self.assertEqual(head['status'], 'failed')
        self.assertEqual(head['cases'][0]['status'], 'failed')

    def test_signal_exit_codes_override_saved_test_kind_without_hiding_case_failures(self):
        for code in (137, 134, -9, -6):
            with self.subTest(code=code):
                result = dict(status='failed', exitCode=code, output='Killed\n', failureKind='test',
                              reportError='JUnit was not written')
                self.assertEqual(validation.failure_kind(result), 'infrastructure')
                self.assertEqual(validation.failure_kind(dict(result, reportError=None,
                    cases=[dict(id='real::test', status='failed', message='AssertionError: wrong result')])), 'test')

    def test_timeout_words_in_an_assertion_are_not_infrastructure_failure(self):
        self.assertEqual(validation.failure_kind({'status': 'failed', 'output': 'ConnectionError / TimeoutError',
                                                  'cases': [{'status': 'failed'}]}), 'test')

    def test_a_command_killed_by_a_signal_is_an_infrastructure_failure(self):
        # co#13756: tsc 출력을 파일로 돌린 명령이 OOM 으로 죽어 셸의 이 한 줄만 남겼다.
        aborted = ('bash: line 1:  1054 Aborted                 node --max-old-space-size=4096 '
                   'node_modules/typescript/bin/tsc --noEmit > /tmp/tsc-scope.log 2>&1\n')
        self.assertEqual(validation.failure_kind({'status': 'failed', 'output': aborted}), 'infrastructure')
        self.assertEqual(validation.failure_kind(
            {'status': 'failed', 'output': 'sh: line 3:   77 Killed  pnpm exec vitest run'}), 'infrastructure')
        self.assertEqual(validation.failure_kind(
            {'status': 'failed', 'output': aborted, 'cases': [{'status': 'failed'}]}), 'test')
        self.assertEqual(validation.failure_kind(
            {'status': 'failed', 'output': 'AssertionError: request was Aborted by the client'}), 'test')

    def test_successful_command_survives_a_rewritten_plan(self):
        plan, _ = validation.preserve({'tests': [{'id': 'contract', 'name': 'contract', 'command': 'new command'}],
                                      'scenarios': []}, self.previous(status='passed'))
        self.assertEqual(plan['tests'][0]['command'], 'pytest contract')

    def test_observed_cases_cannot_disappear_from_an_environment_repair(self):
        previous = self.previous(kind='infrastructure')
        previous['tests'][0]['cases'] = [{'id': 'a', 'status': 'passed'}, {'id': 'b', 'status': 'failed'}]
        plan, _ = validation.preserve({'tests': [{'id': 'contract', 'name': 'contract', 'command': 'pytest only_a',
                                                'requiredCases': ['a'], 'repairReason': 'fix environment'}],
                                      'scenarios': []}, previous)
        self.assertEqual(set(plan['tests'][0]['requiredCases']), {'a', 'b'})
        self.assertFalse(validation.satisfied(dict(plan['tests'][0], status='passed', cases=[{'id': 'a', 'status': 'passed'}])))

    def test_skipped_required_case_is_not_a_completed_cache_entry(self):
        self.assertFalse(validation.satisfied({'status': 'passed', 'cases': [{'id': 'a', 'status': 'skipped'}]}))

    def test_a_saved_whole_run_scope_is_re_derived_from_executed_cases(self):
        # #8535: an older rule recorded every observed case as required, skips included.
        cases = [{'id': 'a', 'status': 'passed'}, {'id': 'b', 'status': 'skipped', 'skipReason': 'no Azure login'},
                 {'id': 'c', 'status': 'baseline'}]
        test = {'id': 'contract', 'name': 'contract', 'command': 'pytest contract', 'required': True}
        previous = {'requirements': [dict(test, requiredCases=['a', 'b', 'c'])],
                    'tests': [dict(test, status='baseline', cases=cases)]}
        self.assertEqual(validation.obligations(previous)[0]['requiredCases'], ['a'])
        # A planner's subset is its own decision and keeps its skipped member.
        previous['requirements'] = [dict(test, requiredCases=['a', 'b'], scopeReason='only a and b')]
        self.assertEqual(validation.obligations(previous)[0]['requiredCases'], ['a', 'b'])

    def test_partial_report_cannot_erase_prior_required_cases_or_followup(self):
        from lib import runtime
        original = self.previous(status='passed')
        spec = dict(original['plan']['tests'][0], requiredCases=['a', 'b'], report='cases.xml')
        original['requirements'] = [spec]
        original['plan']['tests'].append(dict(id='extra', name='regression', command='pytest extra'))
        original['tests'][0]['cases'] = [{'id': 'a', 'status': 'passed'}]
        saved = validation.carry(original)
        self.assertNotIn('tests', saved)
        self.assertEqual([item['id'] for item in saved['requirements']], ['contract', 'extra'])
        self.assertEqual(saved['requirements'][0]['requiredCases'], ['a', 'b'])
        result = dict(spec, status='passed', cases=[{'id': 'a', 'status': 'passed'}])
        evidence = dict(status='complete', tests=[result], visualApplicable=False, requirements=saved['requirements'])
        self.assertIn('b', runtime.approval_block(evidence))
        result['cases'].append({'id': 'b', 'status': 'passed'})
        self.assertIn('regression', runtime.approval_block(evidence))
        evidence['tests'].append(dict(original['plan']['tests'][1], status='passed'))
        self.assertFalse(runtime.approval_block(evidence))
        result['cases'] = []
        self.assertFalse(validation.satisfied(result))
        self.assertTrue(runtime.approval_block(evidence))

    def test_missing_then_skipped_cases_remain_required_across_repeated_repairs(self):
        previous = self.previous(status='passed')
        previous['tests'][0]['cases'] = [dict(id=k, status='passed') for k in ('a', 'b')]
        for retry in ([], [dict(id='b', status='skipped')], [dict(id='b', status='baseline')]):
            plan, required = validation.preserve({'tests': []}, validation.carry(previous))
            outcome = dict(plan['tests'][0], status='passed', cases=[dict(id='a', status='passed'), *retry])
            self.assertFalse(validation.satisfied(outcome))
            previous = dict(plan=plan, requirements=required, tests=[outcome])
        self.assertEqual(validation.obligations(previous)[0]['requiredCases'], ['a', 'b'])

    def test_replay_survives_checkpoint_roundtrip_without_results_or_mutable_aliases(self):
        previous = self.previous(kind='plan')
        previous.update(status='complete', visualApplicable=True)
        previous['plan'].update(setup='seed', start='serve', browser='capture()', services=['postgres'],
                                testsApplicable=True, visualApplicable=True, _meta={'cost_usd': 5})
        previous['plan']['tests'][0].update(requires=['postgres'], report='contract.xml')
        frozen = validation.carry(previous)
        again = validation.carry(frozen)
        self.assertEqual(again, frozen)
        self.assertNotIn('tests', again)
        self.assertEqual(again['replayPlan'], {k: v for k, v in previous['plan'].items() if k != '_meta'})
        again['replayPlan']['tests'][0]['requires'].clear()
        self.assertEqual(frozen['replayPlan']['tests'][0]['requires'], ['postgres'])
        self.assertEqual(previous['plan']['tests'][0]['requires'], ['postgres'])
        self.assertEqual(again['requirements'][0]['requires'], ['postgres'])
        self.assertNotIn('replayPlan', validation.carry(dict(previous, status='failed')))
        for key in ('setup', 'start', 'browser', 'tests', 'testsApplicable', 'visualApplicable'):
            broken = dict(previous, plan=dict(previous['plan'], **{key: None}))
            self.assertNotIn('replayPlan', validation.carry(broken))

    def test_rejected_binding_does_not_return_on_replay_or_become_optional(self):
        previous = self.previous(status='passed')
        key = 'reg-affected'
        previous.update(status='complete', impactRequirements=[dict(id=key, candidate=True, browser=False)],
                        impactProofs={key: {'verified': False}})
        previous['plan'].update(setup='', start='', browser='', testsApplicable=True, visualApplicable=False)
        previous['plan']['tests'][0].update(covers=[key], impactCases={key: 'old::unrelated'})
        previous['tests'][0]['cases'] = [{'id': 'old::unrelated', 'status': 'passed'}]
        frozen = validation.carry(validation.carry(previous))
        self.assertFalse(frozen['impactRequirements'][0]['candidate'])
        plan, _ = validation.preserve(frozen['replayPlan'], frozen)
        self.assertEqual(plan['tests'][0]['requiredCases'], ['old::unrelated'])
        self.assertNotIn(key, plan['tests'][0]['covers'])
        self.assertNotIn(key, plan['tests'][0]['impactCases'])
        self.assertEqual(previous['plan']['tests'][0]['impactCases'][key], 'old::unrelated')

    def test_visual_obligation_does_not_depend_on_scenario_list(self):
        for previous in ({'visualApplicable': True}, {'plan': {'visualApplicable': True}}):
            frozen = validation.carry(validation.carry(previous))
            self.assertTrue(frozen['plan']['visualApplicable'])
            with self.assertRaises(validation.ContractError):
                validation.preserve({'tests': [], 'visualApplicable': False}, frozen)
        plan, _ = validation.preserve({'tests': [], 'visualApplicable': True}, self.previous())
        self.assertEqual(plan['scenarios'], ['keep modal'])

    def test_scoped_obligations_survive_failure_and_retry(self):
        previous = self.previous()
        previous['plan']['tests'][0].update(requiredCases=['aws'], scopeReason='AWS changed; SKPC unrelated')
        previous['tests'][0]['cases'] = [{'id': 'aws', 'status': 'passed'}, {'id': 'skpc', 'status': 'failed'}]
        plan, requirements = validation.preserve({'tests': [], 'scenarios': []}, previous)
        self.assertEqual(requirements[0]['requiredCases'], ['aws'])
        self.assertEqual(plan['tests'][0]['scopeReason'], 'AWS changed; SKPC unrelated')
        previous['requirements'] = requirements
        plan, _ = validation.preserve({'tests': [{'id': 'contract', 'name': 'contract',
            'command': 'pytest contract', 'requiredCases': ['skpc'], 'scopeReason': 'changed rationale'}],
            'scenarios': []}, previous)
        self.assertEqual(set(plan['tests'][0]['requiredCases']), {'aws', 'skpc'})
        self.assertEqual(plan['tests'][0]['scopeReason'], 'AWS changed; SKPC unrelated')
