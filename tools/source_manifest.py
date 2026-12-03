#!/usr/bin/env python3
"""Developer source inventory, excluding execution evidence and build outputs.

The manifest detects missing/changed source files in an archive; it is not an
artifact signature or an authorization to run code. Recompute after edits, not
by changing expected hashes to conceal unexplained differences in a received ZIP.
"""
from __future__ import annotations
import hashlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDE_PARTS = {'.git', '.venv', '.dev-venv', '__pycache__', '.pytest_cache', '.build', '.build-tools', 'build', 'DerivedData', 'TestBuild', 'tests_evidence', 'native_evidence', 'validation-media'}

def inventory(root: Path) -> dict[str, str]:
    entries = {}
    # Prune generated trees before traversal: published Apps contain internal
    # runtime links and are artifacts, never part of the source inventory.
    for parent, directories, files in os.walk(root,followlinks=False):
        directories[:]=sorted(name for name in directories
                              if name not in EXCLUDE_PARTS and not name.endswith('.xcodeproj'))
        for name in sorted(files):
            path=Path(parent)/name
            relative=path.relative_to(root)
            if any(p in EXCLUDE_PARTS or p.endswith('.xcodeproj') for p in relative.parts): continue
            if str(relative).startswith(('app/yt2zh/Resources/python-runtime/', 'app/yt2zh/Resources/alignment-runtime/')):
                if path.name != 'README.txt': continue
            if path.name in ('SOURCE_MANIFEST.sha256', 'runtime-test-config.json', '.DS_Store', '.env.local'): continue
            if path.suffix in ('.pyc', '.zip', '.xcresult') or not path.is_file(): continue
            if path.is_symlink(): raise ValueError('source symlink needs explicit review: ' + str(relative))
            entries[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(entries.items()))

if __name__ == '__main__':
    entries = inventory(ROOT)
    (ROOT/'SOURCE_MANIFEST.sha256').write_text(''.join(f'{digest}  {name}\n' for name,digest in entries.items()))
    print(f'WROTE {len(entries)} source/document entries')
