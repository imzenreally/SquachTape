"""Host annotations only. Manager.lock serializes this file and Store item edits."""
import json
import os
import re
import stat
import tempfile
import time
from datetime import datetime, timezone

from .parser import ADDRESS

MAX_ENTRIES = 4096
MAX_HISTORY = 1024
MAX_BYTES = 8 * 1024 * 1024
MAX_ID = 2**53 - 1
FIELDS = {'disposition', 'expires_at', 'item_id', 'evidence', 'updated_at'}


def instant(value):
    if isinstance(value, str) and re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)', value):
        try:
            base, _, fraction = value.removesuffix('Z').removesuffix('+00:00').partition('.')
            return datetime.fromisoformat(base).replace(
                microsecond=int(fraction.ljust(6, '0')), tzinfo=timezone.utc)
        except ValueError:
            pass
    raise ValueError('UTC ISO timestamp required')


def stamp(now):
    return now.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def key(row):
    if not isinstance(row, dict) or not all(
            isinstance(v, str) and 1 <= len(v) <= 128 and v.isprintable() and v.strip() and '\ufffd' not in v
            for v in (row.get('type'), row.get('mac'))):
        raise ValueError('Exact observed type and address required')
    return row['type'], row['mac']


def validate(pair, values):
    if not isinstance(values, dict) or set(values) != FIELDS:
        raise ValueError('Invalid trust fields')
    choice = values['disposition']
    if choice not in ('trusted', 'known', 'unknown', 'watch', 'muted'):
        raise ValueError('Invalid disposition')
    if choice in ('trusted', 'known') and not ADDRESS.fullmatch(pair[1]):
        raise ValueError('Positive trust requires a canonical received address')
    item = values['item_id']
    if item is not None and (type(item) is not int or not 1 <= item <= MAX_ID):
        raise ValueError('Invalid inventory ID')
    evidence = values['evidence']
    if not isinstance(evidence, str) or len(evidence) > 512 or not evidence.replace('\n', '').isprintable():
        raise ValueError('Use up to 512 printable evidence characters or newlines')
    at = instant(values['updated_at'])
    expires = values['expires_at']
    if expires is not None and (choice != 'trusted' or instant(expires) <= at):
        raise ValueError('Only trusted entries can have a future expiry')


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate key')
    return result


def decode(raw):
    doc = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    if not isinstance(doc, dict) or set(doc) != {'revision', 'entries', 'history'}:
        raise ValueError
    rev, rows, history = doc['revision'], doc['entries'], doc['history']
    if (type(rev) is not int or not 1 <= rev <= MAX_ID or
            not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ENTRIES or
            not isinstance(history, list) or not 1 <= len(history) <= MAX_HISTORY):
        raise ValueError
    entries = {}
    for row in rows:
        pair = key(row)
        if pair in entries or set(row) != FIELDS | {'type', 'mac'}:
            raise ValueError
        values = {k: row[k] for k in FIELDS}
        validate(pair, values)
        entries[pair] = values
    expected = entries.copy()
    previous = None
    batch = set()
    minimum_commits = 0
    for event in history:
        pair = key(event)
        if set(event) != {'type','mac','at','before','after'} or pair not in entries:
            raise ValueError
        before, after = event['before'], event['after']
        validate(pair, after)
        at = instant(event['at'])
        if (after != expected[pair] or event['at'] != after['updated_at'] or
                (previous is not None and at > previous)):
            raise ValueError
        if before is not None:
            validate(pair, before)
            if instant(before['updated_at']) > at:
                raise ValueError
        # Equal clock readings can span multiple commits, but a single
        # commit has one timestamp and at most 255 distinct targets.
        if at != previous or pair in batch or len(batch) == 255:
            minimum_commits += 1
            batch.clear()
        batch.add(pair)
        expected[pair] = before
        previous = at
    if minimum_commits > rev:
        raise ValueError
    # Replaying an untruncated log backwards must leave an empty ledger.
    if len(history) < MAX_HISTORY or rev * 255 <= MAX_HISTORY:
        if rev > len(history) or any(value is not None for value in expected.values()):
            raise ValueError
    return rev, entries, history


