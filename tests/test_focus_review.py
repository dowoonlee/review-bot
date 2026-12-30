from copy import deepcopy
import subprocess

import pytest

from lib import impact, rereview, reviewer


OPTS = {'profile': 'pro', 'agents': ['code-reviewer', 'security-reviewer', 'silent-failure-hunter']}


def changed(path, body):
    return dict(filename=path, status='added', patch='@@ -0,0 +1,2 @@\n+' + body.replace('\n', '\n+'),
                additions=2, deletions=0)


@pytest.fixture
def commit(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), '-c', 'core.hooksPath=/dev/null',
                                        '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                        '-c', 'commit.gpgSign=false', *args], text=True).strip()

    def commit():
        git('add', '-A')
        git('commit', '-qm', 'revision')
        return git('rev-parse', 'HEAD')

    git('init', '-q')
    return commit


@pytest.fixture
def history(tmp_path, commit):
    (tmp_path / 'checkout.py').write_text('from prices import invoice_total\nfee = invoice_total() + 5\n')
    base = commit()
    first = 'def invoice_total():\n    return 10'
    second = 'def invoice_total():\n    return {"amount": 10}'
    extra = {'view.py': 'def display():\n    return invoice_total()',
             'other.py': 'def welcome():\n    return "hello"',
             'login.py': 'def login():\n    check_permission()',
             'prior.py': 'def test_old():\n    return 7'}
    for name, body in extra.items():
        (tmp_path / name).write_text(body + '\n')
    (tmp_path / 'prices.py').write_text(first + '\n')
    before = commit()
    (tmp_path / 'prices.py').write_text(second + '\n')
    head = commit()
    files = [changed(k, v) for k, v in extra.items()]
    old = dict(base=base, head=before, account='reviewer', review='r', runtime='t', decision='d')
    previous = dict(identity=old, files=deepcopy(files) + [changed('prices.py', first)],
                    payload={'coverage': {'complete': True}, 'findings': [dict(path='prior.py', line=2,
                             title='prior issue', severity='suggestion', body='recheck this')]})
    return tmp_path, previous, dict(old, head=head), files + [changed('prices.py', second)], OPTS.copy()


def response():
    return dict(findings=[dict(path='prices.py', line=2, title='bad type', body='checkout.py:2')],
                reviewComplete=True,
                previousChecks=[dict(id=0, status='fixed', reason='checked prior.py:2')],
                impactChecks=[dict(source='prices.py', path=p, line=2, before='integer', after='object', status=s)
                              for p, s in [('checkout.py', 'regression'), ('view.py', 'ok')]],
                _meta={'cost_usd': 1})


def test_shared_evidence_uses_pinned_callers_and_test_assertions(tmp_path, commit):
    (tmp_path / 'TotalBadge.tsx').write_text('export function TotalBadge() { return null }\n')
    caller = tmp_path / 'summary.tsx'
    caller.write_text('if (visible) {\n  return <TotalBadge />\n}\n')
    (tmp_path / 'summary.test.tsx').write_text('render(<TotalBadge />)\nexpect(screen.getByText("5")).toBeVisible()\n')
    head = commit()
    caller.write_text('return <StaleWorktree />\n')
    files = [changed('TotalBadge.tsx', 'export function TotalBadge() { return null }')]
    rows = reviewer.exploration.collect(files, tmp_path, head)['TotalBadge.tsx']
    consumer = next(r for r in rows if r['kind'] == 'consumer')
    assert consumer['location'] == 'summary.tsx:2' and consumer['guardLines'] == [1]
    assert 'TotalBadge' in consumer['code'][2] and 'visible' in consumer['code'][1]
    test = next(r for r in rows if r['kind'] == 'test')
    assert test['assertionLines'] == [2] and 'toBeVisible' in test['code'][2]
    assert not reviewer.exploration.collect(files, tmp_path, 'HEAD')


