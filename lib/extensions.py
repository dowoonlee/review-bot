"""Browser-extension checks selected from changed files, independent of the planner."""
from pathlib import Path
import shlex

ROOT = 'services/chrome-extension/'
DOWNLOADS = 'services/frontend/public/downloads/'
ASSETS = ('c2-browser-control', 'wisdom-browser-control')
PACKAGE = 'extension-package'
BROWSER = 'extension-browser'
SCENARIO = 'extension-scenario'
RUNNER = Path(__file__).with_name('extension_runner')


def checks(files, cwd):
    paths = {f.get('filename', '') for f in files}
    existing_paths = {f.get('filename', '') for f in files if f.get('status') != 'removed'}
    if not (Path(cwd) / ROOT / 'manifest.json').is_file():
        return []
    changed = sorted(p for p in paths if p == ROOT + 'manifest.json' or p.startswith((ROOT + 'src/', ROOT + 'icons/')))
    artifacts_by_asset = {
        asset: sorted(existing_paths & {DOWNLOADS + asset + suffix for suffix in ('.zip', '.release.json')})
        for asset in ASSETS
    }
    result = []
    for asset, artifacts in artifacts_by_asset.items():
        if not artifacts:
            continue
        result.append({'kind': PACKAGE, 'paths': artifacts, 'asset': asset,
                       'needs': '봇이 배포 ZIP을 재생성해 전체 파일 내용을 대조합니다.'})
        result.append(browser_check(asset, artifacts, DOWNLOADS + asset + '.zip', paths))
    if changed and not result:
        result.append(browser_check(ASSETS[0], changed, '', paths))
    # A load smoke test cannot prove arbitrary implementation changes. Require
    # a feature-specific scenario when the fixed mouse regression is insufficient.
    feature_paths = []
    for file in files:
        path = file.get('filename', '')
        patch = file.get('patch') or ''
        if path.startswith(ROOT + 'src/'):
            if path == ROOT + 'src/cdpExecutor.mjs' and (not patch or 'keepFocusEmulated' in patch):
                continue
            feature_paths.append(path)
        elif path == ROOT + 'manifest.json' and patch:
            edits = [line for line in patch.splitlines() if line.startswith(('+', '-')) and not line.startswith(('+++', '---'))]
            if any('"version"' not in line for line in edits):
                feature_paths.append(path)
    if feature_paths:
        result.append({'kind': SCENARIO, 'paths': sorted(feature_paths),
                       'inputs': [check['archive'] or ROOT.rstrip('/') for check in result if check['kind'] == BROWSER],
                       'needs': '실제 확장의 변경 동작을 단언하는 scenario 모듈. required=true, covers=["extension-scenario"].'})
    return result


def browser_check(asset, changed, archive, paths):
    mouse = ROOT + 'src/cdpExecutor.mjs' in paths
    return {'kind': BROWSER, 'paths': changed, 'asset': asset, 'archive': archive, 'mouse': mouse,
            'needs': '실제 Chromium에서 확장 로드 및 백그라운드 탭 마우스 이벤트 확인' if mouse else
                     '실제 Chromium에서 확장 로드 및 매니페스트 버전 확인'}


def spec(check):
    asset = check['asset']
    kind = check['kind']
    command = (f'python /opt/review-extension/package.py {shlex.quote(asset)}' if kind == PACKAGE else
               'xvfb-run -a node /opt/review-extension/browser.mjs ' +
               shlex.quote(check['archive'] or ROOT.rstrip('/')) + (' mouse' if check['mouse'] else ' smoke'))
    test = {'id': f'{kind}-{asset}', 'name': f'{asset} ' + ('배포 ZIP 내용 재생성·대조' if kind == PACKAGE else '실제 Chromium 확장 동작'),
            'command': command, 'covers': [kind], 'required': True,
            'scopeReason': check['needs']}
    if kind == PACKAGE:
        test['artifactPaths'] = [p for p in check['paths'] if p.endswith('.zip')]
        if not test['artifactPaths']:
            test.pop('artifactPaths')
    return test


def add_checks(plan, files, cwd):
    required = [spec(check) for check in checks(files, cwd) if check['kind'] != SCENARIO]
    if not required or not isinstance(plan.get('tests'), list):
        return
    ids = {test['id'] for test in required}
    plan['tests'] = [test for test in plan['tests'] if not isinstance(test, dict) or test.get('id') not in ids] + required
    plan['testsApplicable'] = True


def scenario_matches(test, check):
    try:
        words = shlex.split(test.get('command') or '')
    except ValueError:
        return False
    if words[:3] in (['cd', '/work', '&&'], ['cd', '/work/', '&&']):
        words = words[3:]     # 모든 명령은 이미 /work 에서 시작한다
    return (len(words) == 7 and words[:4] == ['xvfb-run', '-a', 'node', '/opt/review-extension/browser.mjs']
            and words[4] in check.get('inputs', []) and words[5] == 'scenario'
            and words[6].startswith('/work/') and words[6].endswith('.mjs') and '..' not in Path(words[6]).parts
            and bool(test.get('scopeReason')) and test.get('required', True) and not test.get('ciChecks'))


def provision(container, plan, timeout):
    if not any(test.get('id', '').startswith((PACKAGE + '-', BROWSER + '-')) for test in plan.get('tests', [])):
        return
    container.shell('command -v zip && command -v unzip || review-apt-install zip unzip', timeout,
                    stage='확장 패키지 도구 설치')
    container.shell('mkdir -p /opt/review-extension', 60)
    for file in ('package.py', 'browser.mjs'):
        container.copy(RUNNER / file, '/opt/review-extension/' + file)
