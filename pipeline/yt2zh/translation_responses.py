"""Immutable initial/correction text objects, bound to one known request each."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile

from yt2zh import review
from yt2zh.errors import StageError
from yt2zh.generation_identity import translation_prompt_rule
from yt2zh.request_state import digest, request_scope, RequestReplayBlocked
from yt2zh.schemas import Segment

DIRECTORY = '04_translation_objects'
MAX_BYTES = 2 * 1024 * 1024
_FIELDS = ('attempt_id', 'request_key', 'input_hash', 'config_hash')


def _invalid():
    return StageError('TRANSLATION_CACHE_INVALID', '初译或纠正响应缓存与请求记录不匹配；原文件保留，未允许重发。', 'translate')


class TranslationResponses:
    def __init__(self, ctx):
        self.ctx = ctx
        self.root = Path(ctx.job_dir)
        self.path = self.root / DIRECTORY
        self.journal = ctx.requests

    def _read(self, key):
        path = review._safe_relative(self.root, f'{DIRECTORY}/{key}.json')
        if not path.exists():
            return None
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
                    raise ValueError()
                data = handle.read(MAX_BYTES + 1)
                if len(data) != info.st_size:
                    raise ValueError()
            value = json.loads(data)
            identity = value['identity']
            if (set(value) != {'identity', 'output', 'output_hash', 'attempt'}
                    or not isinstance(identity, dict) or identity.get('kind') not in {'batch', 'fidelity'}
                    or identity.get('schema') != 1
                    or key != digest(['translate', 'translation-object:' + digest(identity)])
                    or value['output_hash'] != digest(value['output'])
                    or not isinstance(value['output'], list) or not 1 <= len(value['output']) <= 10):
                raise ValueError()
            for segment in value['output']:
                parsed = Segment.model_validate(segment)
                if not parsed.text_zh or len(parsed.text_zh) > 20000 or '\0' in parsed.text_zh:
                    raise ValueError()
            attempt = value['attempt']
            if (not isinstance(attempt, dict) or set(attempt) != set(_FIELDS)
                    or not any(all(row.get(k) == attempt[k] for k in _FIELDS)
                               and row['stage'] == row['role'] == 'translate'
                               and row['operation_hash'] == key and row['state'] in {'received', 'completed'}
                               for row in self.journal._data['attempts'])):
                raise ValueError()
            return value
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise _invalid() from None

    def complete_durable(self):
        # Run before the general context guard. Only a receipt matching every
        # request field can resolve a received response; sent/unknown stay blocked.
        for row in self.journal._data['attempts']:
            if row['stage'] == row['role'] == 'translate' and row['state'] == 'received':
                record = self._read(row['operation_hash'])
                if record is not None and record['attempt']['attempt_id'] == row['attempt_id']:
                    self.journal.mark_attempt_completed(row['attempt_id'])

    def _publish(self, key, record):
        review._safe_relative(self.root, DIRECTORY)
        if not self.path.exists():
            self.path.mkdir(mode=0o700)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix='.translation-', dir=self.path)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                encoded = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if len(encoded.encode()) > MAX_BYTES:
                    raise ValueError()
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            target = review._safe_relative(self.root, f'{DIRECTORY}/{key}.json')
            os.link(temporary, target, follow_symlinks=False)
            os.unlink(temporary)
            temporary = None
            fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError):
            raise _invalid() from None
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def obtain(self, kind, inputs, request, validate, check_inputs):
        check_inputs()
        identity = dict(schema=1, rule=translation_prompt_rule(self.ctx.options.services), kind=kind,
                        provider=self.ctx.options.services.role_fingerprint('translate'),
                        backend=f'{type(self.ctx.backends.translator).__module__}.{type(self.ctx.backends.translator).__qualname__}',
                        inputs=inputs)
        operation = 'translation-object:' + digest(identity)
        key = digest(['translate', operation])
        cached = self._read(key)
        if cached is not None:
            if cached['identity'] != identity:
                raise _invalid()
            result = validate([Segment.model_validate(s) for s in cached['output']])
            self.journal.mark_attempt_completed(cached['attempt']['attempt_id'])
            return result, key
        rows = self.journal._data['attempts']
        if any(r['operation_hash'] == key and r['state'] in {'sent', 'unknown', 'received', 'completed'}
               and not r.get('retry_authorized', False) for r in rows):
            raise RequestReplayBlocked('translate')
        start = len(rows)
        with request_scope(self.ctx, operation, 'translate'):
            result = validate(request())
        check_inputs()
        new = rows[start:]
        if (len(new) != 1 or new[0]['operation_hash'] != key or new[0]['state'] != 'received'
                or new[0]['stage'] != new[0]['role'] or new[0]['role'] != 'translate'):
            raise _invalid()
        output = [s.model_dump(mode='json') for s in result]
        self._publish(key, dict(identity=identity, output=output, output_hash=digest(output),
                                attempt={field: new[0][field] for field in _FIELDS}))
        self.journal.mark_attempt_completed(new[0]['attempt_id'])
        return result, key