def test_git_scope_and_evidence(history):
    plan = rereview.plan(*history)
    assert plan['changed'] == ['prices.py']
    assert plan['carried'] == ['other.py']
    assert plan['reviewed'] == ['login.py', 'prices.py', 'prior.py', 'view.py']
    assert set(plan['consumers']['prices.py']) == {'checkout.py', 'view.py'}
    assert '-    return 10' in plan['delta']['prices.py']
    assert rereview.complete(plan, response(), history[3])
    for field, bad in [('status', 'unknown'), ('line', 40), ('source', 'other.py'), ('path', 'view.py')]:
        result = response()
        result['impactChecks'][0][field] = bad
        assert not rereview.complete(plan, result, history[3])
    for field in ('previousChecks', 'impactChecks', 'findings'):
        result = response()
        del result[field]
        assert not rereview.complete(plan, result, history[3])
    result = response()
    result['findings'][0]['line'] = 99
    assert not rereview.complete(plan, result, history[3])


@pytest.mark.parametrize('linked', [True, False])
def test_leaf_test_followup_needs_product_evidence_for_each_file(tmp_path, commit, linked):
    product = 'app/api/release.py'
    internal, public = 'test_internal_proxy.py', 'test_public_route.py'
    (tmp_path / 'app/api').mkdir(parents=True)
    (tmp_path / 'unrelated.py').write_text('def _stub_group_open(): pass\n')
    base = commit()
    bodies = {product: 'def group_open():\n    return 503',
              'prior.py': 'def old():\n    return 1',
              internal: 'def test_internal():\n    assert True',
              public: 'from app.api import release as release_mod\ndef test_public():\n    assert True'}
    for name, body in bodies.items():
        (tmp_path / name).write_text(body + '\n')
    old = dict(base=base, head=commit(), account='reviewer', review='r', runtime='t', decision='d')
    prior = impact.requirement(product, 'prior.py', 'distinguish denial and outage')
    previous = dict(identity=old, files=[changed(k, v) for k, v in bodies.items()],
                    payload=dict(coverage={'complete': True}, findings=[dict(path='prior.py', line=2)],
                                 runtime=dict(impactRequirements=[prior], status='complete',
                                              tests=[dict(command='stale test')]), decision='APPROVE'))
    bodies[internal] = ('def test_internal(mp):\n    import app.api.release as rel\n'
                        '    mp.setattr(rel, "group_open", lambda: 404)')
    replacement = '_stub_group_open(release_mod)' if linked else '_stub_group_open(None)'
    bodies[public] = bodies[public].replace('assert True', replacement)
    for name in (internal, public):
        (tmp_path / name).write_text(bodies[name] + '\n')
    files = [changed(k, v) for k, v in bodies.items()]
    head = commit()
    scope = rereview.plan(tmp_path, previous, dict(old, head=head), files, OPTS)
    if not linked:
        assert scope is None
        return
    assert scope['testOnly'] and scope['consumers'] == {p: {product: [1, 2]} for p in (internal, public)}
    assert 'prior.py' in scope['reviewed']
    assert 'stale test' not in rereview.prompt(scope) and 'APPROVE' not in rereview.prompt(scope)
    assert prior in impact.discover(files, tmp_path, head, scope)
    result = dict(previousChecks=[dict(id=0, status='fixed', reason='checked prior.py:2')],
                  impactChecks=[dict(source=p, path=product, line=2, before='404', after='503', status='ok')
                                for p in (internal, public)])
    assert rereview.complete(scope, result, files)
    result['impactChecks'][0]['status'] = 'unrelated'
    assert not rereview.complete(scope, result, files)
    result['impactChecks'][0]['status'] = 'ok'
    result['previousChecks'][0]['status'] = 'open'
    assert not rereview.complete(scope, result, files)


@pytest.mark.parametrize('assertion, expected', [
    ('expect(total()).toBe(10)', {'src/pricing.ts': [1, 2]}),
    ('expect(fixture()).toBe(10)', {})])
