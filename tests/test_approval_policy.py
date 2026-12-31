"""Regression cases from the approval audit; no remote reviews or containers are run."""
import copy
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import tempfile
import time
import unittest
from unittest import mock

from lib import checkpoints, config, github, policy, preflight, reviewer, runtime, store, validation, worktree

BOT = Path(__file__).resolve().parents[1] / 'review-bot'
GOOD = {'status': 'complete', 'sha': 'head', 'testsApplicable': True,
        'visualApplicable': False, 'limitations': [], 'tests': [{'status': 'passed', 'name': 'unit', 'command': 'pytest'}]}
META = {'state': 'OPEN', 'headRefOid': 'head', 'baseRefOid': 'base', 'changedFiles': 1,
        'title': 'change', 'author': {'login': 'author'}, '_repo': 'o/r', '_number': 1}
FILE = {'filename': 'a.py', 'patch': '@@ -1 +1 @@\n-old\n+new', 'additions': 1, 'deletions': 1}


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.bot = runpy.run_path(str(BOT))
        self.cfg = {'allowedEvents': ['APPROVE', 'COMMENT', 'REQUEST_CHANGES']}

    def finding(self, action):
        return {'severity': 'suggestion', 'disposition': action,
                'dispositionReason': 'observed impact or optional improvement',
                'path': 'a.py', 'line': 1, 'title': 'finding', 'body': 'details'}

    def test_optional_p2_is_posted_as_awaiting_intent_and_requests_changes(self):
        """판정이 P2 를 optional 로 붙여도 승인·코멘트로 빠져나가지 못한다 (#10127)."""
        f = self.finding('optional')
        self.assertEqual(self.bot['_guard_event']('APPROVE', [f], {'runtime': GOOD}, self.cfg, 'none')[0], 'REQUEST_CHANGES')
        body = self.bot['_summary_body']({}, [f], [], {'event': 'REQUEST_CHANGES'})
        self.assertNotIn('선택적 개선', body)
        self.assertIn('확인 필요', self.bot['_comment_body'](f))
        # P3 는 그대로 선택적 개선으로 승인과 함께 나간다.
        nit = dict(f, severity='nit')
        self.assertEqual(self.bot['_guard_event']('APPROVE', [nit], {'runtime': GOOD}, self.cfg, 'none'), ('APPROVE', ''))
        self.assertIn('선택적 개선', self.bot['_comment_body'](nit))

    def test_10395_only_direct_scope_checks_can_cover_required_baselines(self):
        broad = [{'id': name, 'name': name, 'status': 'baseline', 'scopeChecks': [scope]}
                 for name, scope in [('alembic check', 'orm-columns'), ('FE type-check', 'changed-ts')]]
        targets = [{'id': scope, 'status': 'passed', 'required': True}
                   for scope in ('orm-columns', 'changed-ts')]
        def guard(tests):
            return self.bot['_guard_event']('APPROVE', [], {'runtime': dict(GOOD, tests=tests)}, self.cfg)
        self.assertEqual(guard(broad + targets), ('APPROVE', ''))
        self.assertIn('FE type-check', guard(broad + targets[:1] + [dict(targets[1], id='vitest')])[1])
        self.assertEqual(guard(broad + targets[:1] + [dict(targets[1], source='ci')])[0], 'COMMENT')
        self.assertEqual(guard(broad + targets[:1] + [dict(targets[1], cases=[
            {'id': 'old', 'status': 'passed'}, {'id': 'changed', 'status': 'skipped'}])])[0], 'COMMENT')
        self.assertEqual(guard([dict(broad[0], status='failed'), broad[1]] + targets)[0], 'COMMENT')

    def test_scoped_recovery_replans_once_and_preserves_original_checks(self):
        original = {'id': 'orm', 'name': 'ORM', 'command': 'alembic check', 'required': True,
                    'scopeReason': 'compare the two changed columns'}
        head = dict(GOOD, tests=[dict(original, status='baseline', failureKind='test')],
                    plan={'tests': [original], 'scenarios': []})
        columns = dict(id='columns', name='compare changed columns', command='pytest test_columns.py',
                       required=True, status='passed')
        plan = dict(head['plan'], tests=[dict(original, scopeChecks=['columns']), columns])
        runtime._check_evidence_links(plan, [])
        with self.assertRaises(runtime.ExecutionError):
            runtime._check_evidence_links(dict(plan, tests=plan['tests'][:1]), [])
        with self.assertRaises(validation.ContractError):
            validation.preserve(dict(plan, tests=[dict(plan['tests'][0], command='true',
                                                       repairReason='narrow scope'), columns]), head)
        preserved, _ = validation.preserve(plan, head)
        self.assertEqual(preserved['tests'][0]['command'], 'alembic check')
        passed = dict(head, tests=[dict(preserved['tests'][0], status='baseline'), columns])
        with mock.patch.object(runtime, '_collect_once', side_effect=[head, passed]) as collect:
            result = runtime.collect(META, [], '.', {}, env={})
        self.assertIn('scopeChecks', collect.call_args.args[0]['_runtime_retry']['failures'])
        self.assertFalse(runtime.approval_block(result))

    def test_12095_zip_content_proof_does_not_cover_windows_installation(self):
        path = 'downloads/browser.zip'
        exe = 'windows/x64/host.exe'
        tests = [dict(GOOD['tests'][0], id='zip-content', artifactPaths=[path])]
        missing = 'Windows x64 배포 EXE의 설치 후 자동 업데이트를 실행하지 못했습니다.'
        evidence = dict(GOOD, tests=tests, limitations=[missing])
        payload = {'runtime': evidence, 'ci_evidence': {'sha': 'head'},
                   'artifactEvidence': {path: 'zip-content', exe: 'zip-content'},
                   'coverage': {'complete': False, 'planned': 3, 'completed': 3,
                                'unavailable': [{'path': p, 'reason': '바이너리 diff'} for p in (path, exe)]}}
        for event in ('APPROVE', 'COMMENT'):
            verdict, reason = self.bot['_guard_event'](event, [], payload, self.cfg)
            self.assertEqual(verdict, 'COMMENT')
            self.assertIn(missing, reason)
        self.assertIn(exe, policy.coverage_block(payload))
        self.assertNotIn(path, policy.coverage_block(payload))
        # Rebuilding an identical EXE only closes the native gap with the corresponding OS run.
        rebuilt = dict(tests[0], id='rebuilt-exe', artifactPaths=[exe])
        os_run = dict(id='target-os', nativeArtifact=exe, required=True, source='ci', status='passed',
                      ciChecks=['install on Windows'], ciReason='installed and updated the packaged EXE')
        native = dict(payload, artifactEvidence={exe: 'rebuilt-exe'}, runtime=dict(evidence, tests=[rebuilt, os_run]))
        self.assertNotIn(exe, policy.artifact_checks(native))
        native['ci_evidence'] = dict(sha='head', state='success',
                                     checks=[dict(name='install on Windows', conclusion='SUCCESS')])
        self.assertIn(exe, policy.artifact_checks(native))
        payload['coverage']['unavailable'].pop()
        self.assertFalse(policy.coverage_block(payload))
        for change in ({'status': 'failed'}, {'source': 'ci'}, {'artifactPaths': []}):
            altered = dict(payload, runtime=dict(evidence, tests=[dict(tests[0], **change)]))
            self.assertIn(path, policy.coverage_block(altered))
        self.assertIn(path, policy.coverage_block(dict(payload, ci_evidence={'sha': 'old'})))

    def test_guarded_summary_leads_with_final_decision(self):
        body = self.bot['_summary_body']({}, [], [], {
            'event': 'COMMENT', 'reason': '승인을 막을 공백이 없습니다.',
            'guard': 'aws::render (skipped) — AWS 계약 검증 필요'})
        self.assertIn('최종 판정 — 💬 Comment', body)
        self.assertNotIn('자동 판정의 참고 의견', body)
        self.assertNotIn('승인을 막을 공백이 없습니다.', body)
        self.assertNotIn('> **판정** — 승인을', body)

    def test_an_unresolved_p2_requests_changes_whether_confirmed_or_awaiting_intent(self):
        # "optional" on a P2 is not a way out either (#10127).
        for event in ('APPROVE', 'COMMENT', 'REQUEST_CHANGES'):
            for action in ('required', 'optional', 'uncertain'):
                self.assertEqual(self.bot['_guard_event'](event, [self.finding(action)], {}, self.cfg)[0], 'REQUEST_CHANGES')
        p3 = dict(self.finding('uncertain'), severity='nit')
        self.assertEqual(self.bot['_guard_event']('COMMENT', [p3], {}, self.cfg)[0], 'COMMENT')
        self.assertEqual(self.bot['_guard_event']('APPROVE', [p3], {}, self.cfg)[0], 'COMMENT')
        # Without permission to request changes, an open P2 still cannot be approved.
        only_comment = {'allowedEvents': ['APPROVE', 'COMMENT']}
        self.assertEqual(self.bot['_guard_event']('APPROVE', [self.finding('uncertain')], {}, only_comment)[0], 'COMMENT')

    def test_failed_role_requires_specific_successful_coverage(self):
        payload = {'errors': ['security: timeout'], 'coverage': {'complete': False},
                   '_meta': {'agents': {'code': {}, 'security': {'error': 'timeout'}}}}
        self.assertTrue(policy.coverage_block(payload))
        payload['coverageExceptions'] = {'security': {'coveredBy': ['code'], 'reason': 'code traced the changed authorization boundary'}}
        self.assertFalse(policy.coverage_block(payload))
        payload['coverageExceptions']['security']['coveredBy'] = ['security']
        self.assertTrue(policy.coverage_block(payload))
        payload['coverage']['unavailable'] = ['missing.diff']
        self.assertTrue(policy.coverage_block(payload))

    def test_judge_preserves_actions_and_coverage_explanation(self):
        out = {'event': 'APPROVE', 'findings': [{'id': 0, 'placement': 'inline', 'disposition': 'optional', 'why': 'no current failure'}]}
        with mock.patch.object(reviewer, '_run', return_value=out):
            result = reviewer.judge(META, {}, [self.finding('optional')], ['APPROVE'])
        self.assertEqual(result['dispositions'][0]['disposition'], 'optional')

    def test_judge_keeps_the_event_a_person_chose_and_tells_the_model(self):
        out = {'event': 'COMMENT', 'reason': 'r', 'findings': []}
        with mock.patch.object(reviewer, '_run', return_value=out) as run:
            result = reviewer.judge(META, {}, [self.finding('optional')], ['APPROVE', 'COMMENT', 'REQUEST_CHANGES'],
                                    intent='REQUEST_CHANGES')
        self.assertEqual(result['event'], 'REQUEST_CHANGES')
        self.assertIn('변경 요청(REQUEST_CHANGES)', run.call_args[0][0])
        with mock.patch.object(reviewer, '_run', return_value=out) as run:
            self.assertEqual(reviewer.judge(META, {}, [], ['COMMENT'])['event'], 'COMMENT')
        self.assertNotIn('사람이 정한 게시 방식', run.call_args[0][0])

    def test_draft_report_uses_observed_timings_and_ignores_unverified_points(self):
        report = {
            'whyNotApprove': '이미지 빌드 결과가 없습니다.',
            'timingChecks': ['one', 'two', 'unrun', 'missing'],
            'timingContext': '검증 명령별 단일 실행 시간',
        }
        tests = [
            {'id': 'one', 'name': 'first', 'status': 'passed', 'durationSec': 1.5},
            {'id': 'two', 'name': 'second', 'status': 'passed', 'durationSec': 2},
            {'id': 'unrun', 'name': 'unrun', 'status': 'not_run'},
        ]
        saved = reviewer._review_report(report, tests)
        self.assertEqual(saved['whyNotApprove'], report['whyNotApprove'])
        self.assertEqual(saved['timing']['points'], [
            {'name': 'first', 'seconds': 1.5}, {'name': 'second', 'seconds': 2},
        ])
        self.assertNotIn('timing', reviewer._review_report(report, tests[1:]))

    def test_report_only_links_retained_material_findings_and_recorded_checks(self):
        finding = dict(self.finding("required"), title="결과 조회 실패", path="script.sh", line=12)
        dropped = dict(finding, title="게시에서 제외")
        optional = dict(finding, title="선택 사항", severity="nit", disposition="optional")
        details = {"observation": "실패를 정상으로 기록", "impact": "잘못된 통과 판단",
                   "resolution": "실패 상태를 별도로 반환"}
        report = reviewer._review_report({"judgments": [dict(details, findingId=0),
                                                       dict(details, findingId=1),
                                                       dict(details, findingId=2)]}, [])
        saved = reviewer.final_review_report(report, [finding, dropped, optional], [finding, optional], [])
        self.assertEqual(saved["judgments"], [
            dict(details, title="결과 조회 실패", kind="required", path="script.sh", line=12)
        ])
        report = reviewer._review_report({"judgments": [dict(details, testId="build"),
                                                       dict(details, testId="unrecorded")]}, [])
        saved = reviewer.final_review_report(report, [], [], [
            {"id": "build", "name": "이미지 빌드", "status": "baseline"}
        ])
        self.assertEqual(saved["judgments"], [
            dict(details, title="이미지 빌드", kind="verification", status="baseline")
        ])

    def test_intent_survives_a_guard_and_leaves_the_bot_verdict_to_revert_to(self):
        quiet = mock.patch.dict(self.bot['_carry_intent'].__globals__, {'_log': lambda *a: None})
        quiet.start(); self.addCleanup(quiet.stop)
        verdict = {'event': 'REQUEST_CHANGES', 'reason': '코멘트로 내는 이유', 'guard': 'P2 2건이 있어 변경을 요청합니다.'}
        result = {'reason': 'x', 'decision': {'judgeEvent': 'COMMENT', 'finalEvent': 'REQUEST_CHANGES', 'reasons': []}}
        override = self.bot['_carry_intent']('COMMENT', verdict, result)
        self.assertEqual((verdict['event'], verdict['guard'], result['event']), ('COMMENT', '', 'COMMENT'))
        self.assertEqual(override['from'], 'REQUEST_CHANGES')
        self.assertEqual(override['reason'], 'P2 2건이 있어 변경을 요청합니다.')
        self.assertEqual(result['decision']['finalEvent'], 'COMMENT')
        self.assertEqual(result['decision']['reasons'][-1]['code'], 'HUMAN_OVERRIDE')

    def test_intent_the_judge_already_followed_needs_no_override(self):
        quiet = mock.patch.dict(self.bot['_carry_intent'].__globals__, {'_log': lambda *a: None})
        quiet.start(); self.addCleanup(quiet.stop)
        verdict = {'event': 'REQUEST_CHANGES', 'reason': 'r', 'guard': ''}
        result = {'reason': 'r', 'decision': {'finalEvent': 'REQUEST_CHANGES', 'reasons': []}}
        self.assertIsNone(self.bot['_carry_intent']('REQUEST_CHANGES', verdict, result))
        self.assertEqual(result['decision']['reasons'][-1]['code'], 'HUMAN_INTENT')

    def test_judge_reports_why_a_finding_was_dropped(self):
        out = {'event': 'APPROVE', 'findings': [
            {'id': 0, 'placement': 'drop', 'dropReason': 'Duplicate'},
            {'id': 1, 'placement': 'drop'},
            {'id': 2, 'placement': 'inline', 'dropReason': 'duplicate'}]}
        with mock.patch.object(reviewer, '_run', return_value=out):
            result = reviewer.judge(META, {}, [self.finding('optional')] * 3, ['APPROVE'])
        self.assertEqual(result['dropReasons'], {0: 'duplicate'})


