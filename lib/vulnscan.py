"""Scan immutable local image archives using one pinned scanner and frozen DB."""
import hashlib
import json
import shutil
from pathlib import Path

# Match the Harbor engine used in the initial supported workflow. Pin its manifest
# digest so a mutable registry tag cannot change the scanner during a comparison.
SCANNER = 'aquasec/trivy:0.58.2@sha256:665030f4d33a82c1e8d9d5e0453365842236723c1ee5cc3becca698268e66a56'


class ScanError(Exception):
    pass


def _digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _checked(session, command, stage, timeout=600):
    result = session.run(command, timeout, stage)
    if result['exitCode'] != 0:
        raise ScanError(f'{stage}: {result["output"][-1000:]}')
    return result


def prepare(session, bundle):
    cache = session.directory / 'vulnerability-db'
    cache.mkdir(exist_ok=True)
    database = cache / 'db/trivy.db'
    metadata = cache / 'db/metadata.json'
    if not (database.is_file() and metadata.is_file()):
        _checked(session, ['docker', 'pull', SCANNER], 'Trivy 이미지 준비')
        command = ['docker', 'run', '--rm', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                   '-v', str(cache.resolve()) + ':/cache']
        if bundle:
            ca = cache / 'review-ca.pem'
            ca.write_bytes(bundle)
            command += ['-e', 'SSL_CERT_FILE=/cache/review-ca.pem']
        _checked(session, command + [SCANNER, 'image', '--cache-dir', '/cache', '--download-db-only',
                                    '--no-progress', '--timeout', '8m'], 'Trivy 취약점 DB 준비')
    if not (database.is_file() and metadata.is_file()):
        raise ScanError('Trivy DB 또는 메타데이터 없음')
    return cache, {'sha256': _digest(database), 'metadata': json.loads(metadata.read_text()), 'scanner': SCANNER}


def _scan(session, tag, cache, label):
    prefix = session.work / label
    prefix.mkdir()
    archive = prefix / 'image.tar'
    report = prefix / 'report.json'
    _checked(session, ['docker', 'save', '-o', str(archive), tag], '스캔 이미지 내보내기: ' + label)
    try:
        command = ['docker', 'run', '--rm', '--network', 'none', '--cap-drop=ALL',
                   '--security-opt=no-new-privileges', '--memory', session.cfg.get('memory', '6g'),
                   '--cpus', str(session.cfg.get('cpus', 4)), '--read-only', '--tmpfs', '/tmp:rw,nosuid,size=2g',
                   '-v', str(cache.resolve()) + ':/cache', '-v', str(prefix.resolve()) + ':/scan',
                   SCANNER, 'image', '--cache-dir', '/cache', '--input', '/scan/image.tar',
                   '--scanners', 'vuln', '--offline-scan', '--skip-db-update', '--skip-java-db-update',
                   '--list-all-pkgs', '--format', 'json', '--output', '/scan/report.json',
                   '--no-progress', '--timeout', '8m']
        _checked(session, command, '격리 Trivy 스캔: ' + label)
        data = json.loads(report.read_text())
        # An absent report/results is not a successful empty scan.
        if not isinstance(data.get('Results'), list) or not data['Results']:
            raise ScanError('Trivy 결과 대상 목록이 비어 있습니다: ' + label)
        destination = session.directory / f'{session.identity}-{label}-trivy.json'
        shutil.copy2(report, destination)
        return data, str(destination)
    finally:
        archive.unlink(missing_ok=True)


def findings(report, high_only=True):
    result = {}
    for target in report['Results']:
        kind = target.get('Type', '')
        # OS Target typically embeds the ephemeral tag; language targets are file paths.
        location = '' if target.get('Class') == 'os-pkgs' else target.get('Target', '')
        for row in target.get('Vulnerabilities') or []:
            if high_only and row.get('Severity') not in ('HIGH', 'CRITICAL'):
                continue
            if not row.get('VulnerabilityID') or not row.get('PkgName'):
                raise ScanError('취약점 식별자 또는 패키지 누락')
            key = (kind, location, row['VulnerabilityID'], row['PkgName'])
            result[key] = {'type': kind, 'target': location, 'id': row['VulnerabilityID'],
                           'package': row['PkgName'], 'severity': row['Severity'],
                           'installedVersion': row.get('InstalledVersion'), 'fixedVersion': row.get('FixedVersion')}
    return result


def compare_reports(base, head, targets=None):
    old, new = findings(base), findings(head)
    removed = [old[k] for k in sorted(old.keys() - new.keys())]
    added = [new[k] for k in sorted(new.keys() - old.keys())]
    escalated = [new[k] for k in sorted(old.keys() & new.keys())
                 if old[k]['severity'] == 'HIGH' and new[k]['severity'] == 'CRITICAL']
    result = {'baseCount': len(old), 'headCount': len(new), 'removedCount': len(removed),
              'introducedCount': len(added) + len(escalated), 'removed': removed,
              'introduced': added + escalated, 'remainingCount': len(old.keys() & new.keys())}
    if targets:
        all_old, all_new = findings(base, high_only=False), findings(head, high_only=False)
        def inventory(report, name):
            def version(package):
                value = str(package.get('Version') or '')
                if package.get('Release'):
                    value += '-' + str(package['Release'])
                if package.get('Epoch'):
                    value = str(package['Epoch']) + ':' + value
                return value
            return sorted({version(p) for target in report['Results'] for p in target.get('Packages') or [] if p.get('Name') == name})
        def count(rows, key, value):
            return sorted({(r['package'], r['id']) for r in rows.values() if r[key] == value})
        result['targets'] = {'cves': [{'id': cve, 'base': count(all_old, 'id', cve), 'head': count(all_new, 'id', cve)} for cve in targets.get('cves', [])],
                             'packages': [{'package': name, 'base': count(all_old, 'package', name), 'head': count(all_new, 'package', name),
                                           'baseVersions': inventory(base, name), 'headVersions': inventory(head, name)} for name in targets.get('packages', [])]}
    return result


def compare(session, base_tag, head_tag, bundle, platform, targets=None):
    cache, database = prepare(session, bundle)
    base, base_path = _scan(session, base_tag, cache, 'base')
    head, head_path = _scan(session, head_tag, cache, 'head')
    if _digest(cache / 'db/trivy.db') != database['sha256']:
        raise ScanError('스캔 중 취약점 DB가 변경됐습니다')
    result = compare_reports(base, head, targets)
    result.update(status='failed' if result['introducedCount'] else 'passed', database=database,
                  platform=platform, baseReport=base_path, headReport=head_path)
    return result


def cleanup(directory):
    shutil.rmtree(Path(directory) / 'vulnerability-db', ignore_errors=True)
