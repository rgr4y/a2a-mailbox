#!/usr/bin/env python3
"""Build plugin/a2a-mailbox.zip from plugin/a2a-mailbox for upload to claude.ai.

The zip holds the plugin folder as its single top-level entry. Entries are sorted
and timestamped 1980-01-01, so an unchanged plugin rebuilds to an identical zip.
Run after every version bump; tests/test_plugin.py fails if the zip is stale.
"""
from pathlib import Path
import json
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / 'plugin' / 'a2a-mailbox'
OUTPUT = ROOT / 'plugin' / 'a2a-mailbox.zip'
SKIP_NAMES = {'.DS_Store', 'Thumbs.db', 'desktop.ini'}
SKIP_DIRS = {'__pycache__', '__MACOSX'}
STAMP = (1980, 1, 1, 0, 0, 0)


def plugin_files(root=PLUGIN):
    """Files that belong in the zip, as sorted paths relative to root."""
    found = []
    for path in root.rglob('*'):
        rel = path.relative_to(root)
        if path.is_file() and path.name not in SKIP_NAMES and not SKIP_DIRS & set(rel.parts) \
                and path.suffix != '.pyc':
            found.append(rel)
    return sorted(found, key=lambda p: p.as_posix())


def build(output=OUTPUT, root=PLUGIN):
    tmp = output.with_suffix('.zip.tmp')
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as archive:
        for rel in plugin_files(root):
            info = zipfile.ZipInfo(f'{root.name}/{rel.as_posix()}', STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = ((root / rel).stat().st_mode & 0o777 | 0o100000) << 16
            archive.writestr(info, (root / rel).read_bytes())
    tmp.replace(output)


def main():
    version = json.loads((PLUGIN / '.claude-plugin' / 'plugin.json').read_text())['version']
    claude = shutil.which('claude')
    if claude:
        print(f'validating {PLUGIN.relative_to(ROOT)}', file=sys.stderr)
        result = subprocess.run([claude, 'plugin', 'validate', str(PLUGIN)],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            sys.stderr.write(result.stdout + result.stderr)
            sys.exit('plugin validate failed; zip not built')
    else:
        print('claude not on PATH; skipping plugin validate', file=sys.stderr)
    build()
    count = len(plugin_files())
    print(f'wrote {OUTPUT.relative_to(ROOT)} (version {version}, {count} files, '
          f'{OUTPUT.stat().st_size} bytes)')


if __name__ == '__main__':
    main()
