"""리뷰 요청과 토큰 사용량 장부."""
import json
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest import mock

from lib import reviewer, usage


def envelope(cost=0.5, tokens=(10, 20, 300, 40), **extra):
    names = ('inputTokens', 'outputTokens', 'cacheReadInputTokens', 'cacheCreationInputTokens')
    return dict({'type': 'result', 'stop_reason': 'end_turn', 'total_cost_usd': cost,
                 'result': '{"findings": []}', 'session_id': 's',
                 'modelUsage': {'sonnet': dict(zip(names, tokens))}}, **extra)


class UsageTests(unittest.TestCase):
    def tearDown(self):
        usage.finish()

    def reviews(self):
        return [r for r in usage.read() if r['kind'] == 'review']

    def test_subagent_models_are_summed_and_plain_usage_is_the_fallback(self):
        two = envelope()
        two['modelUsage']['haiku'] = {'inputTokens': 1, 'outputTokens': 2}
        self.assertEqual(usage.spent(two), {'input': 11, 'output': 22, 'cacheRead': 300,
                                            'cacheWrite': 40, 'cost_usd': 0.5})
        plain = {'usage': {'input_tokens': 3, 'output_tokens': 4, 'cache_read_input_tokens': 5}}
        self.assertEqual(usage.spent(plain)['cacheRead'], 5)
        self.assertEqual(usage.spent(None)['input'], 0)

    def test_a_request_is_counted_once_however_many_ticks_see_it(self):
        asked = {'at': '2026-12-01T00:00:00Z', 'by': 'alice'}
        for _ in range(3):
            usage.note_request('o/r', 1, asked, 'bob')
        usage.note_request('o/r', 1, {'at': '2026-12-02T00:00:00Z', 'by': 'alice'}, 'bob')
        usage.note_request('o/r', 2, None, 'bob')
        rows = usage.read()
        self.assertEqual([r['at'] for r in rows], ['2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z'])
        self.assertEqual(rows[0]['by'], 'alice')

    def test_tokens_of_one_review_land_on_its_requester(self):
        usage.begin('o/r', 1)
        usage.note_request('o/r', 1, {'at': '2026-12-01T00:00:00Z', 'by': 'alice'}, 'bob')
        usage.add(envelope())
        usage.add(envelope(cost=0.25))
        usage.finish()
        row, = self.reviews()
        self.assertEqual((row['by'], row['author'], row['calls']), ('alice', 'bob', 2))
        self.assertEqual((row['input'], row['output'], row['cacheRead'], row['cacheWrite']), (20, 40, 600, 80))
        self.assertEqual(row['cost_usd'], 0.75)
        self.assertTrue(row['at'].endswith('Z'))

    def test_an_unknown_requester_falls_back_to_the_author(self):
        usage.begin('o/r', 1)
        usage.note_request('o/r', 1, None, 'bob')
        usage.add(envelope())
        usage.finish()
        self.assertEqual(self.reviews()[0]['by'], 'bob')

    def test_a_pass_without_model_calls_and_calls_outside_a_review_leave_nothing(self):
        usage.add(envelope())
        usage.begin('o/r', 1)
        usage.finish()
        self.assertEqual(usage.read(), [])

    def test_a_cumulative_resume_adds_only_the_difference(self):
        usage.begin('o/r', 1)
        first = envelope(cost=1.0)
        usage.add(first)
        usage.add(envelope(cost=1.5, tokens=(15, 25, 400, 40)), resumed_from=first)
        usage.finish()
        row, = self.reviews()
        self.assertEqual((row['input'], row['output'], row['cacheRead'], row['cost_usd']), (15, 25, 400, 1.5))

    def test_an_incremental_resume_is_added_whole(self):
        usage.begin('o/r', 1)
        first = envelope(cost=1.0)
        usage.add(first)
        usage.add(envelope(cost=0.1, tokens=(1, 2, 3, 4)), resumed_from=first)
        usage.finish()
        row, = self.reviews()
        self.assertEqual((row['input'], row['cost_usd']), (11, 1.1))

    def test_every_model_call_of_the_reviewer_is_metered(self):
        usage.begin('o/r', 1)
        with mock.patch.object(reviewer, '_invoke', return_value=(json.dumps(envelope()), '', 0)):
            reviewer._run_model('p', '/tmp', 'sonnet', 1, 10, 'tag', '', 'findings', None)
        usage.finish()
        self.assertEqual(self.reviews()[0]['output'], 20)

    def test_concurrent_workers_settle_and_queued_reviews_cannot_start(self):
        usage.begin('o/r', 1, 'pro')
        usage.set_budget(370)
        admitted = threading.Barrier(2, timeout=5)
        def invoke(*args):
            admitted.wait()
            return json.dumps(envelope()), '', 0
        def run(tag):
            return reviewer._run('p', '/tmp', 'sonnet', 1, 10, tag)
        with mock.patch.object(reviewer, '_invoke', side_effect=invoke) as call:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(run, ['batch-001-code-reviewer', 'batch-001-security-reviewer']))
            for tag in ('batch-002-code-reviewer', 'integration-code-reviewer', 'verify-1', 'verdict'):
                with self.assertRaises(usage.BudgetExceeded) as denied:
                    run(tag)
                self.assertEqual((denied.exception.consumed, denied.exception.limit), (740, 370))
            self.assertEqual(call.call_count, 2)
        usage.finish()
        row, = self.reviews()
        self.assertEqual(row['tokenBudget'], 370)
        self.assertEqual(row['stages']['batch']['calls'], 2)
        self.assertEqual(row['reviewers']['security-reviewer']['cacheRead'], 300)
        usage.begin('o/r', 2, 'standard')
        usage.set_budget(1)
        usage.add(envelope())
        usage.check_budget()

    def test_resume_and_refusal_fallback_stop_at_exact_threshold(self):
        for stop in ('tool_use', 'refusal'):
            with self.subTest(stop=stop), mock.patch.object(reviewer, '_REFUSED', set()):
                usage.begin('o/r', 1, 'pro')
                usage.set_budget(370)
                out = json.dumps(envelope(stop_reason=stop))
                with mock.patch.object(reviewer, '_invoke', return_value=(out, '', 1)) as call:
                    with self.assertRaises(usage.BudgetExceeded) as denied:
                        reviewer._run('p', '/tmp', 'sonnet', 1, 10, 'batch-001-code-reviewer')
                    self.assertEqual(call.call_count, 1)
                    self.assertEqual(denied.exception.consumed, 370)
                usage.finish()

    def test_unmetered_result_or_timeout_cannot_be_retried_or_accepted(self):
        for effect in ([('{"result":"{\\"event\\":\\"APPROVE\\"}"}', '', 0)],
                       [('invalid', '', 1)], reviewer.ReviewError('timeout')):
            usage.begin('o/r', 1, 'pro')
            usage.set_budget(1000)
            usage.add(envelope())
            with mock.patch.object(reviewer, '_invoke', side_effect=effect) as call:
                for _ in range(2):
                    with self.assertRaises(usage.BudgetExceeded) as denied:
                        reviewer._run('p', '/tmp', 'sonnet', 1, 10, 'verdict', tools='', key='event')
                    self.assertTrue(denied.exception.unmetered)
                    self.assertEqual(denied.exception.consumed, 370)
                self.assertEqual(call.call_count, 1)
            usage.finish()
        self.assertEqual([row['stages']['verdict']['unmetered'] for row in self.reviews()], [True] * 3)

    def test_prune_drops_only_old_rows(self):
        usage.note_request('o/r', 1, {'at': '2020-01-01T00:00:00Z', 'by': 'a'}, 'b')
        usage.note_request('o/r', 2, {'at': '2999-01-01T00:00:00Z', 'by': 'a'}, 'b')
        self.assertEqual(usage.prune(100), 1)
        self.assertEqual([r['number'] for r in usage.read()], [2])
        self.assertEqual(usage.prune(100), 0)


