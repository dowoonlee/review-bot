"""current.json 의 sessions 는 지금 돌고 있는 claude 만 담는다."""
import concurrent.futures
import json
import tempfile
import threading
import unittest
from unittest import mock

from lib import reviewer, store


def envelope(stop_reason='end_turn', sid='s'):
    return json.dumps({'type': 'result', 'stop_reason': stop_reason, 'total_cost_usd': 0,
                       'result': '{"findings": []}', 'session_id': sid})


def run(tag='batch-001-code', tools='Read'):
    return reviewer._run_model('p', '/tmp', 'sonnet', 1, 10, tag, tools, 'findings', None)


class LiveSessionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(store.clear_current)
        store.set_current({'repo': 'o/r', 'number': 1})

    def sessions(self):
        return store.read_current()['sessions']

    def test_listed_under_the_id_given_to_claude_only_while_it_runs(self):
        seen = []

        def invoke(cmd, *_):
            seen.append((cmd[cmd.index('--session-id') + 1], self.sessions()))
            return envelope(), '', 0
        with mock.patch.object(reviewer, '_invoke', invoke):
            run()
        sid, during = seen[0]
        self.assertEqual(during, [{'id': sid, 'task': 'batch-001-code'}])
        self.assertEqual(self.sessions(), [])

    def test_failure_and_timeout_leave_nothing_behind(self):
        for effect in (reviewer.ReviewError('시간 초과'), [('', 'boom', 1)]):
            with mock.patch.object(reviewer, '_invoke', side_effect=effect):
                with self.assertRaises(reviewer.ReviewError):
                    run()
            self.assertEqual(self.sessions(), [])

    def test_the_resumed_finishing_turn_is_listed_too(self):
        during = []

        def invoke(cmd, *_):
            sid = cmd[cmd.index('--resume' if '--resume' in cmd else '--session-id') + 1]
            during.append([s['id'] for s in self.sessions()] == [sid])
            return (envelope('tool_use', sid), '', 1) if len(during) == 1 else (envelope(sid=sid), '', 0)
        with mock.patch.object(reviewer, '_invoke', invoke):
            run()
        self.assertEqual(during, [True, True])
        self.assertEqual(self.sessions(), [])

    def test_parallel_sessions_and_progress_do_not_overwrite_each_other(self):
        barrier = threading.Barrier(4)

        def work(i):
            for n in range(20):
                with store.live_session('%d-%d' % (i, n), 't'):
                    store.update_current(**{'p%d' % i: n})
            with store.live_session(str(i), 't'):
                barrier.wait(10)
                listed = {s['id'] for s in self.sessions()}
                barrier.wait(10)
                return listed
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            for listed in pool.map(work, range(4)):
                self.assertEqual(listed, {'0', '1', '2', '3'})
        current = store.read_current()
        self.assertEqual(current['sessions'], [])
        self.assertEqual([current['p%d' % i] for i in range(4)], [19] * 4)

    def test_another_process_does_not_touch_the_running_review(self):
        # 틱과 동시에 도는 게시 명령: 파일은 있지만 이 프로세스의 리뷰가 아니다.
        before = store.read_current()
        with mock.patch.object(store, '_CURRENT', None):
            with store.live_session('x', 'polish'):
                store.update_current(phase='x')
                self.assertEqual(store.read_current(), before)

    def test_a_new_tick_clears_what_a_killed_one_left(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(store, 'LOCK', d + '/tick.lock'):
            self.assertTrue(store.acquire_lock())
            self.addCleanup(store.release_lock)
            self.assertIsNone(store.read_current())
            store.release_lock()
