import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lib import checkpoints, config, extensions


class RefreshCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'checkpoint.json'
        patch = mock.patch.object(checkpoints, '_path', return_value=self.path)
        patch.start()
        self.addCleanup(patch.stop)
        self.identity = dict(head='head', base='base', account='me', criteria='reading-policy',
                             review='old-review-code', runtime='old-runtime-code', decision='old-decision-code')
        self.value = {
            'repo': 'o/r', 'number': 12, 'identity': self.identity,
            'files': [{'filename': 'module.py', 'patch': '+return result'}],
            'payload': {
                'summary': 'Completed analysis', 'errors': [],
                'coverage': dict(complete=True, planned=2, completed=2,
                                 integrationPlanned=1, integrationCompleted=1, unavailable=[]),
                'findings': [dict(path='module.py', line=1, severity='suggestion',
                                  title='Wrong result', body='This branch returns the wrong result.',
                                  _verify=dict(verdict='TRUE_POSITIVE', confidence=90,
                                               reason='The caller receives a wrong value.', impact='concrete'))],
                'runtime': {'status': 'complete', 'sha': 'head', 'tests': []},
            },
        }

    def refresh(self, value=None, expected=None):
        self.path.write_text(json.dumps(self.value if value is None else value))
        return checkpoints.refresh_review('o/r', 12, self.identity if expected is None else expected)

    def test_explicit_refresh_ignores_implementation_hashes_but_automatic_load_does_not(self):
        expected = dict(self.identity, review='new-review-code', runtime='new-runtime-code', decision='new-decision-code')
        refreshed = self.refresh(expected=expected)
        self.assertEqual(refreshed['_reuse'], dict(review=True, runtime=False, decision=False))
        self.assertEqual(refreshed['payload'], self.value['payload'])
        self.assertIsNone(checkpoints.load('o/r', 12, expected))
        refreshed['payload']['findings'][0]['body'] = 'changed in memory'
        self.assertEqual(checkpoints.refresh_review('o/r', 12, expected)['payload'], self.value['payload'])

    def test_pinned_revision_account_and_reading_criteria_are_required(self):
        for field in ('head', 'base', 'account', 'criteria'):
            for changed in ('different', '', None):
                with self.subTest(field=field, changed=changed):
                    self.assertIsNone(self.refresh(expected=dict(self.identity, **{field: changed})))
            saved = copy.deepcopy(self.value)
            saved['identity'].pop(field)
            with self.subTest(missing=field):
                self.assertIsNone(self.refresh(saved))
            saved['identity'][field] = ''
            with self.subTest(both_empty=field):
                self.assertIsNone(self.refresh(saved, dict(self.identity, **{field: ''})))

    def test_saved_review_provenance_is_required_without_hash_equality(self):
        for value in (None, '', ' ', 12):
            saved = copy.deepcopy(self.value)
            saved['identity']['review'] = value
            with self.subTest(review=value):
                self.assertIsNone(self.refresh(saved))
        saved = copy.deepcopy(self.value)
        saved['identity'].pop('review')
        self.assertIsNone(self.refresh(saved))
        saved['identity']['review'] = 'older-analysis-implementation'
        self.assertIsNotNone(self.refresh(saved))

    def test_verified_design_alternatives_use_the_canonical_severity_contract(self):
        saved = copy.deepcopy(self.value)
        saved['payload']['findings'][0].update(severity='altitude')
        saved['payload']['findings'][0]['_verify']['impact'] = 'maintainability'
        self.assertIsNotNone(self.refresh(saved))

    def test_current_snapshot_after_role_or_review_config_change_is_rejected(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['review']['agents'] = ['code-reviewer']
        meta = dict(_repo='o/r', headRefOid='head', baseRefOid='base')
        with mock.patch.object(checkpoints.agents, 'role', return_value='initial role'):
            snapshot = checkpoints.identity(meta, cfg, 'me')
            changed_cfg = copy.deepcopy(cfg)
            changed_cfg['review']['model'] = 'different-model'
            model_identity = checkpoints.identity(meta, changed_cfg, 'me')
        with mock.patch.object(checkpoints.agents, 'role', return_value='changed role'):
            role_identity = checkpoints.identity(meta, cfg, 'me')
        saved = dict(self.value, identity=snapshot)
        self.assertIsNotNone(self.refresh(saved, snapshot))
        self.assertIsNone(self.refresh(saved, model_identity))
        self.assertIsNone(self.refresh(saved, role_identity))

    def test_wrong_pr_missing_files_errors_and_partial_progress_are_rejected(self):
        for changes in ({'repo': 'other/repo'}, {'number': 13}, {'files': []},
                        {'files': [{}]}, {'stage': 'judge'}, {'stage': 'review'}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.refresh(dict(self.value, **changes)))
        saved = copy.deepcopy(self.value)
        saved['payload']['errors'] = ['reviewer failed']
        self.assertIsNone(self.refresh(saved))
        self.path.unlink()
        checkpoints.save_progress('o/r', 12, self.identity, 'now', 'judge', self.value['files'], self.value['payload'])
        self.assertIsNone(checkpoints.refresh_review('o/r', 12, self.identity))

    def test_completed_flag_never_overrides_task_or_integration_gaps(self):
        for field, changed in (('completed', 1), ('planned', 3), ('integrationCompleted', 0),
                               ('integrationPlanned', 2), ('planned', None), ('completed', True)):
            saved = copy.deepcopy(self.value)
            saved['payload']['coverage'][field] = changed
            with self.subTest(field=field, changed=changed):
                self.assertIsNone(self.refresh(saved))
        for field in ('planned', 'completed', 'integrationPlanned', 'integrationCompleted'):
            saved = copy.deepcopy(self.value)
            saved['payload']['coverage'].pop(field)
            with self.subTest(missing=field):
                self.assertIsNone(self.refresh(saved))
        saved = copy.deepcopy(self.value)
        saved['payload']['coverage']['complete'] = False
        self.assertIsNone(self.refresh(saved))

    def artifact_checkpoint(self):
        saved = copy.deepcopy(self.value)
        path = extensions.DOWNLOADS + extensions.ASSETS[0] + '.zip'
        check = dict(kind=extensions.PACKAGE, asset=extensions.ASSETS[0], paths=[path], needs='compare ZIP bytes')
        test = dict(extensions.spec(check), status='passed', source='local')
        saved['files'].append({'filename': path})
        saved['payload']['coverage'].update(complete=False, unavailable=[dict(path=path, reason='바이너리 diff')])
        saved['payload']['runtime'].update(requiredChecks=[check], tests=[test])
        saved['payload']['ci_evidence'] = {'sha': 'head'}
        return saved

    def test_binary_gap_requires_current_artifact_proof_and_complete_review_counts(self):
        saved = self.artifact_checkpoint()
        self.assertIsNotNone(self.refresh(saved))
        for field in ('completed', 'integrationCompleted'):
            incomplete = copy.deepcopy(saved)
            incomplete['payload']['coverage'][field] = 0
            with self.subTest(field=field):
                self.assertIsNone(self.refresh(incomplete))
        for changes in ({'status': 'failed'}, {'command': 'true'}, {'source': 'ci'}):
            invalid = copy.deepcopy(saved)
            invalid['payload']['runtime']['tests'][0].update(changes)
            with self.subTest(changes=changes):
                self.assertIsNone(self.refresh(invalid))
        invalid = copy.deepcopy(saved)
        invalid['payload']['coverage']['unavailable'].append(dict(path='unreviewed.py', reason='patch 없음'))
        self.assertIsNone(self.refresh(invalid))
        invalid = copy.deepcopy(saved)
        invalid['payload']['runtime']['tests'] = []
        path = invalid['payload']['coverage']['unavailable'][0]['path']
        invalid['payload']['artifactEvidence'] = {path: 'claimed-passing-test'}
        self.assertIsNone(self.refresh(invalid))

    def test_every_retained_finding_needs_well_formed_successful_verification(self):
        for changes in ({'verdict': 'FALSE_POSITIVE'}, {'error': 'timeout'}, {'impact': 'none'},
                        {'impact': None}, {'reason': ''}, {'confidence': '90'}, {'confidence': 101}):
            saved = copy.deepcopy(self.value)
            saved['payload']['findings'][0]['_verify'].update(changes)
            with self.subTest(changes=changes):
                self.assertIsNone(self.refresh(saved))
        for changes in ({'_verify': None}, {'path': ''}, {'body': None}, {'title': []},
                        {'severity': 'unknown'}, {'line': -1}):
            saved = copy.deepcopy(self.value)
            saved['payload']['findings'][0].update(changes)
            with self.subTest(changes=changes):
                self.assertIsNone(self.refresh(saved))
        saved = copy.deepcopy(self.value)
        saved['payload']['findings'] = []
        self.assertIsNotNone(self.refresh(saved))

    def test_missing_or_malformed_checkpoint_does_not_refresh(self):
        self.assertIsNone(checkpoints.refresh_review('o/r', 12, self.identity))
        for data in ('not json', '[]', '{"identity":[]}'):
            self.path.write_text(data)
            with self.subTest(data=data):
                self.assertIsNone(checkpoints.refresh_review('o/r', 12, self.identity))
