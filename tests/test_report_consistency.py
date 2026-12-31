"""Final reports use the last execution evidence, not stale reviewer prose."""
import copy
import json
import unittest
from unittest import mock

import test_approval_policy as approval
from lib import checkpoints, reviewer, store, usage


class FinalTextTests(unittest.TestCase):
    def test_the_judge_can_correct_a_stale_body_using_the_recorded_execution(self):
        original = {'body': '코드 추적만 했으며 실행하지 않았습니다. 서버는 409를 줍니다.',
                    '_verify': {'reason': '실제 거절은 HTTP 400이며 사용자 생성 그룹이 후보에 남습니다.'},
                    'path': 'a.py', 'line': 1, 'severity': 'suggestion', 'title': '차단'}
        updated = '모의 API 브라우저에서 HTTP 400 이후 이전 검토가 막혔습니다. 실제 서버 통합은 미검증입니다.'
        out = {'event': 'REQUEST_CHANGES', 'reason': '현재 결함', 'findings': [
            {'id': 0, 'placement': 'inline', 'finalBody': updated,
             'citations': [{'source': 'verification', 'quote': '실제 거절은 HTTP 400이며'}]}]}
        with mock.patch.object(reviewer, '_run', return_value=out):
            result = reviewer.judge(approval.META, {'runtime': copy.deepcopy(approval.GOOD)},
                                    [original], ['REQUEST_CHANGES'])
        self.assertEqual(result['findingBodies'], {0: updated})
        self.assertIn('409', original['body'])     # the evidence itself is immutable

    def test_invented_citations_and_duplicate_or_unknown_ids_cannot_reach_public_text(self):
        finding = {'body': '충분히 긴 원래 관찰 근거입니다.'}
        good = {'id': 0, 'finalBody': '최종 본문',
                'citations': [{'source': 'finding', 'quote': finding['body']}]}
        variants = [[dict(good, citations=[])], [dict(good, id=1)], [good, good],
                    [dict(good, citations=[{'source': 'execution', 'quote': '없는 실행 근거입니다.'}])],
                    [dict(good, finalBody='')]]
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(reviewer.ReviewError):
                reviewer._final_finding_bodies(rows, [finding], '')


class FinalProcessTests(unittest.TestCase):
    setUp = approval.RejudgeTests.setUp
    process = approval.RejudgeTests.process

    def prepare_finding(self, bodies):
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        self.cfg['post']['dryRun'] = True
        self.snapshot['payload']['findings'] = [
            {'path': 'a.py', 'line': 1, 'severity': 'suggestion', 'title': '차단',
             'body': '실행하지 않았습니다. 409입니다.'}]
        checkpoints.save('o/r', 1, self.snapshot)
        self.judge.return_value = {'event': 'REQUEST_CHANGES', 'reason': '차단 확인',
                                  'placements': {}, 'findingBodies': bodies,
                                  'dispositions': {0: {'disposition': 'required', 'dispositionReason': '실제 차단'}}}

    def test_draft_and_inline_both_use_the_last_evidence_cited_body(self):
        text = '모의 API에서 HTTP 400으로 재현했습니다. 서버 통합은 미검증입니다.'
        self.prepare_finding({0: text})
        result = self.process()
        self.assertTrue(result['draft'])
        draft = json.loads(open(store.draft_payload_path('o/r', 1)).read())
        inline = draft['comments'][0]['body']
        self.assertIn(text, inline)
        self.assertNotIn('409', inline)
        self.assertNotIn('실행하지 않았습니다', inline)
        self.post.assert_not_called()

    def test_missing_final_text_blocks_publication_instead_of_using_the_stale_body(self):
        self.prepare_finding({})
        with self.assertRaisesRegex(reviewer.ReviewError, '최종 지적 문구'):
            self.process()
        self.post.assert_not_called()
        self.assertEqual(store.pending_drafts(), [])

    def test_provider_wait_is_distinct_from_budget_and_preserves_reset_metadata(self):
        with mock.patch.dict(self.bot['process_pr'].__globals__, {
            '_process_pr': mock.Mock(side_effect=usage.RateLimited('공급자 한도', retry_at=2000))
        }):
            result = self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {})
        reason = result['decision']['reasons'][0]
        self.assertEqual(reason['code'], 'PROVIDER_RATE_LIMIT')
        self.assertEqual(reason['retryAt'], 2000)
        self.assertTrue(result['pending'])
        self.assertFalse(result['posted'])
        self.post.assert_not_called()
