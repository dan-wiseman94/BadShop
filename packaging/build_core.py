"""Run with uv run --project core --group build python packaging/build_core.py."""
import argparse
import importlib.metadata
import json
import os
import subprocess
import sys
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--clean', action='store_true', help='retained for compatibility; builds are always clean')
    parser.parse_args()
    # Release payloads must not reuse analysis from a previous core API revision.
    cmd = [sys.executable, '-m', 'PyInstaller', '--clean', '--noconfirm', '--distpath', str(ROOT / 'packaging/core-dist'),
           '--workpath', str(ROOT / 'packaging/build'), str(ROOT / 'packaging/badshop-core.spec')]
    env = {**os.environ, 'LITELLM_LOCAL_MODEL_COST_MAP': 'True'}
    subprocess.run(cmd, cwd=ROOT, env=env, check=True)
    if sys.platform == 'linux':
        # Auditwheel *.libs directories (e.g. pi_heif.libs) may omit $ORIGIN from sibling
        # shared libraries (libheif -> libde265), causing linuxdeploy AppImage bundling to fail.
        internal = ROOT / 'packaging/core-dist/badshop-core/_internal'
        for lib in sorted(internal.glob('*.libs/*.so*')):
            if lib.is_symlink() or not lib.is_file():
                continue
            rpath = subprocess.check_output(['patchelf', '--print-rpath', str(lib)], text=True).strip()
            parts = [part for part in rpath.split(':') if part]
            if '$ORIGIN' not in parts:
                new_rpath = ':'.join(['$ORIGIN', *parts])
                subprocess.run(['patchelf', '--force-rpath', '--set-rpath', new_rpath, str(lib)], check=True)
    inventory = sorted([{'name': d.metadata['Name'], 'version': d.version,
                         'license': d.metadata.get('License-Expression') or d.metadata.get('License', '')}
                        for d in importlib.metadata.distributions()], key=lambda d: d['name'].lower())
    (ROOT / 'packaging/core-dist/badshop-core/dependencies.json').write_text(json.dumps(inventory, indent=2))
    connection = sqlite3.connect(':memory:')
    try:
        from badshop.session.recovery import VERSION, JOURNAL_MODE, SYNCHRONOUS
        runtime = {'sqlite_version': sqlite3.sqlite_version,
                   'sqlite_compile_options': [row[0] for row in connection.execute('PRAGMA compile_options')],
                   'recovery_storage_version': VERSION, 'recovery_journal': JOURNAL_MODE,
                   'recovery_sync': SYNCHRONOUS}
    finally:
        connection.close()
    (ROOT / 'packaging/core-dist/badshop-core/runtime.json').write_text(json.dumps(runtime, indent=2))


if __name__ == '__main__':
    main()
