"""Reassessment keeps completed analysis; it never silently starts a full review."""
import copy
import json
import unittest
from unittest import mock

import test_approval_policy as approval
from lib import checkpoints, github, reviewer, runtime, store, worktree


class EvidenceRefreshProcessTests(unittest.TestCase):
    setUp = approval.RejudgeTests.setUp

    def completed(self):
        self.cfg['post']['dryRun'] = True
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        self.snapshot['payload']['coverage'] = {
            'files': 1, 'planned': 1, 'completed': 1,
            'integrationPlanned': 0, 'integrationCompleted': 0, 'complete': True, 'unavailable': []}
        self.snapshot['payload']['_meta'] = {'cost_usd': 999}
        # Simulate an implementation/reporting policy change after the old analysis.
        self.snapshot['identity'].update(review='old-review-code', runtime='old-runtime-code', decision='old-judge-code')
        checkpoints.save('o/r', 1, self.snapshot)
        self.prepare.side_effect = None
        self.prepare.return_value = (self.temp.name, 'head', self.temp.name, 'ref')
        self.stack.enter_context(mock.patch.object(worktree, 'complete_patches', return_value=[approval.FILE]))
        self.stack.enter_context(mock.patch.object(worktree, 'cleanup', return_value=[]))
        self.stack.enter_context(mock.patch.object(self.bot['impact'], 'discover', return_value=[]))
        self.stack.enter_context(mock.patch.object(self.bot['impact'], 'additions', return_value=[]))
        self.refresh = self.stack.enter_context(mock.patch.object(runtime, 'refresh_evidence',
            return_value=(copy.deepcopy(approval.GOOD), False)))
        self.execution = self.stack.enter_context(mock.patch.object(runtime, 'collect',
            return_value=dict(copy.deepcopy(approval.GOOD), cost_usd=2)))
        self.verifier = self.stack.enter_context(mock.patch.object(reviewer, 'verify'))
        self.judge.return_value = {'event': 'APPROVE', 'reason': '最新 근거로 판정', 'placements': {}, 'cost_usd': 0.5}

    def reassess(self):
        return self.bot['process_pr']({'repo': 'o/r', 'number': 1, '_freshDecision': True},
                                      self.cfg, {}, force=True, rejudge=True)

    def test_policy_only_refresh_calls_only_the_judge_and_keeps_the_original_analysis(self):
        self.completed()
        result = self.reassess()
        self.review.assert_not_called()
        self.verifier.assert_not_called()
        self.execution.assert_not_called()
        self.judge.assert_called_once()
        self.assertEqual(result['cache'], {'review': True, 'runtime': True, 'decision': False})
        self.assertEqual(result['cost_usd'], 0.5)
        self.assertEqual(result['evidenceRefresh']['sourceReview'], 'old-review-code')
        saved = checkpoints.load('o/r', 1)
        self.assertEqual(saved['payload']['summary'], 'traced callers')
        self.assertEqual(saved['evidenceRefresh']['sourceReview'], 'old-review-code')
        self.post.assert_not_called()
        draft = json.loads(open(store.draft_payload_path('o/r', 1)).read())
        self.assertEqual(draft['event'], 'APPROVE')

    def test_required_execution_repairs_receive_all_old_evidence_but_no_new_code_review(self):
        self.completed()
        previous = dict(copy.deepcopy(approval.GOOD), tests=[
            {'id': 'good', 'name': 'passed', 'command': 'pytest good', 'status': 'passed'},
            {'id': 'bad', 'name': 'setup failed', 'command': 'pytest bad', 'status': 'failed',
             'failureKind': 'infrastructure', 'required': True}])
        self.refresh.return_value = (previous, True)
        result = self.reassess()
        self.execution.assert_called_once()
        self.assertEqual(self.execution.call_args.kwargs['previous'], previous)
        self.review.assert_not_called()
        self.verifier.assert_not_called()
        self.assertEqual(result['cost_usd'], 2.5)
        self.assertFalse(result['cache']['runtime'])
        self.post.assert_not_called()

    def test_recorded_only_preserves_validation_gaps_without_running_any_execution(self):
        self.completed()
        previous = dict(copy.deepcopy(approval.GOOD), tests=[
            {'id': 'types', 'name': 'type-check', 'command': 'pnpm type-check',
             'required': True, 'status': 'not_run', 'failureKind': 'infrastructure'}])
        self.refresh.return_value = (previous, True)
        result = self.bot['process_pr']({'repo': 'o/r', 'number': 1,
                                       '_freshDecision': True, '_recordedOnly': True},
                                      self.cfg, {}, force=True, rejudge=True)
        self.review.assert_not_called()
        self.verifier.assert_not_called()
        self.execution.assert_not_called()
        self.assertEqual(result['event'], 'COMMENT')
        self.assertTrue(result['evidenceRefresh']['executionRequired'])
        self.assertTrue(result['evidenceRefresh']['recordedOnly'])
        self.post.assert_not_called()

    def test_new_head_is_rejected_without_full_review_or_touching_the_existing_draft(self):
        self.completed()
        self.meta['headRefOid'] = 'new-head'
        result = self.reassess()
        self.assertIn('근거 갱신 불가', result['skipped'])
        self.prepare.assert_not_called()
        self.refresh.assert_not_called()
        self.review.assert_not_called()
        self.judge.assert_not_called()
        self.post.assert_not_called()

    def test_changed_review_criteria_is_rejected_without_fallback(self):
        self.completed()
        self.cfg['review']['model'] = 'different-model'
        result = self.reassess()
        self.assertIn('근거 갱신 불가', result['skipped'])
        self.prepare.assert_not_called()
        self.review.assert_not_called()
        self.execution.assert_not_called()
        self.judge.assert_not_called()

    def test_different_diff_cannot_be_refreshed_even_when_metadata_claims_same_head(self):
        self.completed()
        worktree.complete_patches.return_value = [dict(approval.FILE, patch='@@ -1 +1 @@\n-old\n+different')]
        with self.assertRaisesRegex(reviewer.ReviewError, 'diff가 다릅니다'):
            self.reassess()
        self.review.assert_not_called()
        self.refresh.assert_not_called()
        self.judge.assert_not_called()
        self.post.assert_not_called()

    def test_new_request_does_not_inherit_an_old_review_silently(self):
        self.completed()
        self.snapshot['requestedAt'] = 'old-request'
        checkpoints.save('o/r', 1, self.snapshot)
        github.last_review_request.return_value = {'at': 'new-request'}
        result = self.reassess()
        self.assertIn('리뷰 요청이 바뀌었습니다', result['skipped'])
        self.prepare.assert_not_called()
        self.review.assert_not_called()
        self.judge.assert_not_called()
