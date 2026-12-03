"""Read-only setup discovery. Never executes tools, queries models or exposes paths."""
from __future__ import annotations
import shutil
import sys
from typing import Callable


def environment_snapshot(*, which: Callable[[str], str | None] = shutil.which,
                         version: tuple[int, ...] | None = None) -> dict:
    version = version or tuple(sys.version_info[:3])
    tools = []
    for name, required in [('ffmpeg', True), ('ffprobe', True), ('yt-dlp', False), ('deno', False)]:
        try:
            found = bool(which(name))
            status = 'found' if found else 'missing'
        except OSError:
            status = 'unknown'
        tools.append({'id': name, 'status': status, 'required_for_local_media': required,
                      'execution_verified': False})
    return {'schema_version': 1, 'scope': 'local_discovery_not_execution',
            'python_supported': version >= (3, 11),
            'python_version': '.'.join(map(str, version[:3])), 'tools': tools,
            'models_verified': False, 'automatic_install': False}
