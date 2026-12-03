"""Runtime boundary, shared by CLI, updater and product preflight.

The launcher sets the flag. The manifest also detects direct invocation of a
packaged Python without the launcher. This is immutability policy, not a
replacement for operating-system code signing or a hostile-user sandbox.
"""
from __future__ import annotations
import os
import sys
from pathlib import Path
from typing import Mapping


def is_bundled(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get('YT2ZH_BUNDLED_RUNTIME') == '1' or (Path(sys.prefix) / 'runtime-manifest.json').is_file()


def bundled_path() -> list[str]:
    return [str(Path(sys.prefix) / 'bin'), '/usr/bin', '/bin', '/usr/sbin', '/sbin']
