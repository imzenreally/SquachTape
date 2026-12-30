"""Private dashboard history. All operations serialized by Manager.lock."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
from functools import lru_cache
import os
import sqlite3
import stat
from .classifier_info import BY_LABEL
from .parser import supported_fields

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


SESSIONS, GAP = 100000, 300
LIMITS = {'raw_limit': (ROWS, 100000), 'session_limit': (SESSIONS, 250000),
          'event_limit': (EVENTS, 100000), 'session_gap_seconds': (GAP, 86400)}
ATTEMPTS = ('read', 'incomplete', 'locked', 'error')
EXTENSION = """
CREATE TABLE sessions(type TEXT, mac TEXT, first_seen TEXT, last_seen TEXT,
 reads INTEGER, min_rssi INTEGER, max_rssi INTEGER);
CREATE INDEX session_pair ON sessions(type,mac,last_seen);
CREATE INDEX session_recent ON sessions(last_seen);
CREATE INDEX event_time ON events(at);
CREATE TABLE attempts(at TEXT NOT NULL, accepted INTEGER, incomplete INTEGER, samples INTEGER);
CREATE INDEX attempt_time ON attempts(at);
CREATE INDEX successes ON attempts(at) WHERE accepted=1;
CREATE TABLE hours(at TEXT PRIMARY KEY, accepted INTEGER, incomplete INTEGER, attempts INTEGER, rows INTEGER);
CREATE TABLE history_meta(legacy_success TEXT, legacy_attempt TEXT, raw_evicted INTEGER,
 session_evicted INTEGER, event_evicted INTEGER);
"""


DETAIL_LIMIT = 100000
PAGE_LIMIT = 65536
ANALYTICS = """
CREATE TABLE detail(at TEXT, batch INTEGER, type TEXT, mac TEXT, rssi INTEGER,
 first_pair INTEGER, sample INTEGER);