class TestEvidenceTests(unittest.TestCase):
    def test_large_reports_keep_full_results_but_bound_model_input(self):
        evidence = dict(GOOD, tests=[{'status': 'baseline', 'required': True,
                                    'cases': [{'id': str(i), 'status': 'passed'} for i in range(2000)] +
                                             [{'id': 'core', 'status': 'baseline'}]}])
        compact = runtime._prompt_evidence(evidence)
        test = compact['tests'][0]
        self.assertEqual(test['caseCounts'], {'passed': 2000, 'baseline': 1})
        # Without a planner-declared scope, a case failing on base for the same cause was
        # never run against this PR; it is counted for the judge, not required of the PR.
        self.assertEqual(test['requiredMissingCount'], 0)
        self.assertEqual(len(test['cases']), 40)
        self.assertEqual(len(evidence['tests'][0]['cases']), 2001)

    def cases(self, message='network unavailable'):
        return runtime.parse_junit(('''<testsuite tests="2" failures="1"><testcase classname="contract" name="new_contract"/>
            <testcase classname="contract" name="budget"><failure type="ConnectionError" message="%s">trace</failure></testcase></testsuite>''' % message).encode())

    def test_head_failure_that_passes_on_rerun_is_flaky_not_a_regression(self):
        """같은 head 가 실행마다 다른 케이스에서 떨어져 매번 회귀 가능성으로 적혔다 (#10127)."""
        def run(*failed):
            return runtime.parse_junit(('<testsuite>' + ''.join(
                '<testcase classname="routes" name="%s">%s</testcase>'
                % (name, '<failure type="E" message="closed database">t</failure>' if name in failed else '')
                for name in ('a', 'b', 'c')) + '</testsuite>').encode())
        head = {'name': 'unit', 'command': 'pytest', 'status': 'failed', 'failureKind': 'test', 'cases': run('a', 'b')}
        base = {'status': 'failed', 'cases': run('a')}
        runtime.compare_cases(head, base)
        self.assertEqual([c['id'] for c in runtime.flaky_suspects(head, base)], ['routes::b'])
        again = copy.deepcopy(head)
        runtime.mark_flaky(again, base, {'cases': run('a', 'b')})      # 다시 실패 — 그대로 회귀 후보
        self.assertEqual((again['status'], [c['status'] for c in again['cases']]), ('failed', ['baseline', 'failed', 'passed']))
        runtime.mark_flaky(head, base, {'cases': run('a')})            # 다시 통과 — 불안정
        self.assertEqual((head['status'], [c['status'] for c in head['cases']]), ('baseline', ['baseline', 'flaky', 'passed']))
        evidence = dict(GOOD, tests=[head])
        self.assertEqual(runtime.approval_block(evidence), '')
        # 통과로 세지는 않는다 — 계획이 꼭 집은 케이스면 여전히 미검증이다.
        self.assertIn('flaky', runtime.approval_block(dict(GOOD, tests=[dict(head, requiredCases=['routes::b'])])))
        body = runpy.run_path(str(BOT))['_summary_body']({'runtime': evidence}, [], [], {'event': 'APPROVE'})
        self.assertIn('실행마다 결과가 달라진 테스트', body)
        self.assertIn('routes::b', body)

    def test_partial_passes_survive_same_failure_on_base(self):
        head = {'status': 'failed', 'cases': self.cases(), 'requiredCases': ['contract::new_contract']}
        runtime.compare_cases(head, {'status': 'failed', 'cases': self.cases()})
        self.assertEqual([c['status'] for c in head['cases']], ['passed', 'baseline'])
        self.assertEqual(runtime.approval_block(dict(GOOD, tests=[head])), '')
        # The same report must not approve when the unexecuted budget is a required contract.
        head['requiredCases'].append('contract::budget')
        self.assertIn('핵심', runtime.approval_block(dict(GOOD, tests=[head])))

    def test_mixed_environment_suite_uses_predeclared_scope(self):
        test = {'name': 'overlay', 'status': 'baseline', 'required': True,
                'requiredCases': ['overlay::aws'],
                'scopeReason': 'AWS 전용 변경; SKPC와 Tilt는 영향 없음',
                'cases': [{'id': 'overlay::aws', 'status': 'passed'},
                          {'id': 'overlay::skpc', 'status': 'skipped'},
                          {'id': 'overlay::tilt', 'status': 'baseline'}]}
        self.assertFalse(runtime.approval_block(dict(GOOD, tests=[test])))
        # The same outcomes block when a shared change also requires SKPC/Tilt.
        test['requiredCases'] += ['overlay::skpc', 'overlay::tilt']
        test['scopeReason'] = '공통 템플릿 변경으로 모든 환경에 영향'
        reason = runtime.approval_block(dict(GOOD, tests=[test]))
        for detail in ('overlay::skpc (skipped)', 'overlay::tilt (baseline)', '공통 템플릿'):
            self.assertIn(detail, reason)
        test['requiredCases'] = ['overlay::missing']
        self.assertIn('overlay::missing (보고서에 없음)', runtime.approval_block(dict(GOOD, tests=[test])))
        # A newly failing non-required case must not be silently exempted.
        test['requiredCases'] = ['overlay::aws']
        test['status'] = 'failed'
        test['cases'][1]['status'] = 'failed'
        self.assertTrue(runtime.approval_block(dict(GOOD, tests=[test])))

    def test_same_test_failing_on_base_for_another_reason_is_preexisting_and_kept_for_the_review(self):
        # #7594: the PR cleared base's commit error, so the same broken test reached a later assertion.
        head = {'status': 'failed', 'required': False, 'cases': self.cases('regression')}
        runtime.compare_cases(head, {'status': 'failed', 'cases': self.cases('old bug')})
        self.assertEqual(head['status'], 'baseline')
        case = head['cases'][1]
        self.assertEqual(case['status'], 'baseline')
        self.assertTrue(case['baselineDiffers'])
        self.assertEqual(case['baselineMessage'], 'old bug')
        self.assertEqual(case['message'], 'regression')
        self.assertEqual(runtime.approval_block(dict(GOOD, tests=[{'status': 'passed'}, head])), '')
        # Both messages reach the draft; the bounded model prompt carries only the flag.
        self.assertNotIn('baselineMessage', runtime._prompt_evidence(dict(GOOD, tests=[head]))['tests'][0]['cases'][1])
        # A required case is still unverified, whatever base did.
        head.update(required=True, requiredCases=['contract::budget'])
        self.assertIn('핵심', runtime.approval_block(dict(GOOD, tests=[head])))

    def test_failure_absent_or_passing_on_base_still_blocks(self):
        head = {'status': 'failed', 'cases': self.cases('regression')}
        base = [dict(c, status='passed') for c in self.cases('regression')]
        runtime.compare_cases(head, {'cases': base})
        self.assertEqual(head['status'], 'failed')
        head = {'status': 'failed', 'cases': self.cases('regression')}
        runtime.compare_cases(head, {'cases': self.cases('regression')[:1]})
        self.assertEqual(head['status'], 'failed')

    def test_failure_signature_ignores_only_incidental_traceback_source_and_addresses(self):
        def report(address, code, message='DNS failure'):
            return runtime.parse_junit((
                '<testsuite><testcase classname="c" name="t"><failure type="ConnectionError" '
                'message="%s: object at %s">%s</failure></testcase></testsuite>'
                % (message, address, code)).encode())
        head = {'status': 'failed', 'cases': report('0xabc', 'new source')}
        runtime.compare_cases(head, {'cases': report('0x123', 'old source')})
        self.assertEqual(head['status'], 'baseline')

    def test_missing_report_is_not_baseline_and_skipped_required_case_blocks(self):
        head = {'status': 'failed'}
        runtime.compare_cases(head, {'status': 'failed'})
        self.assertEqual(head['status'], 'failed')
        head = {'status': 'passed', 'cases': [{'id': 'a', 'status': 'skipped'}]}
        self.assertTrue(runtime.approval_block(dict(GOOD, tests=[head])))

    def test_auto_scope_excludes_designed_skips_and_same_cause_base_failures(self):
        # #8535: a 210-case config suite with 2 pre-existing failures and 4 pytest.skip
        # parameters (environments without Azure login) must not block an approval.
        xml = b'''<testsuite><testcase classname="c" name="aws"/>
            <testcase classname="c" name="core"><skipped type="pytest.skip" message="Core: Azure login absent"/></testcase>
            <testcase classname="c" name="deploy"><failure type="AssertionError" message="old"/></testcase></testsuite>'''
        head = {'name': 'contract', 'status': 'failed', 'required': True, 'cases': runtime.parse_junit(xml)}
        self.assertEqual(head['cases'][1]['skipReason'], 'Core: Azure login absent')
        runtime.compare_cases(head, {'status': 'failed', 'cases': runtime.parse_junit(xml)})
        self.assertEqual(head['status'], 'baseline')
        self.assertEqual(runtime.required_case_ids(head), {'c::aws'})
        self.assertEqual(runtime.approval_block(dict(GOOD, tests=[head])), '')
        self.assertTrue(validation.satisfied(dict(head, status='passed')))
        # The saved obligation records only executed cases, so a later run is held to those.
        saved = validation.obligations({'plan': {'tests': [{'name': 'contract', 'command': 'pytest'}]},
                                        'tests': [dict(head, command='pytest')]})
        self.assertEqual(saved[0]['requiredCases'], ['c::aws'])
        # A base failure with a different cause is still this PR's to explain.
        head['cases'][2].update(baselineDiffers=True)
        self.assertIn('c::deploy (baseline)', runtime.approval_block(dict(GOOD, tests=[head])))
        # A suite with nothing executed verified nothing.
        nothing = {'name': 'contract', 'status': 'passed', 'required': True,
                   'cases': [{'id': 'c::core', 'status': 'skipped', 'skipReason': 'no env'}]}
        self.assertIn('통과한 케이스가 없음', runtime.approval_block(dict(GOOD, tests=[nothing])))
        self.assertFalse(validation.satisfied(nothing))

    def test_command_without_report_failing_identically_on_base_is_preexisting(self):
        # #8991: an optional type-check whose only errors already exist on base.
        errors = "src/__tests__/old.test.tsx(71,52): error TS2345: Argument of type 'x' is not assignable.\n"
        head = {'name': 'type-check', 'status': 'failed', 'required': False, 'exitCode': 2,
                'output': '> tsc --noEmit\n' + errors + ' ELIFECYCLE  Command failed with exit code 2.\n'}
        runtime.compare_cases(head, {'status': 'failed', 'exitCode': 2, 'output': errors + 'ELIFECYCLE Command failed with exit code 2.'})
        self.assertEqual(head['status'], 'baseline')
        self.assertNotIn('baselineDiffers', head)
        self.assertEqual(runtime.approval_block(dict(GOOD, tests=[{'status': 'passed'}, head])), '')
        # #10183: tsc exits 1 or 2 for the same errors; the wrapper's echo of that code is not an error.
        head = {'name': 'type-check', 'status': 'failed', 'exitCode': 1,
                'output': errors + ' ELIFECYCLE  Command failed with exit code 1.\n'}
        runtime.compare_cases(head, {'status': 'failed', 'exitCode': 2, 'output': errors + ' ELIFECYCLE  Command failed with exit code 2.\n'})
        self.assertEqual(head['status'], 'baseline')
        self.assertNotIn('baselineDiffers', head)
        # The echo alone names no error, so it proves nothing and the failure stays.
        head = {'status': 'failed', 'exitCode': 1, 'output': ' ELIFECYCLE  Command failed with exit code 1.\n'}
        runtime.compare_cases(head, {'status': 'failed', 'exitCode': 1, 'output': ' ELIFECYCLE  Command failed with exit code 1.\n'})
        self.assertEqual(head['status'], 'failed')
        # A new error line is this PR's regression even when the old one is still there.
        head = {'status': 'failed', 'exitCode': 2, 'output': errors + 'src/new.ts(1,1): error TS2322: boom\n'}
        runtime.compare_cases(head, {'status': 'failed', 'exitCode': 2, 'output': errors})
        self.assertEqual(head['status'], 'failed')
        # Base passing, or no error line to compare, keeps the failure.
        head = {'status': 'failed', 'exitCode': 2, 'output': errors}
        runtime.compare_cases(head, {'status': 'passed', 'exitCode': 0, 'output': errors})
        self.assertEqual(head['status'], 'failed')
        head = {'status': 'failed', 'exitCode': 1, 'output': 'done\n'}
        runtime.compare_cases(head, {'status': 'failed', 'exitCode': 1, 'output': 'done\n'})
        self.assertEqual(head['status'], 'failed')

    def test_ruff_format_in_combined_check_compares_the_reported_paths(self):
        command = 'cd service && uv run --locked ruff check app && uv run --locked ruff format --check app'

        def run(path, formatted):
            return {'name': 'ruff', 'command': command, 'status': 'failed', 'required': False,
                    'exitCode': 1, 'output': f'All checks passed!\nWould reformat: {path}\n'
                    f'1 file would be reformatted, {formatted} files already formatted\n'}

        base = run('app/mail.py', 99)
        head = run('app/mail.py', 100)
        runtime.compare_cases(head, base)
        self.assertEqual(head['status'], 'baseline')
        self.assertFalse(runtime.approval_block(dict(GOOD, tests=[{'status': 'passed'}, head])))

        for head in (run('app/new.py', 100),
                     dict(run('app/mail.py', 100), output='All checks passed!\nWould reformat: app/mail.py'),
                     dict(run('app/mail.py', 100), output='app/mail.py:1:1: F401 unused import'),
                     dict(run('app/mail.py', 100), exitCode=2)):
            with self.subTest(head=head):
                runtime.compare_cases(head, base)
                self.assertEqual(head['status'], 'failed')
                self.assertIn('ruff (failed)', runtime.approval_block(dict(GOOD, tests=[{'status': 'passed'}, head])))

    def test_session_failure_with_every_case_passing_is_compared_by_output(self):
        # #9854: all five cases passed, but a background thread tripped the repository's
        # network guard and pytest exited 1 — on base as well.
        def run(seconds, banner='External network blocked outside test execution'):
            return {'name': 'adjacent', 'status': 'failed', 'required': False, 'exitCode': 1,
                    'cases': [{'id': 'chat::a', 'status': 'passed'}, {'id': 'chat::b', 'status': 'passed'}],
                    'output': '..      [100%%]!!!!!!!!!! %s !!!!!!!!!!\n'
                              "External network blocked: socket.getaddrinfo host=b'llm-proxy.test'.\n\n"
                              '2 passed, 17400 deselected in %s\n' % (banner, seconds)}
        head = run('29.98s')
        runtime.compare_cases(head, run('31.44s'))
        self.assertEqual(head['status'], 'baseline')
        self.assertEqual(runtime.approval_block(dict(GOOD, tests=[{'status': 'passed'}, head])), '')
        # A session that stops for another reason on head is this PR's.
        head = run('29.98s', 'Interrupted: 1 error during collection')
        runtime.compare_cases(head, run('31.44s'))
        self.assertEqual(head['status'], 'failed')
        # Base passing keeps the failure.
        head = run('29.98s')
        runtime.compare_cases(head, dict(run('31.44s'), status='passed', exitCode=0))
        self.assertEqual(head['status'], 'failed')
        self.assertIn('실패하거나', runtime.approval_block(dict(GOOD, tests=[{'status': 'passed'}, head])))

    def test_per_run_temporary_directory_names_do_not_make_a_base_failure_differ(self):
        # #8535: pytest numbers its tmp_path per run, so the same render failure carried
        # pytest-1 on base and pytest-2 on head and looked like a different cause.
        def report(run):
            return runtime.parse_junit((
                '<testsuite><testcase classname="c" name="render"><failure type="AssertionError" '
                'message="kubectl kustomize failed: /tmp/pytest-of-root/pytest-%d/test_render0/overlay '
                'stderr=error: unable to run helm HELM_CACHE_HOME=/tmp/kustomize-helm-%d/.cache\n'
                ' +  where 1 = CompletedProcess(args=[/tmp/pytest-of-root/pytest-%d/test_rend...ize-helm-%d)"/>'
                '</testcase></testsuite>' % (run, run * 123456789, run, run * 123456789)).encode())
        head = {'name': 'config', 'status': 'failed', 'required': True, 'cases': report(2)}
        runtime.compare_cases(head, {'status': 'failed', 'cases': report(1)})
        self.assertEqual(head['status'], 'baseline')
        self.assertNotIn('baselineDiffers', head['cases'][0])
        self.assertEqual(runtime.required_case_ids(head), set())
        # Evidence recorded before the normalization keeps the flag; the kept messages decide.
        stale = dict(head['cases'][0], baselineDiffers=True, baselineMessage=report(1)[0]['message'])
        self.assertFalse(validation.executed(stale))
        self.assertTrue(validation.executed(dict(stale, baselineMessage='a different cause')))

    def test_a_passing_rewrite_covers_a_command_that_fails_identically_on_base(self):
        # #8990: the planner fixed a migration command's working directory without a
        # repairReason, so the original ran beside the rewrite and failed on base too.
        original = {'id': 'test-1', 'name': '마이그레이션 왕복', 'status': 'baseline', 'required': True,
                    'failureKind': 'infrastructure', 'exitCode': 1}
        rewrite = {'id': 'test-2', 'name': '마이그레이션 왕복', 'status': 'passed', 'required': True}
        self.assertEqual(runtime.approval_block(dict(GOOD, tests=[original, rewrite])), '')
        self.assertIn('통과 근거 없음', runtime.approval_block(dict(GOOD, tests=[original])))
        # #9864: a baseline was executed on head and base; the message must not read as "not run".
        self.assertIn('실행했으나 base 에서도 같은 명령이 실패', runtime.approval_block(dict(GOOD, tests=[original])))
        self.assertNotIn('실행 검증이 필요', runtime.approval_block(dict(GOOD, tests=[original])))
        self.assertIn('통과 근거 없음', runtime.approval_block(dict(GOOD, tests=[original, dict(rewrite, name='다른 검사')])))

    def test_reports_reject_entities_and_unrepresented_collection_error(self):
        for xml in (b'<!DOCTYPE x><testsuite/>', b'<testsuite errors="1"><testcase name="a"/></testsuite>'):
            with self.assertRaises(ValueError):
                runtime.parse_junit(xml)

    def test_parameterized_duplicate_names_keep_results_without_false_baseline_matching(self):
        xml = b'<testsuite><testcase name="a"/><testcase name="a"><failure message="bad"/></testcase></testsuite>'
        cases = runtime.parse_junit(xml)
        self.assertEqual([case['status'] for case in cases], ['passed', 'failed'])
        self.assertEqual(len({case['id'] for case in cases}), 2)
        head = {'status': 'failed', 'cases': cases, 'requiredCases': ['::a']}
        runtime.compare_cases(head, {'cases': runtime.parse_junit(xml)})
        self.assertEqual(head['status'], 'failed')
        self.assertEqual(len(runtime.required_case_ids(head)), 2)
        self.assertTrue(runtime.approval_block(dict(GOOD, tests=[head])))

    def test_ci_replacement_requires_exact_head_check_and_scope(self):
        meta = dict(META, _ci_evidence={'sha': 'head', 'state': 'success', 'checks': [{'name': 'unit', 'conclusion': 'SUCCESS'}]})
        self.assertTrue(runtime.ci_covers(meta, ['unit'], 'workflow runs contract tests'))
        for names, reason in [(['other'], 'scope'), (['unit'], ''), ([], 'scope')]:
            self.assertFalse(runtime.ci_covers(meta, names, reason))
        meta['_ci_evidence']['sha'] = 'old'
        self.assertFalse(runtime.ci_covers(meta, ['unit'], 'scope'))

    def test_ci_never_replaces_obligation_or_service_tests(self):
        meta = dict(META, _ci_evidence={'sha': 'head', 'state': 'success',
                                        'checks': [{'name': 'validate-alembic-graph', 'conclusion': 'SUCCESS'}]})
        spec = {'name': 'roundtrip', 'command': 'alembic downgrade x && alembic upgrade head',
                'ciChecks': ['validate-alembic-graph'], 'ciReason': '그래프만 검증하므로 별도로 실행한다'}
        self.assertTrue(runtime.ci_replaces(meta, spec))
        self.assertFalse(runtime.ci_replaces(meta, dict(spec, covers=['migration-roundtrip'])))
        self.assertFalse(runtime.ci_replaces(meta, dict(spec, requires=['postgres'])))
        evidence = {'sha': 'head', 'tests': [], 'plan': {'tests': [dict(spec, covers=['migration-roundtrip'])]}}
        self.assertEqual(runtime.refresh_ci(evidence, meta)['tests'][0]['status'], 'not_run')

    def test_successful_ci_completes_missing_setup_but_does_not_erase_local_failure(self):
        meta = dict(META, _ci_evidence={'sha': 'head', 'state': 'success', 'checks': [{'name': 'unit', 'conclusion': 'SUCCESS'}]})
        spec = {'name': 'unit', 'command': 'pytest', 'ciChecks': ['unit'], 'ciReason': 'workflow runs exact changed test'}
        evidence = dict(GOOD, status='incomplete', tests=[], limitations=['setup failed'], plan={'tests': [spec], 'limitations': []})
        updated = runtime.refresh_ci(evidence, meta)
        self.assertEqual(runtime.approval_block(updated), '')
        evidence['tests'] = [dict(spec, status='failed')]
        self.assertTrue(runtime.approval_block(runtime.refresh_ci(evidence, meta)))

    def test_ci_only_plan_never_starts_duplicate_container(self):
        plan = {'testsApplicable': True, 'visualApplicable': False, 'setup': 'setup',
                'tests': [{'name': 'unit', 'command': 'pytest', 'ciChecks': ['unit'], 'ciReason': 'exact coverage'}],
                'start': '', 'browser': '', 'scenarios': [], 'limitations': []}
        meta = dict(META, _ci_evidence={'sha': 'head', 'state': 'success', 'checks': [{'name': 'unit', 'conclusion': 'SUCCESS'}]})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(reviewer, 'STATE_DIR', tmp), \
                mock.patch.object(runtime, '_plan', return_value=plan), mock.patch.object(runtime, 'Container') as container:
            result = runtime.collect(meta, [], tmp, {})
        container.assert_not_called()
        self.assertFalse(runtime.approval_block(result))

    def test_runtime_recovery_runs_only_the_missing_command(self):
        plan = {'testsApplicable': True, 'visualApplicable': False, 'setup': '',
                'tests': [{'name': 'done', 'command': 'passed'}, {'name': 'missing', 'command': 'missing'}],
                'start': '', 'browser': '', 'scenarios': [], 'limitations': []}
        previous = dict(GOOD, tests=[{'name': 'done', 'command': 'passed', 'status': 'passed'}])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(reviewer, 'STATE_DIR', tmp), \
                mock.patch.object(runtime, '_plan', return_value=plan), \
                mock.patch.object(runtime, '_provision', return_value={}), \
                mock.patch.object(runtime.Container, 'close'), \
                mock.patch.object(runtime, '_test', return_value={'name': 'missing', 'command': 'missing', 'status': 'passed'}) as test:
            result = runtime.collect(META, [], tmp, {}, previous=previous)
        runtime._LIVE_CONTAINERS.clear()
        self.assertEqual(test.call_count, 1)
        self.assertEqual(test.call_args.args[1]['command'], 'missing')
        self.assertTrue(result['tests'][0]['reused'])
        self.assertFalse(runtime.approval_block(result))

    def test_stored_test_failure_killed_by_a_signal_is_run_again(self):
        # co#13756: 예전 규칙이 'test' 로 적어 둔 Aborted 실패를 그대로 재사용하지 않는다.
        spec = {'name': 'scope', 'command': 'tsc'}
        plan = {'testsApplicable': True, 'visualApplicable': False, 'setup': '', 'tests': [spec],
                'start': '', 'browser': '', 'scenarios': [], 'limitations': []}
        previous = dict(GOOD, tests=[dict(spec, status='failed', exitCode=1, failureKind='test',
                                          output='bash: line 1:  1054 Aborted                 node tsc\n')])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(reviewer, 'STATE_DIR', tmp), \
                mock.patch.object(runtime, '_plan', return_value=plan), \
                mock.patch.object(runtime, '_provision', return_value={}), \
                mock.patch.object(runtime.Container, 'close'), \
                mock.patch.object(runtime, '_test', return_value=dict(spec, status='passed')) as test:
            result = runtime.collect(META, [], tmp, {}, previous=previous)
        runtime._LIVE_CONTAINERS.clear()
        self.assertEqual(test.call_count, 1)
        self.assertFalse(result['tests'][0].get('reused'))
        self.assertFalse(runtime.approval_block(result))

    def test_reused_failure_is_compared_with_its_stored_base_output_again(self):
        # #10183: the verdict of an older comparison rule must not outlive the rule.
        errors = "src/old.test.tsx(1151,9): error TS2532: Object is possibly 'undefined'.\n"
        spec = {'id': 'types', 'name': 'type-check', 'command': 'pnpm run type-check',
                'scopeChecks': ['unit'], 'scopeReason': 'unit covers the changed behaviour'}
        plan = {'testsApplicable': True, 'visualApplicable': False, 'setup': '',
                'tests': [{'id': 'unit', 'name': 'unit', 'command': 'pytest'}, spec],
                'start': '', 'browser': '', 'scenarios': [], 'limitations': []}
        failed = dict(spec, status='failed', failureKind='test', exitCode=1, baselineAttempted=True,
                      output=errors + ' ELIFECYCLE  Command failed with exit code 1.\n')
        base = dict(spec, status='failed', failureKind='test', exitCode=2,
                    output=errors + ' ELIFECYCLE  Command failed with exit code 2.\n')
        previous = dict(GOOD, tests=[{'id': 'unit', 'name': 'unit', 'command': 'pytest', 'status': 'passed'}, failed],
                        baseline={'status': 'complete', 'tests': [base]})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(reviewer, 'STATE_DIR', tmp), \
                mock.patch.object(runtime, '_plan', return_value=plan), \
                mock.patch.object(runtime, 'Container') as container:
            result = runtime.collect(META, [], tmp, {}, previous=previous)
        container.assert_not_called()
        self.assertEqual(result['tests'][1]['status'], 'baseline')
        self.assertFalse(runtime.approval_block(result))

    def test_recovery_is_bounded_and_passes_successful_evidence_to_next_attempt(self):
        bad = dict(GOOD, status='incomplete', limitations=['setup failed'], cost_usd=1)
        with mock.patch.object(runtime, '_collect_once', side_effect=[bad, bad, GOOD]) as collect:
            result = runtime.collect(META, [], '/tmp', {})
        self.assertEqual(collect.call_count, 3)

        self.assertEqual(collect.call_args_list[1].args[-1]['tests'], GOOD['tests'])
        self.assertEqual(result['cost_usd'], 2)
        with mock.patch.object(runtime, '_collect_once', return_value=bad) as collect:
            runtime.collect(META, [], '/tmp', {})
        self.assertEqual(collect.call_count, 3)

    def test_browser_timeout_replans_with_failure_evidence_and_preserves_tests(self):
        for error in ('TimeoutError: missing button', 'strict mode violation: two buttons',
                      'TypeError: page.getByDisplayValue is not a function'):
            failed = dict(GOOD, browser={'status': 'failed', 'output': error}, screenshots=['failure.png'])
            with self.subTest(error=error), \
                    mock.patch.object(runtime, '_collect_once', side_effect=[failed, copy.deepcopy(GOOD)]) as collect:
                result = runtime.collect(META, [], '/tmp', {})
            self.assertEqual(collect.call_count, 2)
            self.assertEqual(collect.call_args.args[-1]['tests'], GOOD['tests'])
            self.assertIn('failure.png', collect.call_args.args[0]['_runtime_retry']['screenshots'])
            self.assertFalse(runtime.approval_block(result))

    def test_product_assertion_is_not_replanned_until_it_passes(self):
        failed = dict(GOOD, visualApplicable=True,
                      browser={'status': 'failed', 'output': 'AssertionError: footer overlaps list'})
        with mock.patch.object(runtime, '_collect_once', return_value=failed) as collect:
            result = runtime.collect(META, [], '/tmp', {})
        self.assertEqual(collect.call_count, 1)
        self.assertTrue(runtime.approval_block(result))


