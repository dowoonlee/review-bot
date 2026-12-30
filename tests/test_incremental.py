"""새 커밋에서는 직전 리뷰 이후 diff 가 바뀐 파일만 다시 검토한다."""
import copy
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from lib import checkpoints, config, github, incremental, reviewer, runtime, store, worktree
import test_approval_policy

IDENTITY = {'head': 'old', 'base': 'b', 'account': 'me', 'criteria': 'c'}
DONE = {'completed': 3, 'planned': 3, 'integrationCompleted': 1, 'integrationPlanned': 1}


def item(name, line='x', **extra):
    return dict({'filename': name, 'status': 'modified', 'additions': 1, 'deletions': 0,
                 'sha': name + line, 'patch': '@@ -0,0 +1,1 @@\n+' + line}, **extra)


def finding(path, title='t'):
    return {'path': path, 'line': 1, 'severity': 'suggestion', 'title': title, 'body': 'b', 'agent': 'code',
            '_verify': {'verdict': 'TRUE_POSITIVE'}, '_vid': 3, '_fate': 'inline'}


def checkpoint(files, findings=(), **payload):
    return {'identity': dict(IDENTITY), 'files': files,
            'payload': dict({'summary': 'earlier', 'findings': list(findings), 'errors': [],
                             'coverage': dict(DONE), '_tasks': {'big': 1}}, **payload)}


class BasisTests(unittest.TestCase):
    now = dict(IDENTITY, head='new')

    def test_only_a_complete_review_under_the_same_criteria_is_continued(self):
        good = checkpoint([item('a')])
        self.assertEqual(incremental.basis(good, self.now)['identity']['head'], 'old')
        self.assertNotIn('_tasks', incremental.basis(good, self.now)['payload'])
        for key in ('base', 'account', 'criteria'):
            self.assertIsNone(incremental.basis(good, dict(self.now, **{key: 'other'})), key)
        for broken in ({'errors': ['batch-001-code: x']}, {'coverage': {}},
                       {'coverage': dict(DONE, completed=2)}, {'coverage': dict(DONE, integrationCompleted=0)}):
            self.assertIsNone(incremental.basis(checkpoint([item('a')], **broken), self.now), broken)
        legacy = checkpoint([item('a')])
        del legacy['identity']['criteria']
        self.assertIsNone(incremental.basis(legacy, self.now))
        self.assertIsNone(incremental.basis(None, self.now))

    def test_a_failed_review_leaves_the_last_complete_one_usable(self):
        failed = dict(checkpoint([item('b')], errors=['x']), basis=incremental.basis(checkpoint([item('a')]), self.now))
        self.assertEqual(incremental.basis(failed, self.now)['files'][0]['filename'], 'a')

    def test_changed_new_removed_and_binary_files_are_told_apart(self):
        before = [item('same'), item('edited'), item('gone'), item('bin', patch=None, sha='1')]
        after = [item('same'), item('edited', 'y'), item('new'), item('bin', patch=None, sha='2')]
        basis = incremental.basis(checkpoint(before, [finding(f['filename']) for f in before]), self.now)
        delta = incremental.delta(basis, after)
        self.assertEqual(delta['changed'], ['bin', 'edited', 'new'])
        self.assertEqual(delta['removed'], ['gone'])
        self.assertEqual([f['path'] for f in delta['findings']], ['same'])
        self.assertFalse([k for k in delta['findings'][0] if k.startswith('_')])

    def test_criteria_ignores_execution_settings_but_not_what_is_reviewed(self):
        meta = {'_repo': 'o/r', 'headRefOid': 'h', 'baseRefOid': 'b'}
        cfg = copy.deepcopy(config.DEFAULTS)
        first = checkpoints.identity(meta, cfg, 'me')['criteria']
        cfg['review'].update(workers=9, timeoutSec=1)
        self.assertEqual(checkpoints.identity(meta, cfg, 'me')['criteria'], first)
        for key, value in (('model', 'opus'), ('agents', ['security-reviewer']), ('excludeGlobs', ['z'])):
            changed = copy.deepcopy(cfg)
            changed['review'][key] = value
            self.assertNotEqual(checkpoints.identity(meta, changed, 'me')['criteria'], first, key)


