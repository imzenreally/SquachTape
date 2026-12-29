"""Private dashboard history. All operations serialized by Manager.lock."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
from functools import lru_cache
import os
import sqlite3
import stat
from .classifier_info import BY_LABEL

DAYS, ROWS, EVENTS = 30, 10000, 2000
FIELDS = ('type', 'mac', 'rssi', 'hits', 'state', 'when')
SCHEMA = """
CREATE TABLE IF NOT EXISTS observations(
 type TEXT, mac TEXT, rssi INTEGER, hits INTEGER, state TEXT, raw_when TEXT,
 first_seen TEXT, last_seen TEXT, reads INTEGER,
 UNIQUE(type,mac,rssi,hits,state,raw_when));
CREATE INDEX IF NOT EXISTS recent ON observations(last_seen);
CREATE TABLE IF NOT EXISTS events(at TEXT, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS items(
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, name TEXT, type TEXT, mac TEXT, verified INTEGER);
"""


def _schema(db):
    return tuple(row[0] for row in db.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"))


@lru_cache(maxsize=1)
def _expected_schema():
    # Compare with SQLite's own rendering, including pre-retention databases.
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(SCHEMA)
        return _schema(db)


def stamp(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class Store:
    def __init__(self, root, retention_days=DAYS):
        if type(retention_days) is not int or not 1 <= retention_days <= 365:
            raise ValueError('retention_days must be an integer from 1 to 365')
        self.retention_days = retention_days
        self.path = root / 'collection.sqlite3'

    def _cutoff(self, now):
        return stamp(now - timedelta(days=self.retention_days).total_seconds())

    @contextmanager
    def open(self, now, readonly=False):
        # Do not follow symbolic links or change permissions on another file.
        parent = self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise OSError('History directory must be private')
        mode = os.O_RDONLY if readonly else os.O_CREAT | os.O_RDWR
        try:
            fd = os.open(self.path, mode | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except FileNotFoundError:
            if not readonly:
                raise
            with closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(SCHEMA)
                yield db
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise OSError('Unsafe collection file')
            if info.st_mode & 0o077:
                raise OSError('History file must be private')
        finally:
            os.close(fd)
        uri = self.path.absolute().as_uri() + ('?mode=ro' if readonly else '?mode=rw')
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA temp_store=MEMORY')
            if not readonly and not info.st_size:
                db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nCOMMIT;')
            if _schema(db) != _expected_schema():
                raise sqlite3.DatabaseError('Unrecognized history schema; refusing access')
            if readonly:
                db.execute('BEGIN')
                yield db
                return
            db.execute('PRAGMA secure_delete=ON')
            db.execute('PRAGMA max_page_count=32768')
            cutoff = self._cutoff(now)
            db.execute('DELETE FROM observations WHERE last_seen < ?', (cutoff,))
            db.execute('DELETE FROM events WHERE at < ?', (cutoff,))
            yield db

    def record(self, now, kind, detail, records=None):
        at = stamp(now)
        with self.open(now) as db:
            if records is not None:
                # Identical rows in one dump give no evidence of separate sightings.
                signatures = dict.fromkeys(tuple(row[k] for k in FIELDS) for row in records)
                for sig in signatures:
                    if any(isinstance(v, str) and (len(v)>128 or not v.isprintable()) for v in sig) or sig[3] > 2**53-1:
                        raise ValueError('Unsupported observation fields')
                db.executemany("""INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,1)
                    ON CONFLICT(type,mac,rssi,hits,state,raw_when) DO UPDATE SET
                    last_seen=excluded.last_seen, reads=reads+1""",
                    (sig + (at, at) for sig in signatures))
                db.execute('DELETE FROM observations WHERE rowid IN (SELECT rowid FROM observations ORDER BY last_seen DESC,rowid DESC LIMIT -1 OFFSET ?)', (ROWS,))
            db.execute('INSERT INTO events VALUES(?,?,?)', (at,kind,detail))
            db.execute('DELETE FROM events WHERE rowid IN (SELECT rowid FROM events ORDER BY rowid DESC LIMIT -1 OFFSET ?)', (EVENTS,))

    def item_change(self, now, data, delete, current):
        ident = data.get('id')
        if 'id' in data and (type(ident) is not int or not 1 <= ident <= 2**53-1):
            raise ValueError('Positive item id required')
        with self.open(now) as db:
            old = db.execute('SELECT * FROM items WHERE id=?', (ident,)).fetchone()
            if ident and not old:
                raise ValueError('Unknown item')
            if delete:
                if set(data) != {'id'}:
                    raise ValueError('Only item id required')
                db.execute('DELETE FROM items WHERE id=?', (ident,))
                return
            kind, name = data.get('kind'), data.get('name')
            category, mac = data.get('type'), data.get('mac')
            if not isinstance(name,str) or not name.strip() or len(name)>80 or not name.isprintable():
                raise ValueError('Printable name required (1–80 characters)')
            if kind not in ('category','exact','equipment') or (old and kind != old['kind']):
                raise ValueError('Invalid item kind')
            fields = {'name','kind'}
            if ident:
                fields.add('id')
            if kind == 'equipment':
                fields.add('verified')
                if data.get('verified') is not True:
                    raise ValueError('Manual verification required')
            linked = kind == 'exact' or (kind == 'equipment' and ('mac' in data or 'type' in data))
            if linked:
                fields.update(('mac','type'))
            if kind == 'category':
                fields.add('type')
            if set(data) != fields:
                raise ValueError('Incorrect item fields')
            for field in fields.intersection(('mac','type')):
                value = data[field]
                if not isinstance(value,str) or not value.isprintable() or not 1 <= len(value) <= 128:
                    raise ValueError('Invalid target')
            if not old or (old['type'],old['mac']) != (category,mac):
                if linked and (category,mac) not in current and not db.execute(
                        'SELECT 1 FROM observations WHERE type=? AND mac=?',(category,mac)).fetchone():
                    raise ValueError('Choose an exact received pair')
                if kind == 'category' and category not in BY_LABEL and not any(t==category for t,m in current) and not db.execute(
                        'SELECT 1 FROM observations WHERE type=?',(category,)).fetchone():
                    raise ValueError('Unknown category')
            if kind != 'equipment' and db.execute(
                    'SELECT 1 FROM items WHERE kind=? AND type=? AND mac IS ? AND id IS NOT ?',
                    (kind,category,mac,ident)).fetchone():
                raise ValueError('Already watched locally')
            if old:
                db.execute('UPDATE items SET name=?,type=?,mac=? WHERE id=?',(name.strip(),category,mac,ident))
            else:
                if db.execute('SELECT count(*) FROM items').fetchone()[0] >= 200:
                    raise ValueError('Item limit reached')
                db.execute('INSERT INTO items(kind,name,type,mac,verified) VALUES(?,?,?,?,?)',
                           (kind,name.strip(),category,mac,kind=='equipment'))

    def view(self, now):
        with self.open(now, readonly=True) as db:
            cutoff = self._cutoff(now)
            def rows(sql, args=()):
                return [dict(row) for row in db.execute(sql, args)]
            cats = rows("""SELECT type, count(*) observations, count(DISTINCT mac) addresses,
                        min(first_seen) first_seen, max(last_seen) last_seen
                        FROM observations WHERE last_seen >= ? GROUP BY type ORDER BY observations DESC,type""", (cutoff,))
            for cat in cats:
                cat['label'] = 'Find My / AirTag-like' if cat['type']=='AIRTAG' else cat['type']
            items = rows('SELECT * FROM items ORDER BY id')
            for item in items:
                item['verified'] = bool(item['verified'])
            last = db.execute("""SELECT max(CASE WHEN kind='read' THEN at END),
                max(CASE WHEN kind IN ('read','locked','incomplete','error') THEN at END) FROM events WHERE at >= ?""", (cutoff,)).fetchone()
            return dict(categories=cats, items=items, last_success=last[0], last_attempt=last[1],
                types=sorted(set(BY_LABEL) | {c['type'] for c in cats}),
                observation_count=sum(c['observations'] for c in cats),
                observations=rows('SELECT type,mac,rssi,hits,state,raw_when AS "when",first_seen,last_seen,reads FROM observations WHERE last_seen >= ? ORDER BY last_seen DESC,rowid DESC LIMIT 100', (cutoff,)),
                events=rows('SELECT * FROM events WHERE at >= ? ORDER BY rowid DESC LIMIT 50', (cutoff,)),
                retention=dict(days=self.retention_days, observations=ROWS, events=EVENTS))
