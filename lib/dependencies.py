"""Lockfile changes are product changes: preserve them in review and require consumers."""
import json
import posixpath
import re
import subprocess
from pathlib import Path

LOCKS = {'uv.lock', 'poetry.lock', 'Cargo.lock', 'package-lock.json', 'pnpm-lock.yaml',
         'yarn.lock', 'composer.lock', 'Gemfile.lock', 'go.sum'}
CHECK = 'dependency-tests'


def is_lock(path):
    return posixpath.basename(path) in LOCKS


def checks(files, cwd):
    result = []
    for item in files:
        path = item.get('filename') or ''
        if not is_lock(path):
            continue
        project = posixpath.dirname(path) or '.'
        result.append({'kind': CHECK, 'paths': [path], 'project': project,
                       'manager': posixpath.basename(path),
                       'needs': '해당 프로젝트에서 고정된 lock으로 설치/일관성 검사 후 변경 의존성을 실제 사용하는 테스트를 required=true, covers=["dependency-tests"]로 실행하세요. 설치나 버전 출력만으로는 통과할 수 없습니다.'})
    return result


def _packages(path, text):
    if posixpath.basename(path) == 'package-lock.json':
        return [(record.get('name') or key.rsplit('node_modules/', 1)[-1], record)
                for key, record in (json.loads(text).get('packages') or {}).items() if key and isinstance(record, dict)]
    if path.endswith(('uv.lock', 'poetry.lock', 'Cargo.lock')):
        import tomllib
        return [(record['name'], record) for record in tomllib.loads(text).get('package', []) if 'name' in record]
    raise ValueError('structured parser unavailable; original diff retained')


def _group(path, text):
    result = {}
    for name, record in _packages(path, text):
        result.setdefault(name, []).append(record)
    return result


def summarize(path, before, after):
    old, new = _group(path, before) if before else {}, _group(path, after) if after else {}
    changed = []
    for name in sorted(old.keys() | new.keys()):
        left, right = old.get(name, []), new.get(name, [])
        if sorted(map(lambda r: json.dumps(r, sort_keys=True), left)) == sorted(map(lambda r: json.dumps(r, sort_keys=True), right)):
            continue
        parents = sorted({parent for parent, records in new.items() for record in records
                          if any((d.get('name') if isinstance(d, dict) else str(d).split()[0]) == name
                                 for d in record.get('dependencies', []))})
        changed.append({'package': name, 'before': sorted({str(r.get('version', '')) for r in left}),
                        'after': sorted({str(r.get('version', '')) for r in right}), 'requiredBy': parents})
    return changed


def summaries(files, cwd, merge_base, head, env=None):
    result = []
    for file in files:
        path = file.get('filename') or ''
        if not is_lock(path):
            continue
        item = {'path': path}
        try:
            values = []
            for revision, name, absent in ((merge_base, file.get('previous_filename') or path, file.get('status') == 'added'),
                                           (head, path, file.get('status') == 'removed')):
                if absent:
                    values.append('')
                    continue
                proc = subprocess.run(['git', '-C', str(cwd), 'show', revision + ':' + name], capture_output=True, text=True, timeout=60, env=env)
                if proc.returncode:
                    raise ValueError('cannot read pinned lock blob')
                values.append(proc.stdout)
            changes = summarize(path, *values)
            item.update(changedCount=len(changes), changes=changes[:200], truncated=len(changes) > 200)
        except (ImportError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            item['summaryError'] = str(exc)[:300]
        result.append(item)
    return result


def matches(test, check, command_paths):
    command = test.get('command') or ''
    if not re.search(r'\b(pytest|vitest|jest|cargo\s+test|go\s+test|node\s+--test|npm\s+test|pnpm\s+test|yarn\s+test|rspec|phpunit)\b', command):
        return False
    project = check['project']
    paths = command_paths(command)
    return project == '.' or any(p == project or p.startswith(project + '/') for p in paths) or (
        bool(re.search(r'\bcd\s+(?:/work/)?' + re.escape(project) + r'(?=\s|$)', command)))


def scan_targets(test, files, changes):
    image = test.get('image') or {}
    dockerfiles = {image.get('dockerfile')} | {b['dockerfile'] for b in image.get('bases', [])}
    directories = {posixpath.dirname(path) for path in dockerfiles if path}
    cves = set()
    packages = set()
    for file in files:
        if file.get('filename') in dockerfiles:
            for line in (file.get('patch') or '').splitlines():
                if line.startswith('+') and not line.startswith('+++'):
                    cves.update(re.findall(r'\bCVE-\d{4}-\d+\b', line))
                    minimum = re.match(r'\+ARG BASE_([A-Z0-9_]+)_MIN=', line)
                    if minimum:
                        packages.add(minimum[1].lower().replace('_', '-'))
    for lock in changes:
        if posixpath.dirname(lock['path']) in directories:
            packages.update(change['package'] for change in lock.get('changes', []) if change['before'] != change['after'])
    return {'cves': sorted(cves), 'packages': sorted(packages)}