class ReviewTests(unittest.TestCase):
    def review(self, before, after, findings=(), **kwargs):
        calls = {}

        def run(prompt, cwd, model, turns, timeout, tag, **_):
            material = {p: Path(p).read_text() for p in re.findall(r'`(/[^`]+\.(?:md|json))`', prompt)}
            calls[tag] = (prompt, '\n'.join(material.values()))
            return {'summary': tag, 'findings': []}
        basis = incremental.basis(checkpoint(before, findings), dict(IDENTITY, head='new'))
        with tempfile.TemporaryDirectory() as cwd, mock.patch.object(reviewer.agents_mod, 'role', return_value='role'), \
                mock.patch.object(reviewer, '_run', side_effect=run):
            result = reviewer.review({'_repo': 'o/r', '_number': 1}, after, ['code', 'security'], cwd,
                                     delta=incremental.delta(basis, after), **kwargs)
        return result, calls

    def test_only_changed_files_are_batched_and_integration_always_runs(self):
        before = [item('f%02d' % n) for n in range(60)]
        after = [item('f05', 'edited')] + [f for f in before if f['filename'] != 'f05']
        result, calls = self.review(before, after, [finding('f05', 'stale'), finding('f06', 'kept')])
        self.assertEqual(sorted(calls), ['batch-001-code', 'batch-001-security', 'integration-code'])
        self.assertIn('+edited', calls['batch-001-code'][0])
        self.assertNotIn('f06', calls['batch-001-code'][0])
        self.assertIn('kept', calls['integration-code'][1])       # 이어받은 지적을 읽을 수 있다
        self.assertIn('호출부', calls['integration-code'][0])
        self.assertEqual([f['title'] for f in result['findings']], ['kept'])
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(result['coverage']['files'], 60)
        self.assertIn('earlier', result['summary'])
        self.assertTrue(incremental.complete(result))
        json.dumps(result)

    def test_an_unchanged_binary_still_blocks_approval(self):
        before = [item('a'), item('bin', patch=None)]
        result, _ = self.review(before, [item('a', 'y'), item('bin', patch=None)])
        self.assertEqual([u['path'] for u in result['coverage']['unavailable']], ['bin'])
        self.assertFalse(result['coverage']['complete'])

    def test_a_commit_that_changes_no_diff_runs_integration_alone(self):
        result, calls = self.review([item('a')], [item('a')], [finding('a')])
        self.assertEqual(sorted(calls), ['integration-code'])
        self.assertEqual(len(result['findings']), 1)
        self.assertTrue(incremental.complete(result))


class ProcessTests(unittest.TestCase):
    """실제 process_pr 경로에서 언제 이어받는가."""
    setUp = test_approval_policy.RejudgeTests.setUp

    def drive(self, saved_head, full=False, errors=(), rejudge=False, **review_cfg):
        self.cfg['review'].update(review_cfg)
        self.cfg['review']['verify'] = {'enabled': False}
        self.cfg['post']['dryRun'] = True
        self.stack.enter_context(mock.patch.object(store, 'DRAFTS', self.temp.name))
        saved = dict(self.snapshot, identity=dict(checkpoints.identity(self.meta, self.cfg, 'me'), head=saved_head))
        saved['payload'] = dict(saved['payload'], coverage=dict(DONE))
        checkpoints.save('o/r', 1, saved)
        sha = self.meta['headRefOid']
        self.prepare.side_effect = None
        self.prepare.return_value = ('/wt', sha, '/base', 'ref')
        self.review.side_effect = None
        self.review.return_value = {'findings': [], 'summary': 's', 'errors': list(errors), 'coverage': dict(DONE),
                                    '_tasks': {}, '_meta': {'agents': {}}}
        for target, name, value in ((worktree, 'complete_patches', None), (worktree, 'file_history', {}),
                                    (worktree, 'cleanup', []), (github, 'file_review_comments', {}),
                                    (github, 'linked_issues', []), (runtime, 'collect', {'tests': []})):
            patch = mock.patch.object(target, name, return_value=value) if value is not None else \
                mock.patch.object(target, name, side_effect=lambda b, h, m, files, env=None: files)
            self.stack.enter_context(patch)
        self.stack.enter_context(mock.patch.object(self.bot['janitor'], 'drop_session'))
        self.bot['process_pr']({'repo': 'o/r', 'number': 1}, self.cfg, {}, force=True, full=full)
        return self.review.call_args.kwargs['delta']

    def test_a_new_commit_continues_from_the_last_review(self):
        self.assertEqual(self.drive('previous')['head'], 'previous')

    def test_the_same_commit_full_flag_and_setting_review_everything(self):
        self.assertIsNone(self.drive(self.meta['headRefOid']))

    def test_full_flag(self):
        self.assertIsNone(self.drive('previous', full=True))

    def test_setting_off(self):
        self.assertIsNone(self.drive('previous', incremental=False))

    def test_an_incomplete_result_keeps_the_basis_for_the_next_commit(self):
        self.drive('previous', errors=['batch-001-code: x'])
        saved = checkpoints.load('o/r', 1)
        self.assertEqual(saved['basis']['identity']['head'], 'previous')
        later = dict(saved['identity'], head='later')
        self.assertEqual(incremental.basis(saved, later)['identity']['head'], 'previous')