CREATE INDEX detail_time ON detail(at);
CREATE INDEX detail_batch ON detail(batch);
CREATE TABLE allocation(hour TEXT PRIMARY KEY, at TEXT, pages INTEGER);
"""


def _analytics(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='detail'").fetchone())


def _detail(db, at, records):
    # A separate batch per accepted dump, even on identical host timestamps.
    batch = db.execute('SELECT coalesce(max(batch),0)+1 FROM detail').fetchone()[0]
    pairs, samples = set(), set()
    def entries():
        for r in records:
            pair = (r['type'], r['mac'])
            key = pair + (r['rssi'],)
            yield (at, batch, *key, pair not in pairs, key not in samples)
            pairs.add(pair)
            samples.add(key)
    db.executemany('INSERT INTO detail VALUES(?,?,?,?,?,?,?)', entries())
    excess = db.execute('SELECT count(*) FROM detail').fetchone()[0] - DETAIL_LIMIT
    if excess > 0:
        # Never retain half a dump. Counts in attempts/hours survive this trim.
        db.execute('DELETE FROM detail WHERE batch <= (SELECT batch FROM detail '
                   'ORDER BY batch LIMIT 1 OFFSET ?)', (excess-1,))


def add_history_options(parser):
    for name, (default, maximum) in LIMITS.items():
        parser.add_argument('--' + name.replace('_','-'), type=int, default=default,
                            help=f'1..{maximum}; default {default}')


def history_options(parser, args):
    result = {name: getattr(args, name) for name in LIMITS}
    for name, value in result.items():
        if not 1 <= value <= LIMITS[name][1]:
            parser.error(name + ' outside permitted range')
    return result


def _extended(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='history_meta'").fetchone())


def _last(db, cutoff):
    if not _extended(db):
        return db.execute("""SELECT max(CASE WHEN kind='read' THEN at END),
            max(CASE WHEN kind IN ('read','locked','incomplete','error') THEN at END)
            FROM events WHERE at >= ?""", (cutoff,)).fetchone()
    legacy = db.execute('SELECT legacy_success,legacy_attempt FROM history_meta').fetchone()
    latest = db.execute("""SELECT (SELECT max(at) FROM attempts WHERE accepted=1),
                         (SELECT max(at) FROM attempts)""").fetchone()
    return tuple(max((x for x in pair if x and x >= cutoff), default=None)
                 for pair in zip(legacy, latest))


class ClockRegression(ValueError):
    """Host time is behind a retained timestamp. Never rewrite that history."""


def _clock_behind(db, at):
    # Use indexed maxima, not just the latest event: event rotation, empty
    # successes and restarts must not reset the collection time boundary.
    latest = db.execute('SELECT (SELECT max(at) FROM events), '
                        '(SELECT max(last_seen) FROM observations)').fetchone()
    if any(t and t > at for t in latest):
        return True
    if not _extended(db):
        return False
    extra = db.execute('SELECT (SELECT max(at) FROM attempts), '
                       '(SELECT max(last_seen) FROM sessions), legacy_success, legacy_attempt '
                       'FROM history_meta').fetchone()
    return any(t and t > at for t in extra)


def _hour(at):
    return at[:13] + ':00:00.000000Z'


def _trim(db, table, limit, order):
    # Identifiers are internal constants. Delete only the oldest excess, never OFFSET the full cap.
    excess = db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] - limit
    if excess > 0:
        db.execute(f'DELETE FROM {table} WHERE rowid IN '
                   f'(SELECT rowid FROM {table} ORDER BY {order} LIMIT ?)', (excess,))
    return max(0, excess)


def _expire(db, cutoff):
    db.execute('DELETE FROM detail WHERE at < ?', (cutoff,))
    db.execute('DELETE FROM allocation WHERE hour < ?', (_hour(cutoff),))
    db.execute('DELETE FROM allocation WHERE hour=? AND at<?', (_hour(cutoff),cutoff))
    db.execute('DELETE FROM observations WHERE last_seen < ?', (cutoff,))
    db.execute('DELETE FROM sessions WHERE last_seen < ?', (cutoff,))
    db.execute('DELETE FROM events WHERE at < ?', (cutoff,))
    db.execute('UPDATE history_meta SET legacy_success=NULL WHERE legacy_success < ?', (cutoff,))
    db.execute('UPDATE history_meta SET legacy_attempt=NULL WHERE legacy_attempt < ?', (cutoff,))
    db.execute('DELETE FROM hours WHERE at < ?', (_hour(cutoff),))
    if db.execute('DELETE FROM attempts WHERE at < ?', (cutoff,)).rowcount:
        # Recompute the partially expired hour, including the exact cutoff instant.
        start = _hour(cutoff)
        db.execute('DELETE FROM hours WHERE at=?', (start,))
        db.execute("""INSERT INTO hours SELECT ?,sum(accepted),sum(incomplete),count(*),sum(samples)
                      FROM attempts WHERE at>=? AND at<? GROUP BY substr(at,1,13)""",
                   (start,cutoff,start[:13]+':60'))


def _schema(db):
    return tuple(row[0] for row in db.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"))


@lru_cache(maxsize=3)
def _expected_schema(extended, analytics=False):
    # Compare with SQLite's own rendering, including pre-retention databases.
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(SCHEMA + (EXTENSION if extended else "") + (ANALYTICS if analytics else ""))
        return _schema(db)


def stamp(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class Store:
    def __init__(self, root, retention_days=DAYS, *, raw_limit=None, session_limit=SESSIONS,
                 event_limit=None, session_gap_seconds=GAP):
        if type(retention_days) is not int or not 1 <= retention_days <= 365:
            raise ValueError('retention_days must be an integer from 1 to 365')
        for key, value in dict(raw_limit=ROWS if raw_limit is None else raw_limit,
                               event_limit=EVENTS if event_limit is None else event_limit,
                               session_limit=session_limit, session_gap_seconds=session_gap_seconds).items():
            if type(value) is not int or not 1 <= value <= LIMITS[key][1]:
                raise ValueError('Invalid ' + key)
        self._raw_limit = raw_limit
        self._event_limit = event_limit
        self.session_limit = session_limit
        self.session_gap_seconds = session_gap_seconds
        self.retention_days = retention_days
        self.path = root / 'collection.sqlite3'

    @property
    def raw_limit(self):
        return self._raw_limit or ROWS

    @property
    def event_limit(self):
        return self._event_limit or EVENTS

    def _cutoff(self, now):
        return stamp(now - timedelta(days=self.retention_days).total_seconds())

    def clock_behind(self, now):
        with self.open(now, readonly=True) as db:
            return _clock_behind(db, stamp(now))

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
            db.execute('BEGIN' if readonly else 'BEGIN IMMEDIATE')
            if not readonly and not info.st_size:
                for sql in SCHEMA.split(';'):
                    if sql.strip():
                        db.execute(sql)
            extended = _extended(db)
            analytics = extended and _analytics(db)
            if _schema(db) != _expected_schema(extended, analytics):
                raise sqlite3.DatabaseError('Unrecognized history schema; refusing access')
            if readonly:
                yield db
                return
            if _clock_behind(db, stamp(now)):
                raise ClockRegression('Host clock precedes retained history')
            db.execute('PRAGMA secure_delete=ON')
            db.execute(f'PRAGMA max_page_count={PAGE_LIMIT}')
            if not extended:
                # executescript implicitly commits: keep DDL, expiry and the triggering write atomic.
                last = _last(db, '')
                for sql in EXTENSION.split(';'):
                    if sql.strip():
                        db.execute(sql)
                db.execute('INSERT INTO history_meta VALUES(?,?,0,0,0)', tuple(last))
            if not analytics:
                for sql in ANALYTICS.split(';'):
                    if sql.strip():
                        db.execute(sql)
            _expire(db, self._cutoff(now))
            yield db
            removed = (_trim(db,'observations',self.raw_limit,'last_seen,rowid'),
                       _trim(db,'sessions',self.session_limit,'last_seen,rowid'),
                       _trim(db,'events',self.event_limit,'rowid'))
            if any(removed):
                db.execute("""UPDATE history_meta SET raw_evicted=raw_evicted+?,
                    session_evicted=session_evicted+?, event_evicted=event_evicted+?""", removed)

            at = stamp(now)
            db.execute('INSERT OR REPLACE INTO allocation VALUES(?,?,?)',
                       (_hour(at),at,db.execute('PRAGMA page_count').fetchone()[0]))

    def _sessions(self, db, now, at, signatures):
        pairs = {}
        for typ, mac, rssi, *_ in signatures:
            low, high = pairs.get((typ,mac), (rssi,rssi))
            pairs[typ,mac] = min(low,rssi), max(high,rssi)
        since = stamp(now - self.session_gap_seconds)
        for (typ,mac), (low,high) in pairs.items():
            changed = db.execute("""UPDATE sessions SET last_seen=?, reads=reads+1,
                min_rssi=min(min_rssi,?), max_rssi=max(max_rssi,?) WHERE rowid=(
                SELECT rowid FROM sessions WHERE type=? AND mac=? AND last_seen BETWEEN ? AND ?
                ORDER BY last_seen DESC,rowid DESC LIMIT 1)""", (at,low,high,typ,mac,since,at))
            if not changed.rowcount:
                db.execute('INSERT INTO sessions VALUES(?,?,?,?,1,?,?)', (typ,mac,at,at,low,high))

    def record(self, now, kind, detail, records=None):
        at = stamp(now)
        with self.open(now) as db:
            if records is not None:
                # Identical rows in one dump give no evidence of separate sightings.
                signatures = dict.fromkeys(tuple(row[k] for k in FIELDS) for row in records)
                for sig in signatures:
                    if not supported_fields(*sig):
                        raise ValueError('Unsupported observation fields')
                db.executemany("""INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,1)
                    ON CONFLICT(type,mac,rssi,hits,state,raw_when) DO UPDATE SET
                    last_seen=excluded.last_seen, reads=reads+1""",
                    (sig + (at, at) for sig in signatures))
                self._sessions(db, now, at, signatures)
                if kind == 'read' and records:
                    _detail(db, at, records)
            db.execute('INSERT INTO events VALUES(?,?,?)', (at,kind,detail))
            if kind in ATTEMPTS:
                counts = (int(kind=='read'), int(kind=='incomplete'), len(records) if kind=='read' else 0)
                db.execute('INSERT INTO attempts VALUES(?,?,?,?)', (at,*counts))
                db.execute("""INSERT INTO hours VALUES(?,?,?,1,?) ON CONFLICT(at) DO UPDATE SET
                    accepted=accepted+excluded.accepted, incomplete=incomplete+excluded.incomplete,
                    attempts=attempts+1, rows=rows+excluded.rows""", (_hour(at),*counts))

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
            last = _last(db, cutoff)
            return dict(categories=cats, items=items, last_success=last[0], last_attempt=last[1],
                clock_behind=_clock_behind(db, stamp(now)),
                types=sorted(set(BY_LABEL) | {c['type'] for c in cats}),
                observation_count=sum(c['observations'] for c in cats),
                observations=rows('SELECT type,mac,rssi,hits,state,raw_when AS "when",first_seen,last_seen,reads FROM observations WHERE last_seen >= ? ORDER BY last_seen DESC,rowid DESC LIMIT 100', (cutoff,)),
                events=rows('SELECT * FROM events WHERE at >= ? ORDER BY rowid DESC LIMIT 50', (cutoff,)),
                retention=dict(days=self.retention_days, observations=self.raw_limit, events=self.event_limit))

    def health(self, now):
        cutoff, end = self._cutoff(now), stamp(now)
        with self.open(now, readonly=True) as db:
            success, _ = _last(db, cutoff)
            age = None if not success or success > end else max(0, round(now - _epoch(success), 6))
            raw = db.execute('SELECT count(*) FROM observations WHERE last_seen>=?', (cutoff,)).fetchone()[0]
            result = dict(last_success=success, age_seconds=age, attempts=0, accepted=0, incomplete=0,
                          clock_behind=_clock_behind(db, end),
                          success_pct=None, longest_gap_seconds=None, window_hours=24, raw_count=raw,
                          raw_limit=self.raw_limit, session_count=0, session_limit=self.session_limit,
                          raw_evicted=0, session_evicted=0, event_evicted=0, hourly=[], daily=[], sessions=[])
            if not _extended(db):
                return result
            result.update(db.execute('SELECT raw_evicted,session_evicted,event_evicted FROM history_meta').fetchone())
            result['session_count'] = db.execute('SELECT count(*) FROM sessions WHERE last_seen>=?',
                                                 (cutoff,)).fetchone()[0]
            result['sessions'] = [dict(row) for row in db.execute("""SELECT * FROM sessions
                WHERE last_seen>=? ORDER BY last_seen DESC,rowid DESC LIMIT 50""", (cutoff,))]
            start = stamp(now-86400)
            result['hourly'] = _buckets(db, start, end)
            days = {}
            for hour in _buckets(db, max(cutoff, stamp(now-30*86400)), end):
                key = hour['at'][:10] + 'T00:00:00.000000Z'
                day = days.setdefault(key, dict(at=key,accepted=0,incomplete=0,attempts=0,rows=0))
                for field in ('accepted','incomplete','attempts','rows'):
                    day[field] += hour[field]
            result['daily'] = list(days.values())
            for field in ('accepted','incomplete','attempts'):
                result[field] = sum(hour[field] for hour in result['hourly'])
            if result['attempts']:
                result['success_pct'] = round(100 * result['accepted'] / result['attempts'], 2)
            previous = None
            for row in db.execute('SELECT at FROM attempts WHERE accepted=1 AND at BETWEEN ? AND ? ORDER BY at',
                                  (start,end)):
                current = _epoch(row[0])
                if previous is not None:
                    result['longest_gap_seconds'] = max(result['longest_gap_seconds'] or 0,
                                                        round(current-previous, 6))
                previous = current
            return result


def _epoch(at):
    return datetime.fromisoformat(at.replace('Z','+00:00')).timestamp()


def _buckets(db, start, end):
    # Whole hours use the persisted summary; two partial hours use the indexed ledger.
    first, last = _hour(start), _hour(end)
    def edge(lo, hi):
        return [dict(row) for row in db.execute("""SELECT ? AS at, sum(accepted) AS accepted,
            sum(incomplete) AS incomplete, count(*) AS attempts, sum(samples) AS rows
            FROM attempts WHERE at BETWEEN ? AND ? GROUP BY substr(at,1,13)""", (_hour(lo),lo,hi))]
    if first == last:
        return edge(start,end)
    middle = [dict(row) for row in db.execute('SELECT * FROM hours WHERE at>? AND at<? ORDER BY at',
                                               (first,last))]
    return edge(start,first[:13]+':60') + middle + edge(last,end)