class Trust:
    def __init__(self, directory):
        self.path = directory / 'trust.json'
        self.last_seen = None
        self.revision = 0

    def _load(self):
        parent = self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise OSError('Unsafe trust directory')
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if self.revision:
                raise OSError('Missing trust file')
            return 0, {}, []
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_nlink != 1 or info.st_mode & 0o077):
                raise OSError('Unsafe trust file')
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise OSError('Oversize trust file')
        try:
            result = decode(raw)
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise OSError('Invalid trust file') from exc
        if result[0] < self.revision:
            raise OSError('Trust revision regressed')
        self.revision = result[0]
        return result

    def _save(self, revision, entries, history):
        rows = [dict(values, type=t, mac=m) for (t,m), values in entries.items()]
        raw = json.dumps(dict(revision=revision, entries=rows, history=history),
                         ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if len(raw) > MAX_BYTES:
            raise ValueError('Trust file size limit reached')
        tmp = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        try:
            with tmp:
                tmp.write(raw)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.path)
        except BaseException:
            os.unlink(tmp.name)
            raise
        self.revision = revision

    def guard_item(self, data, delete):
        ident = data.get('id')
        if type(ident) is not int:
            return
        _, entries, _ = self._load()
        if any(v['item_id'] == ident for v in entries.values()):
            if delete:
                raise RuntimeError('Unlink trust entries first')
            # Compare binding with Store even for unbinding a formerly exact item.
            return ident

    def access(self, store, current, data=None):
        revision, entries, history = self._load()
        seconds = time.time()
        now = datetime.fromtimestamp(seconds, timezone.utc)
        if ((self.last_seen and now < self.last_seen) or
                (history and now < instant(history[0]['at']))):
            raise RuntimeError('Host clock moved backwards; trust withheld until it catches up')
        self.last_seen = now
        at = stamp(now)
        if data is not None:
            required = {'revision', 'targets', 'disposition'}
            if (not required <= set(data) <= required | {'item_id','expected_item','expires_at','evidence'} or
                    type(data['revision']) is not int or not 0 <= data['revision'] <= MAX_ID):
                raise ValueError('Invalid trust fields or revision')
            if data['revision'] != revision or revision == MAX_ID:
                raise RuntimeError('Trust revision conflict; reload before editing')
            if data.get('item_id') is not None:
                if not isinstance(data.get('expected_item'), dict):
                    raise ValueError('Full expected_item snapshot required for inventory links')
            elif 'expected_item' in data:
                raise ValueError('expected_item requires a non-null item_id')
            targets = data['targets']
            if not isinstance(targets, list) or not 1 <= len(targets) <= 255:
                raise ValueError('Choose 1 to 255 targets')
            changes = []
            seen = set()
            for target in targets:
                pair = key(target)
                if set(target) != {'type','mac'} or pair in seen or (pair not in current and pair not in entries):
                    raise ValueError('Choose distinct exact observations or existing entries')
                seen.add(pair)
                before = entries.get(pair)
                old = before or {}
                after = dict(disposition=data['disposition'], updated_at=at,
                             expires_at=data.get('expires_at'), item_id=data.get('item_id', old.get('item_id')),
                             evidence=data.get('evidence', old.get('evidence', '')))
                validate(pair, after)
                entries[pair] = after
                changes.append(dict(target, at=at, before=before, after=after))
            if len(entries) > MAX_ENTRIES:
                raise ValueError('Trust entry limit reached')
            revision += 1
            history = (changes + history)[:MAX_HISTORY]

        if any(v['item_id'] is not None for v in entries.values()):
            with store.open(seconds, readonly=True) as db:
                items = {r['id']: dict(r) for r in db.execute('SELECT * FROM items')}
            if data is not None and data.get('item_id') is not None:
                expected = data['expected_item']
                actual = items.get(data['item_id'])
                if actual is not None:
                    actual['verified'] = bool(actual['verified'])  # Store.view JSON shape
                # Inventory edits share Manager.lock through the atomic save.
                # Python equality alone conflates true, 1 and 1.0.
                if actual != expected or any(type(expected[k]) is not type(v) for k, v in actual.items()):
                    raise RuntimeError('Inventory item changed; reload and confirm the link again')
            for (typ, mac), values in entries.items():
                if values['item_id'] is not None:
                    item = items.get(values['item_id'])
                    if item is None or item['type'] not in (None, typ) or item['mac'] not in (None, mac):
                        raise ValueError('Missing or incompatible inventory item')
        if data is not None:
            self._save(revision, entries, history)
        rows = []
        for (typ, mac), values in entries.items():
            expiry = values['expires_at']
            expired = expiry is not None and instant(expiry) <= now
            rows.append(dict(values, type=typ, mac=mac, expired=expired,
                             effective='unknown' if expired else values['disposition']))
        return dict(revision=revision, now=at, entries=rows, history=history,
                    board=dict(available=False, verified=False, writes=False))
