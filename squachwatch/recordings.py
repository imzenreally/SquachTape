"""Private aggregate checkpoints, separate from the strict history schema.
All operations (including timer callbacks) serialized by Manager.lock.
"""
import copy
import json
import math
import os
import re
import stat
import tempfile
import time
import uuid
from datetime import datetime, timedelta

from .classifier_info import BY_LABEL
from .collection import ATTEMPTS, stamp

LIMIT = 256
ID = re.compile('[0-9a-f]{32}')
CATEGORIES = set(BY_LABEL) | {'OTHER'}
INTERRUPTIONS = {'disconnect', 'clock', 'storage', 'restart', 'shutdown', 'schedule'}
REASONS = {'incomplete', 'locked', 'error', 'gap'} | INTERRUPTIONS
COUNTS = {'attempts', 'accepted', 'rows', 'incomplete', 'bytes_start', 'bytes_end'}
FIELDS = COUNTS | {'id', 'name', 'status', 'started_at', 'ends_at', 'ended_at',
                   'interval_seconds', 'duration_seconds', 'categories', 'reasons'}


def valid_name(name):
    return isinstance(name, str) and name.isprintable() and bool(name.strip()) and len(name) <= 80


def valid_duration(seconds):
    return type(seconds) is int and (seconds == 0 or 60 <= seconds <= 2592000)


def _valid_lifecycle(r):
    def timestamp(value):
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z', value):
            raise ValueError
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S.%fZ')

    start = timestamp(r['started_at'])
    duration = r['duration_seconds']
    if duration:
        if timestamp(r['ends_at']) - start != timedelta(seconds=duration):
            return False
    elif r['ends_at'] is not None:
        return False

    status, reasons = r['status'], r['reasons']
    terminal = INTERRUPTIONS.intersection(reasons)
    if status == 'interrupted':
        # A failed final checkpoint can add storage to another interruption.
        if (not terminal or any(reasons[k] != 1 for k in terminal)
                or len(terminal - {'storage'}) > 1):
            return False
        if 'restart' in terminal:
            return terminal == {'restart'} and r['ended_at'] is None
    elif terminal:
        return False
    elif status == 'active':
        return r['ended_at'] is None
    elif status == 'completed' and not duration:
        return False
    # Completion uses monotonic time, not the planned wall-clock instant.
    end = timestamp(r['ended_at'])
    return end >= start or 'clock' in terminal


def _valid(r):
    if not isinstance(r, dict) or set(r) != FIELDS or not valid_name(r['name']):
        return False
    for field, allowed in [('reasons', REASONS), ('categories', CATEGORIES)]:
        if not isinstance(r[field], dict) or not set(r[field]) <= allowed:
            return False
        if any(type(n) is not int or n < 1 for n in r[field].values()):
            return False
    return (ID.fullmatch(r['id']) and valid_duration(r['duration_seconds'])
            and type(r['interval_seconds']) is int and 15 <= r['interval_seconds'] <= 3600
            and r['status'] in ('active', 'completed', 'stopped', 'interrupted')
            and all(type(r[k]) is int and r[k] >= 0 for k in COUNTS)
            and sum(r['categories'].values()) == r['rows']
            and (not r['rows'] or r['accepted'] > 0)
            and r['incomplete'] == r['reasons'].get('incomplete', 0)
            and r['attempts'] == r['accepted'] + sum(r['reasons'].get(k, 0)
                                                     for k in ('incomplete', 'locked', 'error'))
            and _valid_lifecycle(r))


def _increment(counts, key):
    counts[key] = counts.get(key, 0) + 1


class Recordings:
    def __init__(self, history):
        self.history = history
        self.path = history.path.with_name('recordings.json')
        self.deadline = None
        self.reports = []
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > 4194304):
                raise OSError('Unsafe recordings file')
            try:
                rows = json.load(stream)
                if (not isinstance(rows, list) or len(rows) > LIMIT or not all(map(_valid, rows))
                        or len({r['id'] for r in rows}) != len(rows)
                        or any(r['status'] == 'active' for r in rows[1:])):
                    raise ValueError
            except (ValueError, TypeError, RecursionError):
                raise OSError('Invalid recordings file; preserve for repair') from None
        self.reports = rows
        if self.active:
            self.finish('interrupted', 'restart', unknown_end=True)

    @property
    def active(self):
        if self.reports and self.reports[0]['status'] == 'active':
            return self.reports[0]
        return None

    def _save(self):
        parent = self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise OSError('Unsafe recordings directory')
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix='.recordings-')
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(self.reports, stream, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass

    def begin(self, data):
        if set(data) != {'name', 'duration_seconds', 'interval_seconds'} or not valid_name(data['name']):
            raise ValueError('Printable name (1–80), duration_seconds and interval_seconds required')
        duration, interval = data['duration_seconds'], data['interval_seconds']
        if not valid_duration(duration) or type(interval) is not int or not 15 <= interval <= 3600:
            raise ValueError('Duration 0 or 60–2592000; interval 15–3600 whole seconds required')
        try:
            size = self.history.path.lstat().st_size
        except FileNotFoundError:
            size = 0
        now = time.time()
        self.deadline = time.monotonic() + duration if duration else None
        report = dict(id=uuid.uuid4().hex, name=data['name'].strip(), status='active',
                      started_at=stamp(now), ends_at=stamp(now+duration) if duration else None,
                      ended_at=None, interval_seconds=interval, duration_seconds=duration,
                      attempts=0, accepted=0, incomplete=0, rows=0, reasons={}, categories={},
                      bytes_start=size, bytes_end=size)
        previous = self.reports
        self.reports = [report] + previous[:LIMIT-1]
        try:
            self._save()
        except OSError:
            self.reports, self.deadline = previous, None
            raise

    def checkpoint(self, kind, records):
        r = self.active
        if kind in ATTEMPTS:
            r['attempts'] += 1
        if kind == 'read':
            r['accepted'] += 1
            r['rows'] += len(records)
            for row in records:
                category = row['type']
                _increment(r['categories'], category if category in BY_LABEL else 'OTHER')
        elif kind in REASONS:
            _increment(r['reasons'], kind)
            if kind == 'incomplete':
                r['incomplete'] += 1
        r['bytes_end'] = self.history.path.lstat().st_size
        self._save()

    def finish(self, status, reason=None, unknown_end=False):
        r = self.active
        self.deadline = None
        r.update(status=status, ended_at=None if unknown_end else stamp(time.time()))
        if reason:
            _increment(r['reasons'], reason)
        if not unknown_end:
            try:
                r['bytes_end'] = self.history.path.lstat().st_size
            except OSError:
                pass  # Keep the last known size.
        try:
            self._save()
        except OSError:
            # The prior durable checkpoint is still active. Do not advertise
            # successful completion while waiting for a future save or restart.
            r['status'] = 'interrupted'
            r['reasons'].setdefault('storage', 1)
            raise

    def _public(self, r):
        remaining = None
        if r['duration_seconds'] and r['status'] == 'active':
            remaining = max(0, math.ceil(self.deadline - time.monotonic()))
        return dict(copy.deepcopy(r), remaining_seconds=remaining)

    def view(self):
        rows = [self._public(r) for r in self.reports]
        return dict(active=rows[0] if self.active else None, recordings=rows, now=stamp(time.time()))

    def export(self, ident):
        return next((self._public(r) for r in self.reports if r['id'] == ident), None)
