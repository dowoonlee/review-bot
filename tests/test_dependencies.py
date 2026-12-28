from lib import dependencies, obligations, runtime, vulnscan


def test_uv_lock_semantic_diff_reports_transitive_consumer():
    before = '''[[package]]
name = "bracex"
version = "2.6"
[[package]]
name = "wcmatch"
version = "10.1"
dependencies = [{name = "bracex"}]
'''
    after = before.replace('2.6', '3.2.4').replace('10.1', '11.2')
    changes = dependencies.summarize('service/uv.lock', before, after)
    assert changes == [
        {'package': 'bracex', 'before': ['2.6'], 'after': ['3.2.4'], 'requiredBy': ['wcmatch']},
        {'package': 'wcmatch', 'before': ['10.1'], 'after': ['11.2'], 'requiredBy': []},
    ]


def test_lock_changes_require_consumer_tests(tmp_path):
    checks = obligations.required_checks([{'filename': 'services/vw/uv.lock'}], tmp_path)
    assert checks[0]['kind'] == dependencies.CHECK
    def plan(command):
        return {'tests': [{'name': 'test', 'required': True, 'covers': [dependencies.CHECK], 'command': command}]}
    assert obligations.plan_gaps(plan('cd services/vw && uv lock --check'), checks)
    assert obligations.plan_gaps(plan('cd services/other && uv run pytest tests'), checks)
    assert not obligations.plan_gaps(plan('cd services/vw && uv run --locked pytest tests'), checks)
    assert runtime.approval_block({'status': 'complete', 'visualApplicable': False, 'testsApplicable': True,
                                   'requiredChecks': checks, 'tests': [dict(plan('cd services/vw && uv run pytest tests')['tests'][0], status='passed', source='ci')]})


def test_security_change_requires_final_service_image_scan(tmp_path):
    (tmp_path / 'services/vw').mkdir(parents=True)
    (tmp_path / 'services/vw/Dockerfile').write_text('FROM scratch')
    files = [{'filename': 'services/vw/uv.lock'}, {'filename': 'services/common/Dockerfile.base'},
             {'filename': 'docs/security/report.md'}]
    checks = obligations.required_checks(files, tmp_path, image_build=True)
    scan = next(c for c in checks if c['kind'] == obligations.VULNERABILITY)
    assert scan['paths'] == ['services/common/Dockerfile.base', 'services/vw/Dockerfile']
    tests = [{'name': 'base', 'command': 'true', 'covers': [obligations.VULNERABILITY], 'required': True,
              'image': {'dockerfile': path}, 'status': 'passed', 'vulnerabilityScan': {'status': 'passed'}} for path in scan['paths']]
    assert not obligations.plan_gaps({'tests': tests}, [scan])
    assert not obligations.approval_gaps({'requiredChecks': [scan], 'tests': tests}, lambda t: t['status'] == 'passed')
    tests[1].pop('vulnerabilityScan')
    assert obligations.approval_gaps({'requiredChecks': [scan], 'tests': tests}, lambda t: t['status'] == 'passed')


def test_scan_diff_matches_os_package_identity_across_ephemeral_tags():
    def row(cve, version, severity='HIGH'):
        return {'VulnerabilityID': cve, 'PkgName': 'libc6', 'Severity': severity, 'InstalledVersion': version}
    def report(tag, rows):
        return {'Results': [{'Target': tag + ' (debian 13)', 'Type': 'debian', 'Class': 'os-pkgs', 'Vulnerabilities': rows}]}
    base = report('base-tag', [row('CVE-1', 'old'), row('CVE-2', 'old'), row('CVE-3', 'old')])
    head = report('head-tag', [row('CVE-2', 'new'), row('CVE-3', 'new', 'CRITICAL'), row('CVE-4', 'new')])
    result = vulnscan.compare_reports(base, head)
    assert result['removedCount'] == 1 and result['introducedCount'] == 2 and result['remainingCount'] == 2
    assert result['removed'][0]['id'] == 'CVE-1'


def test_security_target_must_be_detected_in_base_and_absent_in_head():
    check = {'kind': obligations.VULNERABILITY, 'paths': ['Dockerfile'], 'expectedCves': ['CVE-2026-1234']}
    scan = {'status': 'passed', 'targets': {'cves': [{'id': 'CVE-2026-1234', 'base': [], 'head': []}]}}
    test = {'required': True, 'covers': [obligations.VULNERABILITY], 'image': {'dockerfile': 'Dockerfile'},
            'status': 'passed', 'vulnerabilityScan': scan}
    evidence = {'requiredChecks': [check], 'tests': [test]}
    assert obligations.approval_gaps(evidence, lambda t: t['status'] == 'passed')
    scan['targets']['cves'][0]['base'] = [('libc6', 'CVE-2026-1234')]
    assert not obligations.approval_gaps(evidence, lambda t: t['status'] == 'passed')
    scan['targets']['cves'][0]['head'] = [('libc6', 'CVE-2026-1234')]
    assert obligations.approval_gaps(evidence, lambda t: t['status'] == 'passed')


def test_cli_guards_are_provisioned_for_selected_test_files(tmp_path):
    import subprocess
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    p = tmp_path / 'tests'
    p.mkdir()
    (p / 'test_scan.py').write_text('import shutil\nshutil.which("jq") and shutil.which("column")\n')
    subprocess.run(['git', '-C', str(tmp_path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(tmp_path), '-c', 'user.name=T', '-c', 'user.email=t@local', 'commit', '-qm', 'test'], check=True)
    plan = {'tests': [{'command': 'cd /work && uv run pytest tests/test_scan.py'}]}
    assert runtime.required_test_tools(str(tmp_path), 'HEAD', plan) == ['bsdextrautils', 'jq']


def test_unicode_required_case_matches_pytest_escaped_parameter_id():
    from lib import validation
    escaped = r'test_scan::test_result[\ud655\uc778]'
    test = {'status': 'passed', 'requiredCases': ['test_scan::test_result[확인]'], 'cases': [{'id': escaped, 'status': 'passed'}]}
    assert validation.required_cases(test) == {escaped}
    assert validation.satisfied(test)
    test['cases'].append({'id': 'test_scan::test_result[확인]', 'status': 'failed'})
    assert not validation.satisfied(test)  # Exact ID wins over an alias.