class VerdictTests(unittest.TestCase):
    def verdicts(self):
        return [r for r in usage.read() if r['kind'] == 'verdict']

    def test_only_posted_reviews_count_and_go_to_the_requester(self):
        usage.note_request('o/r', 1, {'at': '2026-12-01T00:00:00Z', 'by': 'alice'}, 'bob')
        usage.note_verdict({'repo': 'o/r', 'number': 1, 'event': 'APPROVE', 'posted': False, 'draft': 'x'})
        usage.note_verdict({'repo': 'o/r', 'number': 1, 'event': 'PENDING', 'posted': True})
        usage.note_verdict({'repo': 'o/r', 'number': 1, 'event': 'APPROVE', 'posted': True})
        row, = self.verdicts()
        self.assertEqual((row['event'], row['by'], row['author']), ('APPROVE', 'alice', 'bob'))

    def test_backfill_adds_what_is_missing_once(self):
        usage.note_request('o/r', 1, {'at': '2026-12-01T00:00:00Z', 'by': 'alice'}, 'bob')
        history = {'author': 'bob',
                   'requests': [{'at': '2026-10-01T00:00:00Z', 'by': 'old'},
                                {'at': '2026-12-01T00:00:00Z', 'by': 'alice'},
                                {'at': '2026-12-03T00:00:00Z', 'by': ''}],
                   'reviews': [{'at': '2026-12-02T00:00:00Z', 'event': 'REQUEST_CHANGES'},
                               {'at': '2026-12-03T01:00:00Z', 'event': 'APPROVE'},
                               {'at': '2026-10-02T00:00:00Z', 'event': 'COMMENT'}]}
        since = '2026-11-04T00:00:00Z'
        self.assertEqual(usage.backfill('o/r', 1, history, since), (1, 2))
        self.assertEqual(usage.backfill('o/r', 1, history, since), (0, 0))
        self.assertEqual([(v['event'], v['by']) for v in self.verdicts()],
                         [('REQUEST_CHANGES', 'alice'), ('APPROVE', 'bob')])
        self.assertEqual(len([r for r in usage.read() if r['kind'] == 'request']), 2)

    def test_backfill_does_not_repeat_a_verdict_the_bot_already_wrote(self):
        usage.note_verdict({'repo': 'o/r', 'number': 1, 'event': 'APPROVE', 'posted': True})
        at = self.verdicts()[0]['at']
        history = {'author': 'bob', 'requests': [], 'reviews': [{'at': at, 'event': 'APPROVE'}]}
        self.assertEqual(usage.backfill('o/r', 1, history, '2000-01-01T00:00:00Z'), (0, 0))


