"""보류한 PR 은 틱만 건너뛰고, 같은 저장소의 다른 PR 은 그대로 본다."""
import copy
from pathlib import Path
import runpy
import unittest
from unittest import mock

from lib import config

BOT = Path(__file__).resolve().parents[1] / 'review-bot'


class HoldTests(unittest.TestCase):
    def test_tick_skips_only_the_held_pr(self):
        self.assertEqual(self.drive([1]), [2])

    def test_tick_does_not_start_another_pr_after_closing_time(self):
        self.assertEqual(self.drive([], close_after_first=True), [1])

    def drive(self, held, close_after_first=False):
        bot = runpy.run_path(str(BOT))
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['repos'] = {'o/r': {'enabled': True, 'hold': held}}
        cfg['notify']['enabled'] = False
        prs = [{'repo': 'o/r', 'number': n, 'title': 't'} for n in (1, 2)]
        seen = []

        def process(pr, *_, **__):
            seen.append(pr['number'])
            return {'skipped': 'x'}
        g = bot['_tick'].__globals__
        with mock.patch.dict(g, {'_gc': lambda *_: None, '_log': lambda *_: None, 'process_pr': process,
                                 '_hours_wait': lambda _: 'outside' if close_after_first and seen else '',
                                 '_connect_repomind': lambda _: (None, None), '_drain_queue': lambda *_: [],
                                 '_announce_skip': lambda *_: None}), \
                mock.patch.object(g['drafts_mod'], 'reconcile', return_value=[]), \
                mock.patch.object(g['gh'], 'whoami', return_value='me'), \
                mock.patch.object(g['gh'], 'review_requests', return_value=prs), \
                mock.patch.object(g['gh'], 'sent_review_requests', return_value=([], [])), \
                mock.patch.object(g['replies'], 'check'), mock.patch.object(g['insights'], 'refresh'), \
                mock.patch.object(g['selection'], 'refresh'), mock.patch.object(g['updates'], 'pending', return_value=False), \
                mock.patch.object(g['checkpoints'], 'watching', return_value=[]), \
                mock.patch.object(g['outcomes_mod'], 'refresh', return_value={}), \
                mock.patch.object(g['store'], 'pr_lock', return_value=mock.MagicMock(
                    __enter__=lambda _: True, __exit__=lambda *_: False)):
            self.assertEqual(bot['_tick'](cfg), 0)
        if held:
            self.assertIn('보류', bot['hold_reason'](cfg, prs[0]))
        self.assertIsNone(bot['hold_reason'](cfg, prs[1]))
        return seen
