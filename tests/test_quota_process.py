"""Provider refusal is persisted separately from real spending or unknown metering."""
import unittest
from unittest import mock

import test_approval_policy as approval
from lib import store, usage


class QuotaProcessTests(unittest.TestCase):
    setUp = approval.RejudgeTests.setUp

    def interrupt(self, action):
        def execute(*args, result, **kwargs):
            result.update(account='me', baseSha='base', sha='head', requestedAt='request')
            return action()
        with mock.patch.dict(self.bot['process_pr'].__globals__, {'_process_pr': execute}):
            return self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {})

    def test_true_budget_and_unknown_usage_have_different_persistent_reasons(self):
        def spent():
            usage.set_budget(100)
            usage.add({'usage': {'input_tokens': 100}})
            usage.check_budget()
        def unknown():
            usage.set_budget(100)
            usage.add(None)
        self.cfg['review']['profile'] = 'pro'
        for action, expected in ((spent, 'TOKEN_BUDGET'), (unknown, 'TOKEN_METERING_UNKNOWN')):
            with self.subTest(reason=expected):
                result = self.interrupt(action)
                reason = result['decision']['reasons'][0]
                self.assertEqual(reason['code'], expected)
                self.assertEqual(reason['meterVersion'], 2)
                state = {'o/r#1': dict(result, pending=True)}
                self.assertIsNotNone(store.budget_hold(state, 'o/r', 1, 'head', 'base', 'me', 'request', 100))
                self.post.assert_not_called()
