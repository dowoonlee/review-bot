"""Rebuild the distribution in the isolated checkout; compare ZIP contents, not timestamps."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import zipfile


def entries(path):
    with zipfile.ZipFile(path) as archive:
        names = [i.filename for i in archive.infolist() if not i.is_dir()]
        if len(set(names)) != len(names):
            raise AssertionError('duplicate ZIP entries')
        return {name: archive.read(name) for name in names}


def verify(asset):
    root = Path('/work/services/frontend/public/downloads')
    archive = root / (asset + '.zip')
    release = root / (asset + '.release.json')
    original_zip, original_release = archive.read_bytes(), release.read_bytes()
    original = entries(archive)
    manifest, metadata = json.loads(original['manifest.json']), json.loads(original_release)
    assert metadata['sha256'] == hashlib.sha256(original_zip).hexdigest(), 'release digest differs'
    assert metadata['version'] == manifest['version'], 'release version differs'
    command = ['node', '/work/services/chrome-extension/scripts/package-extension.mjs']
    env = None
    if asset == 'wisdom-browser-control':
        command += ['--brand', 'wisdom']
    else:
        import os
        config = original['recorder/src/saveTargetConfig.mjs'].decode()
        match = re.search(r'^\s*targetOrigin:\s*("[^"\n]+")', config, re.M)
        assert match, 'packaged recorder origin missing'
        env = dict(os.environ, WORK_RECORDER_SAVE_ORIGIN=json.loads(match[1]))
    try:
        subprocess.run(command, check=True, env=env)
        rebuilt = entries(archive)
        missing = sorted(original.keys() - rebuilt.keys())
        extra = sorted(rebuilt.keys() - original.keys())
        different = sorted(p for p in original.keys() & rebuilt.keys() if original[p] != rebuilt[p])
        assert not (missing or extra or different), f'ZIP mismatch: missing={missing}, extra={extra}, changed={different}'
        rebuilt_release = json.loads(release.read_bytes())
        assert {k: v for k, v in metadata.items() if k != 'sha256'} == {k: v for k, v in rebuilt_release.items() if k != 'sha256'}, 'release metadata differs'
        print(f'{asset}: {len(original)} files match independent packaging; digest and release metadata match')
    finally:
        archive.write_bytes(original_zip)
        release.write_bytes(original_release)


if __name__ == '__main__':
    verify(sys.argv[1])
