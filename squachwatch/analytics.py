"""Read-only UTC receipt analytics. Call under Manager.lock, like Store.health."""
from collections import Counter
import time

from .collection import PAGE_LIMIT, _analytics, _buckets, _epoch, _extended, stamp

WIDTH = {1: 60, 6: 300, 24: 3600, 168: 3600, 720: 86400}
GROUP_LIMIT, SAMPLE_LIMIT = 200, 32


def _series(db, start, end, width):
    if width < 3600:
        source = db.execute("""SELECT substr(at,1,16)||':00.000000Z' AS minute,
            sum(accepted),count(*),sum(samples) FROM attempts WHERE at BETWEEN ? AND ?
            GROUP BY minute ORDER BY minute""", (start,end))
    else:
        source = ((b['at'],b['accepted'],b['attempts'],b['rows']) for b in _buckets(db,start,end))
    buckets = {}
    for at, accepted, attempts, rows in source:
        t = _epoch(at)
        key = stamp(t - t % width)
        b = buckets.setdefault(key, dict(at=key, accepted=0, attempts=0, rows=0))
        b['accepted'] += accepted
        b['attempts'] += attempts
        b['rows'] += rows
    return list(buckets.values())


def _details(db, start, end, result):
    categories, signals = Counter(), Counter()
    groups = {}
    oldest = None
    for at, typ, mac, rssi, first, sample in db.execute("""SELECT at,type,mac,rssi,first_pair,sample
            FROM detail WHERE at BETWEEN ? AND ? ORDER BY at DESC,rowid DESC""", (start,end)):
        oldest = at
        categories[typ] += 1
        signals[rssi] += 1
        key = typ, mac
        if key not in groups:
            if len(groups) == GROUP_LIMIT:
                result['truncated'] = True
                continue
            groups[key] = dict(type=typ, mac=mac, last_seen=at, reads=0,
                               min_rssi=rssi, max_rssi=rssi, samples=[])
        g = groups[key]
        g['first_seen'] = at
        g['reads'] += first
        g['min_rssi'] = min(rssi,g['min_rssi'])
        g['max_rssi'] = max(rssi,g['max_rssi'])
        if sample and len(g['samples']) < SAMPLE_LIMIT:
            g['samples'].append(dict(at=at,rssi=rssi))
    for g in groups.values():
        g['samples'].reverse()
    result['groups'] = list(groups.values())
    result['categories'] = [dict(type=k,rows=n) for k,n in
                            sorted(categories.items(), key=lambda x: (-x[1],x[0]))[:GROUP_LIMIT]]
    result['signals'] = [dict(rssi=k,rows=n) for k,n in sorted(signals.items())]
    if sum(signals.values()) != sum(b['rows'] for b in result['buckets']):
        result.update(truncated=True, coverage_start=oldest)


def _projection(db, cutoff, end):
    # Net page allocation, not row volume. Require at least a day of evidence.
    points = db.execute('SELECT at,pages FROM allocation WHERE at BETWEEN ? AND ? ORDER BY hour',
                        (cutoff,end)).fetchall()
    if len(points) < 2:
        return None
    start, base = points[0]
    last, pages = points[-1]
    days = (_epoch(last) - _epoch(start)) / 86400
    if days >= 1 and pages > base:
        return round(max(0, PAGE_LIMIT-pages) * days / (pages-base), 2)
    return None


def report(store, hours):
    if type(hours) is not int or hours not in WIDTH:
        raise ValueError('Unsupported analytics window')
    now = time.time()
    cutoff, end = store._cutoff(now), stamp(now)
    start = max(cutoff, stamp(now-hours*3600))
    result = dict(hours=hours, now=end, bucket_seconds=WIDTH[hours], buckets=[],
                  categories=[], signals=[], groups=[], today_rows=None, yesterday_rows=None,
                  db_bytes=0, projected_days=None, coverage_start=None, truncated=False)
    with store.open(now, readonly=True) as db:
        result['db_bytes'] = store.path.stat().st_size if store.path.exists() else 0
        if not _extended(db):
            return result
        result['buckets'] = _series(db,start,end,WIDTH[hours])
        result['coverage_start'] = db.execute('SELECT min(at) FROM attempts WHERE at BETWEEN ? AND ?',
                                               (start,end)).fetchone()[0]
        midnight = _epoch(end[:10]+'T00:00:00Z')
        for b in _buckets(db,max(cutoff,stamp(midnight-86400)),end):
            if b['accepted']:
                field = 'today_rows' if b['at'][:10] == end[:10] else 'yesterday_rows'
                result[field] = (result[field] or 0) + b['rows']
        if _analytics(db):
            result['projected_days'] = _projection(db, cutoff, end)
            _details(db,start,end,result)
        elif any(b['rows'] for b in result['buckets']):
            result.update(truncated=True, coverage_start=None)
    return result