class SummaryBodyNoiseTests(unittest.TestCase):
    """게시 본문은 작성자가 읽을 것만 — 봇의 작업 일지와 통과한 것의 목록은 싣지 않는다."""

    def body(self, payload):
        return runpy.run_path(str(BOT))['_summary_body'](payload, [], [], {'event': 'APPROVE'})

    def test_passing_evidence_stays_short(self):
        ids = ['t::case_%d' % i for i in range(500)]
        test = {'name': 'unit', 'command': 'uv run pytest --junitxml=/work/x.xml', 'status': 'passed',
                'scopeReason': 'why this scope', 'requiredCases': ids, 'covers': ['migration-roundtrip'],
                'cases': [{'id': i, 'status': 'passed'} for i in ids]}
        evidence = dict(GOOD, tests=[test], requiredChecks=[{'kind': 'migration-roundtrip', 'paths': ['m.py']}])
        text = self.body({'runtime': evidence, 'summary': '**batch-001-code-reviewer** — RepoMind 는 호출하지 않았다',
                          'ci_evidence': {'state': 'success', 'sha': 'head', 'checks': [
                              {'name': 'gate', 'conclusion': 'SKIPPED', 'url': 'u1'},
                              {'name': 'graph', 'conclusion': 'SUCCESS', 'url': 'u2'}]},
                          'coverage': {'files': 3, 'batches': 1, 'completed': 3, 'planned': 3,
                                       'integrationCompleted': 0, 'integrationPlanned': 0}})
        self.assertIn('필수 케이스 500건 모두 통과', text)
        for noise in ('t::case_1', '--junitxml', 'why this scope', '리뷰어 요약', 'RepoMind', 'SKIPPED',
                      'graph', '화면 검증', '묶음 검토', '위 수치는', 'migration-roundtrip'):
            self.assertNotIn(noise, text)
        self.assertLess(len(text), 600)

    def test_problems_are_still_named(self):
        test = {'name': 'unit', 'command': 'pytest', 'status': 'failed', 'requiredCases': ['t::ok', 't::bad', 't::gone'],
                'cases': [{'id': 't::ok', 'status': 'passed'}, {'id': 't::bad', 'status': 'failed'}]}
        evidence = dict(GOOD, tests=[test], requiredChecks=[{'kind': 'migration-roundtrip', 'paths': ['m.py']}],
                        visual={'status': 'failed', 'summary': '버튼이 안 보임'})
        text = self.body({'runtime': evidence,
                          'ci_evidence': {'state': 'failure', 'sha': 'head', 'checks': [
                              {'name': 'lint', 'conclusion': 'FAILURE', 'url': 'u'}]},
                          'coverage': {'files': 3, 'batches': 2, 'completed': 1, 'planned': 2,
                                       'integrationCompleted': 0, 'integrationPlanned': 1}})
        self.assertIn('`t::bad` (failed)', text)
        self.assertIn('`t::gone` (결과 없음)', text)
        self.assertNotIn('t::ok', text)
        self.assertIn('migration-roundtrip', text)
        self.assertIn('화면 검증: failed — 버튼이 안 보임', text)
        self.assertIn('lint: FAILURE', text)
        self.assertIn('묶음 검토 완료 1/2', text)


class RejudgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(store, 'STATE_DIR', self.temp.name))
        self.stack.enter_context(mock.patch.object(store, 'set_current'))
        self.stack.enter_context(mock.patch.object(store, 'clear_current'))
        self.stack.enter_context(mock.patch.object(preflight, 'check', return_value={'ok': True, 'checks': [], 'reason': ''}))
        self.bot = runpy.run_path(str(BOT))
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['repos'] = {'o/r': {'enabled': True}}
        self.cfg['post'].update(dryRun=False, polish={'enabled': False})
        self.meta = dict(META, statusCheckRollup=[{'name': 'unit', 'conclusion': 'SUCCESS', 'status': 'COMPLETED'}])
        for name, value in [('active_account', 'me'), ('env_for', {}), ('pr_meta', self.meta),
                            ('last_review_request', None), ('review_requester', None), ('pr_files', [FILE]),
                            ('pending_review', None)]:
            self.stack.enter_context(mock.patch.object(github, name, return_value=value))
        self.post = self.stack.enter_context(mock.patch.object(github, 'post_review'))
        self.stack.enter_context(mock.patch.dict(self.bot['process_pr'].__globals__, {'_log': lambda *_: None, '_verify_posted': lambda *_: None}))
        self.review = self.stack.enter_context(mock.patch.object(reviewer, 'review', side_effect=AssertionError('must reuse review')))
        self.prepare = self.stack.enter_context(mock.patch.object(worktree, 'prepare', side_effect=AssertionError('must reuse review')))
        self.judge = self.stack.enter_context(mock.patch.object(reviewer, 'judge', return_value={'event': 'APPROVE', 'reason': 'verified', 'placements': {}}))
        self.snapshot = {'identity': checkpoints.identity(self.meta, self.cfg, 'me'),
                         'payload': {'findings': [], 'summary': 'traced callers', 'errors': [], 'runtime': copy.deepcopy(GOOD)},
                         'files': [FILE], 'created': time.time(), 'waitingSince': time.time(),
                         'waiting': True, 'watchCI': True, 'ci': {'state': 'pending'}}
        checkpoints.save('o/r', 1, self.snapshot)

    def process(self):
        return self.bot['process_pr']({'repo': 'o/r', 'number': 1, '_rejudge': True}, self.cfg, {})

    def pro_checkpoint(self, **updates):
        from lib import pro_review
        self.cfg['review']['profile'] = 'pro'
        self.snapshot['identity'] = checkpoints.identity(self.meta, pro_review.configure(self.cfg), 'me')
        self.snapshot['payload'].update(coverage={'complete': True})
        self.snapshot['payload'].update(updates)
        checkpoints.save('o/r', 1, self.snapshot)

    def test_focused_review_still_executes_full_pr_and_keeps_all_diff_evidence(self):
        self.cfg['review']['profile'] = 'pro'
        files = [FILE, dict(FILE, filename='other.py')]
        self.meta['changedFiles'] = len(files)
        focus = {'changed': ['a.py'], 'reviewed': ['a.py'], 'carried': ['other.py'], 'impactChecks': []}
        self.stack.enter_context(mock.patch.object(self.bot['rereview'], 'plan', return_value=focus))
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        self.review.side_effect = None
        self.review.return_value = {'findings': [], 'errors': [], 'summary': 'checked',
                                    'coverage': {'complete': True, 'focus': focus}, '_meta': {'cost_usd': 1}}
        for target, name, value in [(github, 'pr_files', files), (worktree, 'complete_patches', files),
                                    (worktree, 'file_history', {}), (github, 'file_review_comments', {}),
                                    (github, 'linked_issues', []), (worktree, 'cleanup', []),
                                    (self.bot['janitor'], 'drop_session', None)]:
            self.stack.enter_context(mock.patch.object(target, name, return_value=value))
        execution = self.stack.enter_context(mock.patch.object(runtime, 'collect', return_value=copy.deepcopy(GOOD)))
        self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {})
        self.assertEqual(execution.call_args.args[1], files)
        self.assertEqual(self.review.call_args.kwargs['focus'], focus)
        self.assertEqual(checkpoints.load('o/r', 1)['files'], files)
        self.assertIn('직전 검토 이후', self.post.call_args.args[3])

    def test_impact_discovery_precedes_execution_and_new_review_gap_blocks_approval(self):
        self.cfg['review']['profile'] = 'pro'
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        Path(self.temp.name, 'checkout.html').write_text('checkout')
        self.review.side_effect = None
        new = dict(source='a.py', path='checkout.html', behavior='preserve checkout totals', browser=True)
        self.review.return_value = {'findings': [], 'errors': [], 'summary': 'checked',
                                    'coverage': {'complete': True}, '_meta': {'cost_usd': 1},
                                    '_tasks': {'core': {'regressionChecks': [new, new]}}}
        for target, name, value in [(worktree, 'complete_patches', [FILE]), (worktree, 'file_history', {}),
                                    (github, 'file_review_comments', {}), (github, 'linked_issues', []),
                                    (worktree, 'cleanup', []), (self.bot['janitor'], 'drop_session', None)]:
            self.stack.enter_context(mock.patch.object(target, name, return_value=value))
        impact = self.bot['impact']
        first = impact.requirement('a.py', 'old.py', 'test import', candidate=True)
        self.stack.enter_context(mock.patch.object(impact, 'discover', return_value=[first]))
        initial = dict(copy.deepcopy(GOOD), impactRequirements=[first], cost_usd=2,
                       plan={'unrelatedImpacts': {first['id']: 'different name'}})
        def collect(meta, files, wt, config, **kw):
            if not self.review.called:
                self.assertEqual(meta['_impact'], [first])
                return initial
            self.assertIs(kw['previous'], initial)
            self.assertEqual(len(meta['_impact']), 2)
            self.assertEqual(meta['_impact'][1]['path'], 'checkout.html')
            return dict(copy.deepcopy(initial), cost_usd=3)
        execution = self.stack.enter_context(mock.patch.object(runtime, 'collect', side_effect=collect))
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {})
        self.assertEqual(execution.call_count, 2)
        self.assertEqual(result['followUps'][-1]['missing'], 1)
        self.assertEqual(result['cost_usd'], 6)
        self.assertEqual(result['event'], 'COMMENT')
        self.assertIn('checkout.html', self.post.call_args.args[3])
        self.assertEqual(self.judge.call_args.args[1]['runtime']['impactRequirements'][1]['path'], 'checkout.html')

    def test_new_decision_does_not_copy_previous_verdict_or_publish(self):
        self.pro_checkpoint(coverage={'complete': True, 'planned': 1, 'completed': 1,
                                    'integrationPlanned': 0, 'integrationCompleted': 0})
        self.process()
        self.assertEqual(self.judge.call_count, 1)
        self.judge.return_value = {'event': 'COMMENT', 'reason': 'new decision', 'placements': {}}
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        self.cfg['notify'] = {'enabled': False}
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        self.stack.enter_context(mock.patch.object(worktree, 'complete_patches', return_value=[FILE]))
        self.stack.enter_context(mock.patch.object(worktree, 'cleanup', return_value=[]))
        self.stack.enter_context(mock.patch.object(self.bot['impact'], 'discover', return_value=[]))
        self.stack.enter_context(mock.patch.object(self.bot['impact'], 'additions', return_value=[]))
        self.stack.enter_context(mock.patch.object(runtime, 'refresh_evidence', return_value=(copy.deepcopy(GOOD), False)))
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1, '_freshDecision': True},
                                        self.cfg, {}, force=True, rejudge=True)
        self.assertEqual(result['cache'], {'review': True, 'runtime': True, 'decision': False})
        self.assertEqual(self.judge.call_count, 2)
        self.assertEqual(self.post.call_count, 1)
        self.assertFalse(result['posted'])
        self.assertEqual(json.loads(Path(result['draftPayload']).read_text())['reason'], 'new decision')
        self.assertFalse(checkpoints.load('o/r', 1)['watchCI'])

    def test_failed_judge_retries_only_judgment(self):
        self.pro_checkpoint()
        self.judge.side_effect = reviewer.ReviewError('temporary error')
        with self.assertRaises(reviewer.ReviewError):
            self.process()
        self.assertTrue(checkpoints.progress_path('o/r', 1).exists())
        self.judge.side_effect = None
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {}, force=True, rejudge=True)
        self.assertEqual(result['cache'], {'review': True, 'runtime': True, 'decision': False})
        self.assertFalse(checkpoints.progress_path('o/r', 1).exists())
        self.assertEqual(self.judge.call_count, 2)
        self.post.assert_called_once()

    def test_head_move_during_review_stops_before_judge_and_saves_evidence(self):
        self.pro_checkpoint()
        with mock.patch.object(github, 'pr_meta', side_effect=[self.meta, dict(self.meta, headRefOid='new')]):
            with self.assertRaises(reviewer.HeadMovedError):
                self.process()
        self.judge.assert_not_called()
        self.post.assert_not_called()
        new = dict(self.snapshot['identity'], head='new')
        previous = checkpoints.latest_progress('o/r', 1, new, None)
        self.assertNotIn('_reuse', previous)
        self.assertFalse(checkpoints.review_context(previous, new)['sameRevision'])
        self.assertIsNone(checkpoints.latest_progress('o/r', 1, dict(new, account='someone'), None))

    def test_partial_failure_reuses_finished_reviewers_and_runtime(self):
        self.cfg['review'].update(profile='pro', followUp=False)
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        for target, name, value in [(worktree, 'complete_patches', [FILE]), (worktree, 'file_history', {}),
                                    (github, 'file_review_comments', {}), (github, 'linked_issues', []),
                                    (worktree, 'cleanup', []), (self.bot['janitor'], 'drop_session', None)]:
            self.stack.enter_context(mock.patch.object(target, name, return_value=value))
        execution = self.stack.enter_context(mock.patch.object(runtime, 'collect', return_value=copy.deepcopy(GOOD)))
        tasks = {'batch-001-code-reviewer': {'findings': [], '_meta': {'cost_usd': 1}}}
        self.review.side_effect = [
            {'findings': [], 'errors': ['failed security'], '_tasks': tasks,
             'coverage': {'complete': False}, '_meta': {'cost_usd': 1}},
            {'findings': [], 'errors': [], '_tasks': tasks,
             'coverage': {'complete': True}, '_meta': {'cost_usd': 1}}]
        pr = {'repo': 'o/r', 'number': 1}
        with self.assertRaises(reviewer.ReviewError):
            self.bot['process_pr'](pr, self.cfg, {}, force=True)
        self.post.assert_not_called()
        self.bot['process_pr'](pr, self.cfg, {}, force=True, rejudge=True)
        self.assertEqual(execution.call_count, 1)
        self.assertEqual(self.review.call_args.kwargs['previous_tasks'], tasks)
        self.post.assert_called_once()

    def test_pro_success_keeps_runtime_and_uses_sonnet_without_polish(self):
        self.pro_checkpoint()
        with mock.patch.object(reviewer, 'polish', side_effect=AssertionError('unexpected polish')):
            self.assertTrue(self.process()['posted'])
        self.assertEqual(self.judge.call_args.kwargs['model'], 'sonnet')
        self.post.assert_called_once()

    def test_pro_blocks_incomplete_verification_even_on_rejudge(self):
        self.pro_checkpoint(findings=[{'_verify': {'error': 'timeout'}}])
        with self.assertRaisesRegex(reviewer.ReviewError, '미완료'):
            self.process()
        self.judge.assert_not_called()
        self.post.assert_not_called()

    def test_metered_judge_exhaustion_never_posts_or_restarts_on_tick(self):
        from lib import usage
        self.cfg['review']['tokenBudget'] = 10
        self.pro_checkpoint()
        def spend(*args, **kwargs):
            usage.add({'usage': {'output_tokens': 10}}, tag='verdict')
            return {'event': 'APPROVE', 'reason': 'verified', 'placements': {}}
        self.judge.side_effect = spend
        result = self.process()
        self.assertEqual(result['event'], 'PENDING')
        self.assertEqual(result['decision']['reasons'][0]['consumed'], 10)
        self.assertFalse(result['posted'])
        self.post.assert_not_called()
        state = {}
        store.mark(state, 'o/r', 1, 'head', pending=True, decision=result['decision'])
        self.assertIn('skipped', self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, state))
        self.assertEqual(self.judge.call_count, 1)
        self.assertIsNone(store.budget_hold(state, 'o/r', 1, 'head', 'base', 'me', 'later', 10))
        self.assertIsNone(store.budget_hold(state, 'o/r', 1, 'new', 'base', 'me', None, 10))
        self.assertIsNone(store.budget_hold(state, 'o/r', 1, 'head', 'base', 'me', None, 20))

    def test_pro_blocks_failed_judge(self):
        self.pro_checkpoint()
        self.judge.side_effect = reviewer.ReviewError('timeout')
        with self.assertRaisesRegex(reviewer.ReviewError, '미완료'):
            self.process()
        self.post.assert_not_called()

    def test_ci_completion_rejudges_without_repeating_review_and_posts_once(self):
        result = self.process()
        self.assertTrue(result['posted'])
        self.assertEqual(result['event'], 'APPROVE')
        self.review.assert_not_called()
        self.prepare.assert_not_called()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(checkpoints.watching(self.cfg), [])
        self.assertIn('skipped', self.process())
        self.assertEqual(self.post.call_count, 1)

    def test_my_pending_review_turns_auto_publish_into_a_draft(self):
        self.cfg['notify'] = {'enabled': False}
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        self.stack.enter_context(mock.patch.object(
            github, 'pending_review', return_value={'id': 7, 'html_url': 'https://x/review-7'}))
        comment = self.stack.enter_context(mock.patch.object(github, 'post_issue_comment'))
        result = self.process()
        self.assertFalse(result['posted'])
        self.assertIn('https://x/review-7', result['publishBlocked'])
        self.post.assert_not_called()
        comment.assert_not_called()
        self.assertTrue(Path(result['draftPayload']).exists(), 'PENDING 을 정리한 뒤 게시할 초안이 남아야 한다')

    def test_same_evidence_reuses_judgment_across_delivery_mode_change(self):
        self.process()
        self.assertEqual(self.judge.call_count, 1)
        self.cfg['post']['dryRun'] = True
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {}, force=True, rejudge=True)
        self.assertEqual(result['cache'], {'review': True, 'runtime': True, 'decision': True})
        self.assertEqual(self.judge.call_count, 1)
        self.review.assert_not_called()
        self.prepare.assert_not_called()
        self.assertFalse(result['posted'])

    def switch_mode_during_judgment(self, initial_dry_run, updated_dry_run):
        path = Path(self.temp.name) / 'custom-config.json'
        self.cfg['_config_path'] = str(path)
        self.cfg['post']['dryRun'] = initial_dry_run

        def write_mode(dry_run):
            path.write_text(json.dumps({'post': {'dryRun': dry_run}}), encoding='utf-8')

        write_mode(initial_dry_run)
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))

        def judge(*args, **kwargs):
            write_mode(updated_dry_run)
            return self.judge.return_value

        self.judge.side_effect = judge
        return self.process()

    def test_enabling_auto_post_during_review_posts_current_result(self):
        result = self.switch_mode_during_judgment(True, False)
        self.assertTrue(result['posted'])
        self.post.assert_called_once()

    def test_switching_to_draft_during_review_keeps_current_result(self):
        result = self.switch_mode_during_judgment(False, True)
        self.assertTrue(result['draft'])
        self.assertFalse(result['posted'])
        self.post.assert_not_called()

    def test_changes_only_mode_drafts_everything_but_request_changes(self):
        self.cfg['post']['autoPost'] = 'changes'
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        result = self.process()
        self.assertEqual(result['event'], 'APPROVE')
        self.assertFalse(result['posted'])
        self.assertTrue(result['draft'])
        self.post.assert_not_called()

    def test_changes_only_mode_posts_request_changes(self):
        self.cfg['post']['autoPost'] = 'changes'
        # 판정이 예상과 달라 초안으로 빠지더라도 실제 state/drafts 에 쓰지 않게 한다.
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        f = {'path': 'a.py', 'line': 1, 'severity': 'suggestion', 'title': 'bug', 'body': 'failure'}
        self.snapshot['payload']['findings'] = [f]
        checkpoints.save('o/r', 1, self.snapshot)
        self.judge.return_value = {'event': 'REQUEST_CHANGES', 'reason': 'broken', 'placements': {},
                                  'findingBodies': {0: 'failure'},
                                  'dispositions': {0: {'disposition': 'required', 'dispositionReason': 'confirmed data loss'}}}
        result = self.process()
        self.assertEqual(result['event'], 'REQUEST_CHANGES')
        self.assertTrue(result['posted'])
        self.assertEqual(self.post.call_count, 1)

    def test_post_mode_prefers_dry_run(self):
        self.assertEqual(config.post_mode({'post': {'dryRun': True, 'autoPost': 'changes'}}), 'draft')
        self.assertEqual(config.post_mode({'post': {'dryRun': False, 'autoPost': 'changes'}}), 'changes')
        self.assertEqual(config.post_mode({'post': {'dryRun': False}}), 'auto')
        self.assertEqual(config.post_mode({}), 'draft')

    def test_changed_runtime_reuses_code_review_but_executes_and_rejudges(self):
        self.cfg['review']['runtime']['model'] = 'other'
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        self.stack.enter_context(mock.patch.object(worktree, 'cleanup'))
        execution = self.stack.enter_context(mock.patch.object(runtime, 'collect', return_value=copy.deepcopy(GOOD)))
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {}, force=True, rejudge=True)
        self.assertTrue(result['cache']['review'])
        self.assertFalse(result['cache']['runtime'])
        self.assertFalse(result['cache']['decision'])
        self.assertEqual(execution.call_count, 1)
        self.assertIsNone(execution.call_args.kwargs['previous'])
        self.review.assert_not_called()

    def test_changed_runtime_keeps_required_checks_but_not_their_outcomes(self):
        roundtrip = {'id': 'roundtrip', 'name': 'migration roundtrip', 'command': 'alembic downgrade && alembic upgrade'}
        self.snapshot['payload']['runtime'] = dict(
            copy.deepcopy(GOOD), plan={'tests': [roundtrip], 'scenarios': ['publish']}, requirements=[roundtrip],
            tests=[dict(roundtrip, status='failed', output='downgrade blocked', failureKind='test')])
        checkpoints.save('o/r', 1, self.snapshot)
        self.cfg['review']['runtime']['model'] = 'other'
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        self.stack.enter_context(mock.patch.object(worktree, 'cleanup'))
        execution = self.stack.enter_context(mock.patch.object(runtime, 'collect', return_value=copy.deepcopy(GOOD)))
        self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {}, force=True, rejudge=True)
        previous = execution.call_args.kwargs['previous']
        self.assertEqual([t['id'] for t in previous['requirements']], ['roundtrip'])
        self.assertEqual(previous['plan'], {'scenarios': ['publish']})
        self.assertNotIn('tests', previous)  # Old bot code's outcomes are not evidence.
        # A narrower new plan cannot drop the required check.
        plan = {'tests': [{'name': 'heads', 'command': 'alembic heads'}], 'scenarios': [], 'testsApplicable': True}
        planned, _ = validation.preserve(plan, previous)
        self.assertIn('alembic downgrade && alembic upgrade', [t['command'] for t in planned['tests']])

    def test_replay_rejects_cross_revision_plan_and_same_head_followup(self):
        prior_input = runpy.run_path(str(BOT.parent / 'scripts/pro-replay.py'))['_prior_input']
        source = Path(self.temp.name, 'source.json')
        record = dict(self.snapshot, repo='o/r', number=1)
        record['payload']['runtime']['plan'] = dict(testsApplicable=True, visualApplicable=False,
            setup='build harness', tests=[dict(name='unit', command='pytest')], scenarios=[],
            start='', browser='', limitations=[])
        source.write_text(json.dumps(record))
        data = dict(meta=self.meta, repo='o/r', number=1, account='me', obligations=None,
                    files=[FILE], ci=record['ci'])
        restored = prior_input(data, plan_from=source)['payload']['runtime']
        self.assertEqual(restored['replayPlan']['setup'], 'build harness')
        self.assertNotIn('tests', restored)
        self.assertNotIn('status', restored)
        with self.assertRaises(ValueError):
            prior_input(data, previous_run=source)
        changed = dict(data, meta=dict(self.meta, headRefOid='new'))
        with self.assertRaises(ValueError):
            prior_input(changed, plan_from=source)
        with self.assertRaises(ValueError):
            prior_input(dict(changed, number=2), previous_run=source)
        self.assertEqual(prior_input(changed, previous_run=source)['identity']['head'], 'head')

    def test_required_checks_survive_even_when_no_evidence_is_reusable(self):
        roundtrip = {'id': 'roundtrip', 'name': 'migration roundtrip', 'command': 'alembic downgrade && alembic upgrade'}
        self.snapshot['payload']['runtime'] = dict(copy.deepcopy(GOOD), requirements=[roundtrip])
        checkpoints.save('o/r', 1, self.snapshot)
        # A review-bot edit changes both keys, so load() gives nothing to reuse.
        changed = dict(self.snapshot['identity'], review='new', runtime='new')
        self.assertIsNone(checkpoints.load('o/r', 1, changed))
        self.assertEqual([t['id'] for t in checkpoints.obligations('o/r', 1, changed)['requirements']], ['roundtrip'])
        for field in ('head', 'base', 'account'):
            self.assertIsNone(checkpoints.obligations('o/r', 1, dict(changed, **{field: 'other'})))

    def test_unchanged_pending_ci_does_not_spend_on_judge_or_post(self):
        self.meta['statusCheckRollup'] = [{'name': 'unit', 'status': 'QUEUED'}]
        self.snapshot['ci'] = github.ci_evidence(self.meta)
        checkpoints.save('o/r', 1, self.snapshot)
        self.assertIn('skipped', self.process())
        self.judge.assert_not_called()
        self.post.assert_not_called()

    def test_changed_pending_ci_stays_internal_until_deadline(self):
        self.meta['statusCheckRollup'] = [{'name': 'unit', 'status': 'IN_PROGRESS'}]
        result = self.process()
        self.assertTrue(result['pending'])
        self.post.assert_not_called()
        saved = checkpoints.load('o/r', 1)
        saved['waitingSince'] = time.time() - 86401
        checkpoints.save('o/r', 1, saved)
        result = self.process()
        self.assertEqual(result['event'], 'COMMENT')
        self.assertEqual(self.post.call_count, 1)

    def test_changed_head_or_base_never_uses_old_approval(self):
        for field in ('headRefOid', 'baseRefOid'):
            old = self.meta[field]
            self.meta[field] = 'changed'
            self.assertIn('skipped', self.process())
            self.meta[field] = old
        self.post.assert_not_called()
        self.judge.assert_not_called()

    def test_closed_pr_stops_monitoring(self):
        self.meta['state'] = 'MERGED'
        self.assertIn('skipped', self.process())
        self.assertEqual(checkpoints.watching(self.cfg), [])
        self.post.assert_not_called()

    def test_remaining_required_finding_survives_green_ci(self):
        f = {'path': 'a.py', 'line': 1, 'severity': 'suggestion', 'title': 'bug', 'body': 'failure'}
        self.snapshot['payload']['findings'] = [f]
        checkpoints.save('o/r', 1, self.snapshot)
        self.judge.return_value = {'event': 'APPROVE', 'reason': 'green', 'placements': {},
                                  'findingBodies': {0: 'failure'},
                                  'dispositions': {0: {'disposition': 'required', 'dispositionReason': 'confirmed data loss'}}}
        result = self.process()
        self.assertEqual(result['event'], 'REQUEST_CHANGES')
        self.assertIn('수정', self.post.call_args.args[3])

    def test_fresh_review_waits_then_reuses_all_code_and_test_evidence(self):
        self.meta['statusCheckRollup'] = [{'name': 'unit', 'status': 'QUEUED'}]
        self.review.side_effect = None
        self.review.return_value = {'findings': [], 'summary': 'traced callers', 'errors': [], '_meta': {'cost_usd': 1}}
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        for target, name, value in [(worktree, 'complete_patches', [FILE]),
                                    (worktree, 'file_history', {}),
                                    (github, 'file_review_comments', {})]:
            self.stack.enter_context(mock.patch.object(target, name, return_value=value))
        self.stack.enter_context(mock.patch.object(worktree, 'cleanup'))
        self.stack.enter_context(mock.patch.object(self.bot['janitor'], 'drop_session'))
        execution = self.stack.enter_context(mock.patch.object(runtime, 'collect', return_value=copy.deepcopy(GOOD)))
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {}, force=True)
        self.assertTrue(result['pending'])
        self.post.assert_not_called()
        self.meta['statusCheckRollup'] = [{'name': 'unit', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]
        self.assertEqual(self.process()['event'], 'APPROVE')
        self.assertEqual(self.review.call_count, 1)
        self.assertEqual(execution.call_count, 1)
        self.assertEqual(self.prepare.call_count, 1)

    def test_dry_run_rejudge_never_posts(self):
        self.cfg['post']['dryRun'] = True
        self.snapshot['identity'] = checkpoints.identity(self.meta, self.cfg, 'me')
        checkpoints.save('o/r', 1, self.snapshot)
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        self.assertFalse(self.process()['posted'])
        self.post.assert_not_called()

    def test_draft_records_who_requested_the_review(self):
        self.cfg['post']['dryRun'] = True
        self.snapshot['identity'] = checkpoints.identity(self.meta, self.cfg, 'me')
        checkpoints.save('o/r', 1, self.snapshot)
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        self.stack.enter_context(mock.patch.object(github, 'review_requester', return_value='alice'))
        self.process()
        draft = json.loads(Path(store.draft_payload_path('o/r', 1)).read_text())
        self.assertEqual(draft['requestedBy'], 'alice')
        self.assertEqual(draft['author'], 'author')

    def test_exhausted_reviewer_errors_are_not_retried_on_every_ci_change(self):
        self.snapshot['payload'].update(errors=['security: failed'], _meta={'agents': {'security': {'error': 'failed'}}})
        checkpoints.save('o/r', 1, self.snapshot)
        result = self.process()
        self.assertEqual(result['event'], 'COMMENT')
        self.review.assert_not_called()
        self.prepare.assert_not_called()


class ReviewerRecoveryTests(unittest.TestCase):
    def test_only_failed_role_is_retried_and_success_is_reusable(self):
        calls = []
        def run(prompt, cwd, model, turns, timeout, tag, **kwargs):
            calls.append(tag)
            if tag.endswith('security') and calls.count(tag) == 1:
                raise reviewer.ReviewError('parse error', cost=1)
            return {'summary': 'traced', 'findings': [], '_meta': {'cost_usd': 2}}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(reviewer, 'build_prompt', return_value='prompt'), \
                mock.patch.object(reviewer, '_run', side_effect=run):
            first = reviewer.review(META, [FILE], ['code', 'security'], tmp)
            self.assertEqual(calls.count('batch-001-code'), 1)
            self.assertEqual(calls.count('batch-001-security'), 2)
            self.assertEqual(first['_meta']['cost_usd'], 5)
            calls.clear()
            second = reviewer.review(META, [FILE], ['code', 'security'], tmp,
                                     previous_tasks=first['_tasks'])
            self.assertEqual(calls, [])
            self.assertEqual(second['_meta']['cost_usd'], 0)
            self.assertTrue(second['coverage']['complete'])


if __name__ == '__main__':
    unittest.main()


class FollowUpTests(unittest.TestCase):
    """#9864: what is still missing is acted on while the worktree and a container can
    still be had, not written into the draft after both are gone."""

    E2E = 'cd web && pnpm exec playwright test --config mock.config.ts menu.spec.ts'
    PLAN = {'testsApplicable': True, 'visualApplicable': False, 'setup': '',
            'tests': [{'name': 'unit', 'command': 'cd api && uv run pytest tests'},
                      {'name': 'e2e', 'command': E2E, 'scopeReason': '메뉴 순서'}],
            'start': '', 'browser': '', 'scenarios': [], 'limitations': []}

    def collect(self, report_readable=True):
        def run(container, spec, cfg):
            if 'pytest' in spec['command']:
                return dict(spec, status='passed', exitCode=0)
            if not spec.get('report'):
                return dict(spec, status='failed', exitCode=1, output='Error: feedback bar not found')
            if not report_readable:
                return dict(spec, status='failed', exitCode=1, reportError='no such file')
            return dict(spec, status='failed', exitCode=1, cases=[
                {'id': 'menu.spec.ts::new chat', 'status': 'passed'},
                {'id': 'menu.spec.ts::pro mode', 'status': 'failed', 'failure': 'x', 'message': 'feedback bar'}])

        def baseline(meta, plan, evidence, cwd, cfg, env, status):
            for test in evidence['tests']:
                if test['status'] == 'failed' and not test.get('baselineAttempted') and not test.get('reportError'):
                    test['baselineAttempted'] = True
                    for case in test.get('cases', []):
                        if case['status'] == 'failed':
                            case['status'] = 'baseline'
                    test['status'] = 'baseline'

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(reviewer, 'STATE_DIR', tmp), \
                mock.patch.object(runtime, '_plan', return_value=copy.deepcopy(self.PLAN)) as plan, \
                mock.patch.object(runtime, '_provision', return_value={}), \
                mock.patch.object(runtime.Container, 'close'), \
                mock.patch.object(runtime, '_baseline', side_effect=baseline), \
                mock.patch.object(runtime, '_test', side_effect=run) as test:
            result = runtime.collect(META, [], tmp, {})
        runtime._LIVE_CONTAINERS.clear()
        return result, plan, test

    def test_required_baseline_without_report_is_rerun_per_case_and_no_longer_blocks(self):
        result, plan, test = self.collect()
        self.assertEqual(plan.call_count, 1)  # The follow-up reruns the accepted plan; it does not replan.
        commands = [call.args[1]['command'] for call in test.call_args_list]
        self.assertEqual(len(commands), 3)  # unit, e2e, e2e with a report: unit is reused.
        self.assertIn('--reporter=list,junit', commands[2])
        self.assertIn('PLAYWRIGHT_JUNIT_OUTPUT_NAME=/work/results/followup-', commands[2])
        self.assertTrue(commands[2].endswith(self.E2E + ' --reporter=list,junit'))
        self.assertEqual(result['followUps'][0]['adopted'], True)
        self.assertEqual([a.get('followUp') for a in result['attempts']], [None, 'junit-report'])
        e2e = next(t for t in result['tests'] if t['name'] == 'e2e')
        self.assertEqual((e2e['status'], e2e['required'], e2e['scopeReason']), ('baseline', True, '메뉴 순서'))
        self.assertEqual(runtime.approval_block(result), '')

    def test_follow_up_that_cannot_read_its_report_keeps_the_first_evidence(self):
        result, _, test = self.collect(report_readable=False)
        self.assertEqual(test.call_count, 3)
        self.assertEqual(result['followUps'][0]['adopted'], False)
        self.assertIn('no such file', result['followUps'][0]['reason'])
        e2e = next(t for t in result['tests'] if t['name'] == 'e2e')
        self.assertEqual((e2e['status'], e2e['command']), ('baseline', self.E2E))
        self.assertIn('실행했으나 base 에서도 같은 명령이 실패', runtime.approval_block(result))

    def test_report_is_added_only_where_the_runner_takes_the_flags(self):
        added = runtime.with_report({'id': 'test-1', 'command': 'cd a && NODE_OPTIONS=x pnpm exec vitest run src/a.test.ts'})
        self.assertEqual(added['report'], 'results/followup-test-1.xml')
        self.assertTrue(added['command'].endswith('--reporter=default --reporter=junit --outputFile.junit=/work/results/followup-test-1.xml'))
        self.assertTrue(runtime.with_report({'id': 't', 'command': 'python -m pytest tests'})['command'].endswith(
            ' --junitxml=/work/results/followup-t.xml'))
        for command in ('pnpm type-check', 'pnpm test', 'pytest tests | tee log', 'pytest tests; true',
                        'pytest tests --junitxml=/work/results/a.xml', 'pytest tests && echo done',
                        'pnpm exec playwright test --reporter=line'):
            with self.subTest(command=command):
                self.assertIsNone(runtime.with_report({'id': 't', 'command': command}))
        self.assertIsNone(runtime.with_report({'id': 't', 'command': 'pytest tests', 'report': 'results/a.xml'}))

    def test_no_follow_up_when_something_else_blocks_or_the_command_is_optional(self):
        e2e = {'id': 'test-1', 'name': 'e2e', 'command': self.E2E, 'status': 'baseline', 'required': True}
        evidence = dict(GOOD, plan=self.PLAN, tests=GOOD['tests'] + [e2e])
        self.assertEqual(runtime.report_gaps(evidence), [e2e])
        self.assertEqual(runtime.report_gaps(dict(evidence, tests=evidence['tests'] + [
            {'id': 'test-2', 'name': 'broken', 'command': 'pytest x', 'status': 'failed', 'required': True}])), [])
        self.assertEqual(runtime.report_gaps(dict(evidence, tests=GOOD['tests'] + [dict(e2e, required=False)])), [])
        self.assertEqual(runtime.report_gaps(dict(evidence, limitations=['setup failed'])), [])
        with mock.patch.object(runtime, '_collect_once', return_value=evidence) as once:
            runtime.collect(META, [], '/tmp', {'reportFollowUp': False})
        self.assertEqual(once.call_count, 1)

    def test_failed_reviews_are_rerun_once_and_successful_ones_reused(self):
        retry = runpy.run_path(str(BOT))['_retry_failed_reviews']
        first = {'_tasks': {'batch-001-a': {'findings': []}}, 'errors': ['batch-001-b: JSON 없음'],
                 '_meta': {'cost_usd': 2, 'agents': {'batch-001-a': {'findings': 0, 'cost_usd': 1.5},
                                                      'batch-001-b': {'error': 'JSON 없음', 'cost_usd': 0.5}}}}
        again = {'_tasks': {'batch-001-a': {'findings': [], '_meta': {'reused': True}}, 'batch-001-b': {'findings': []}},
                 'errors': [], '_meta': {'cost_usd': 0.7, 'agents': {'batch-001-a': {'findings': 0, 'cost_usd': 0},
                                                                     'batch-001-b': {'findings': 1, 'cost_usd': 0.7}}}}
        run = mock.Mock(return_value=again)
        payload, record = retry(first, run)
        run.assert_called_once_with(first['_tasks'])
        self.assertEqual((record['tasks'], record['recovered']), (['batch-001-b'], ['batch-001-b']))
        self.assertEqual(payload['_meta']['cost_usd'], 2.7)
        self.assertEqual(payload['_meta']['agents']['batch-001-a']['cost_usd'], 1.5)
        # Nothing failed: nothing is rerun.
        run = mock.Mock()
        self.assertEqual(retry(again, run), (None, None))
        run.assert_not_called()
        # Still failing, or the rerun itself failing, keeps the first result and its cost is counted.
        still = dict(again, _meta={'cost_usd': 0.4, 'agents': {'batch-001-b': {'error': 'JSON 없음'}}})
        payload, record = retry(first, mock.Mock(return_value=still))
        self.assertEqual((payload, record['recovered'], record['cost_usd']), (None, [], 0.4))
        payload, record = retry(first, mock.Mock(side_effect=reviewer.ReviewError('boom', cost=0.2)))
        self.assertEqual((payload, record['recovered'], record['cost_usd']), (None, [], 0.2))

    def test_only_findings_whose_verification_failed_are_verified_again(self):
        retry = runpy.run_path(str(BOT))['_retry_failed_verifications']
        ok = {'title': 'ok', '_verify': {'verdict': 'TRUE_POSITIVE'}}
        lost = {'title': 'lost', '_verify': {'error': '시간 초과'}}
        gone = {'title': 'gone', '_verify': {'error': '시간 초과'}}
        stuck = {'title': 'stuck', '_verify': {'error': '시간 초과'}}

        def run(pending):
            self.assertEqual([f['title'] for f in pending], ['lost', 'gone', 'stuck'])
            return ([dict(pending[0], _verify={'verdict': 'TRUE_POSITIVE'}), dict(pending[2], _verify={'error': '또 실패'})],
                    [dict(pending[1], _verify={'verdict': 'FALSE_POSITIVE'})], 0.3)
        kept, rejected, record = retry([lost, ok, gone, stuck], run)
        self.assertEqual([(f['title'], f['_verify'].get('verdict')) for f in kept],
                         [('lost', 'TRUE_POSITIVE'), ('ok', 'TRUE_POSITIVE'), ('stuck', None)])
        self.assertEqual([f['title'] for f in rejected], ['gone'])
        self.assertNotIn('_retry', kept[0])
        self.assertEqual((record['findings'], record['resolved'], record['refuted'], record['cost_usd']), (3, 2, 1, 0.3))
        self.assertEqual(retry([ok], mock.Mock()), ([ok], [], None))
        kept, rejected, record = retry([lost], mock.Mock(side_effect=reviewer.ReviewError('boom')))
        self.assertEqual((kept, rejected, record['resolved']), ([lost], [], 0))
