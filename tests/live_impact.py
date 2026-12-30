"""Opt-in isolated Playwright regression check. Run with python3 tests/live_impact.py."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import impact, runtime, reviewer

PAGE = """<button onclick="document.querySelector('output').value = total(2) + 500">Buy</button>
<output></output><script src="pricing.js"></script>"""
SPEC = """const {test, expect} = require('@playwright/test')
test('checkout adds shipping', async ({page}) => {
  await page.goto('file:///work/checkout.html')
  await page.getByRole('button', {name: 'Buy'}).click()
  await expect(page.locator('output')).toHaveText('700', {timeout: 1500})
})
"""
COMMAND = ('PLAYWRIGHT_JUNIT_OUTPUT_NAME=/work/checkout.xml '
           'npx --no-install playwright test checkout.spec.js --reporter=junit --workers=1')


def run(root, live_audit=False):
    repo = root / 'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                                        '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                                        '-c', 'commit.gpgSign=false', *args], text=True).strip()
    def commit(body):
        (repo / 'pricing.js').write_text(body + '\n')
        git('add', '-A')
        git('commit', '-qm', 'fixture')
        return git('rev-parse', 'HEAD')
    git('init', '-q')
    (repo / 'checkout.html').write_text(PAGE)
    (repo / 'checkout.spec.js').write_text(SPEC)
    base = commit('function total(n) { return 100 * n; }')
    cfg = dict(image='mcr.microsoft.com/playwright:v1.61.0-noble', recoveryAttempts=0,
               baseline=False, reportFollowUp=False, setupTimeoutSec=150)
    if os.getenv('REVIEW_TEST_CA'):
        cfg['caBundle'] = os.environ['REVIEW_TEST_CA']
    real_run = reviewer._run
    for broken, unrelated in [(False, True), (True, False), (False, False)]:
        # Same test ID and scopeReason, but for the negative control only check button visibility.
        actual = SPEC.replace("expect(page.locator('output')).toHaveText('700', {timeout: 1500})",
                              "expect(page.getByRole('button')).toBeVisible()") if unrelated else SPEC
        (repo / 'checkout.spec.js').write_text(actual)
        case_id = 'checkout.spec.js::checkout adds shipping'
        body = 'function total(n) { return ' + ('{amount: n * 100}' if broken else 'n * 100') + '; }'
        head = commit(body)
        files = [dict(filename='pricing.js', status='modified', additions=1, deletions=1,
                      patch='@@ -1 +1 @@\n-function total(n) { return 100 * n; }\n+' + body)]
        hints = impact.discover(files, repo, head, None)
        assert any(r['path'] == 'checkout.html' and r['browser'] for r in hints), hints
        hints = [impact.requirement('pricing.js', 'checkout.html', '구매 시 상품 금액 200에 배송비 500을 더해 결제 금액 700을 표시한다')]
        meta = dict(_repo='local/example', _number=1, headRefOid=head, baseRefOid=base,
                    _ci_evidence={'state': 'none'}, _impact=hints)
        plan = dict(testsApplicable=True, visualApplicable=False, limitations=[], scenarios=[],
                    setup='npm install --no-audit --no-fund @playwright/test@1.61.0',
                    start='', browser='', tests=[dict(name='checkout', command=COMMAND, required=True,
                    scopeReason='existing checkout plus shipping', report='checkout.xml',
                    covers=[r['id'] for r in hints], impactCases={r['id']: case_id for r in hints})])
        def respond(*args, **kwargs):
            if args[5] == 'runtime-plan':
                return plan
            assert args[5] == 'runtime-impact-audit'
            if live_audit:
                return real_run(*args, **kwargs)
            return dict(checks=[dict(id=hints[0]['id'], case=case_id, verified=True,
                                     file='checkout.spec.js', assertion="toHaveText('700', {timeout: 1500})",
                                     reason='checkout amount')])
        with patch.object(reviewer, '_run', side_effect=respond), patch.object(reviewer, 'STATE_DIR', str(root)):
            result = runtime.collect(meta, files, str(repo), cfg, progress=print)
        print('broken', broken, 'unrelated', unrelated, result['status'], result['limitations'], flush=True)
        assert result['status'] == 'complete'
        test = result['tests'][0]
        print(test['status'], test.get('cases'), runtime.approval_block(result), flush=True)
        assert len(test.get('cases', [])) == 1
        assert test['cases'][0]['status'] == ('failed' if broken else 'passed')
        print(result.get('impactProofs'))
        assert bool(runtime.approval_block(result)) == (broken or unrelated)
        if unrelated and live_audit:
            assert result['impactProofs'][hints[0]['id']]['verified'] is False


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), '--live-audit' in sys.argv)