class HistoryTests(unittest.TestCase):
    def test_only_my_requests_and_real_verdicts_are_read(self):
        from lib import github
        pr = {'author': {'login': 'bob'}, 'timelineItems': {'nodes': [
            {'createdAt': 'T1', 'actor': {'login': 'alice'}, 'requestedReviewer': {'login': 'Me'}},
            {'createdAt': 'T2', 'actor': {'login': 'alice'}, 'requestedReviewer': {'login': 'other'}}]},
            'reviews': {'nodes': [
                {'state': 'COMMENTED', 'submittedAt': 'T3', 'body': '', 'author': {'login': 'me'}},
                {'state': 'COMMENTED', 'submittedAt': 'T4', 'body': '요약', 'author': {'login': 'me'}},
                {'state': 'APPROVED', 'submittedAt': 'T5', 'body': '', 'author': {'login': 'me'}},
                {'state': 'APPROVED', 'submittedAt': 'T6', 'body': '', 'author': {'login': 'other'}},
                {'state': 'DISMISSED', 'submittedAt': 'T7', 'body': 'x', 'author': {'login': 'me'}}]}}
        with mock.patch.object(github, '_gh_json', return_value={'data': {'repository': {'pullRequest': pr}}}):
            history = github.review_history('o/r', 1, 'me')
        self.assertEqual(history['author'], 'bob')
        self.assertEqual(history['requests'], [{'at': 'T1', 'by': 'alice'}])
        self.assertEqual(history['reviews'], [{'at': 'T4', 'event': 'COMMENT'}, {'at': 'T5', 'event': 'APPROVE'}])