def test_script_leaf_requires_a_used_relative_product_import(tmp_path, commit, assertion, expected):
    source = 'tests/cart.test.ts'
    (tmp_path / 'tests').mkdir()
    text = ("import { price as total } from '../src/pricing';\n"
            "import { fixture } from './fixture';\n" + assertion + '\n')
    (tmp_path / source).write_text(text)
    targets = rereview._product_lines({p: changed(p, 'export const price = () =>\n    10;')
                                      for p in ('src/pricing.ts', 'tests/fixture.ts')})
    assert rereview._test_targets(tmp_path, commit(), source, '@@ -3 +3 @@\n+' + assertion, targets) == expected


def test_discovery_distinguishes_module_edges_from_inventory_and_local_test_helpers(tmp_path, commit):
    bodies = {'Screen.tsx': 'export function Screen() { return null; }',
              'Routes.tsx': 'import { Screen } from "./Screen";',
              'eslint-suppressions.json': '{"Screen.tsx": {}}',
              'test_public.py': 'def _stub_group_open():\n    return False',
              'test_release_data_proxy.py': 'def _stub_group_open():\n    return True',
              'test_shared.py': 'from test_public import _stub_group_open'}
    for name, body in bodies.items():
        (tmp_path / name).write_text(body + '\n')
    rows = impact.discover([changed(k, bodies[k]) for k in ('Screen.tsx', 'test_public.py')],
                           tmp_path, commit(), None)
    assert {(r['source'], r['path']) for r in rows} == {
        ('Screen.tsx', 'Routes.tsx'), ('test_public.py', 'test_shared.py')}


def test_unsafe_evidence_requires_full_review(history):
    for key in ('head', 'base', 'account', 'review', 'runtime', 'decision'):
        args = deepcopy(history)
        args[2][key] = '0' * 40
        assert rereview.plan(*args) is None
    for update in ({'complete': False}, {'focus': {'previousHead': 'earlier'}}):
        args = deepcopy(history)
        args[1]['payload']['coverage'].update(update)
        assert rereview.plan(*args) is None
    args = deepcopy(history)
    args[3][0]['patch'] = '+new version'
    assert rereview.plan(*args) is None
    args = deepcopy(history)
    args[4]['batchMaxFiles'] = 2
    assert rereview.plan(*args) is None
    args = deepcopy(history)
    args[3][-1]['status'] = 'renamed'
    assert rereview.plan(*args) is None
    args = deepcopy(history)
    args[4]['profile'] = 'standard'
    assert rereview.plan(*args) is None


@pytest.mark.parametrize('fallback', [True, False])
def test_focus_execution_and_fallback(history, monkeypatch, fallback):
    repo, _, _, files, opts = history
    plan = rereview.plan(*history)
    calls = []
    monkeypatch.setattr(reviewer.agents_mod, 'role', lambda name: name)

    def run(prompt, cwd, model, turns, timeout, tag, **kw):
        calls.append(tag)
        if 'impactChecks' in prompt:
            assert 'checkout.py' in prompt and 'prior issue' in prompt
            assert '### `other.py`' not in prompt
            if not fallback:
                return response()
        elif tag.endswith('code-reviewer'):
            assert '### `other.py`' in prompt and 'prior issue' in prompt
        return {'findings': [], 'reviewComplete': True, '_meta': {'cost_usd': 1}}

    monkeypatch.setattr(reviewer, '_run', run)
    out = reviewer.review({'_repo': 'o/r', '_number': 1}, files, opts['agents'], str(repo),
                          model='sonnet', batching=opts, focus=plan, parallel=False)
    assert out['coverage']['complete'] and out['coverage']['files'] == 5
    assert out['_meta']['cost_usd'] == len(calls) == (4 if fallback else 2)
    if fallback:
        assert out['_meta']['focusFallback'] and 'focus' not in out['coverage']
    else:
        assert out['coverage']['focus']['impactChecks'] == response()['impactChecks']
        assert out['coverage']['focus']['previousChecks'] == response()['previousChecks']
