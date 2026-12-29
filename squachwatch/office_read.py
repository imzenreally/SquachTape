"""Private station-r1 snapshot enrichment. Never expose wire records or IDs."""
from collections import Counter
import re
import secrets
import time

from .parser import STAMP
from .sqm import REQUIRED, SnapshotReads, device, integer, require
from .sqm_wire import OFFICE_PROFILE, ProtocolError, office_response, validate_command

_BUILD = 'office-r1'
# station-r1 include/state.h: DetectionType and detectionTypeName, not radio guesses.
_TYPES = ('UNKNOWN', 'FLOCK', 'AXON', 'META', 'SKIMMER', 'RAVEN', 'AIRTAG',
          'DRONE', 'ALPR', 'CAMERA', 'SAMSUNG_TAG', 'GOOGLE_TAG', 'TILE', 'RING',
          'DEAUTH', 'EVIL TWIN', 'IBEACON', 'HACKER', 'LORAWAN', 'MY ALERT', 'LISTENER')
_COMMON = {'protocol', 'rid', 'boot', 'kind'}
_FIELDS = {
    'caps': 'board firmware build max_request_bytes max_response_bytes max_page_rows capabilities',
    'settings': 'alert_filter autoquiet',
    'watch': 'id persistence',
    'ignore': 'id type ignore_scope',
    'snooze': 'mac_hex always remaining_ms_at_capture',
    'STATE.begin': 'op consistency',
    'STATE.end': 'op ignore_count snooze_count',
    'LIST.begin': 'op consistency offset captured_count',
    'LIST.end': 'op returned_count next_offset',
    'row': ('offset id mac_hex type type_label vendor rssi hits presence when confidence '
            'watchable writable watched ignored matched_ignore_id ignore_scope snoozed watch_id'),
}


def _enrich(records, rows, state):
    # Render only board bytes, never transform or repair the stock identity.
    stock = Counter((r['type'], r['mac']) for r in records)
    ignores = {r['id'] for r in state['ignores']}
    snoozes = {r['mac_hex']: r for r in state['snoozes']}
    extras = {}
    for row in rows:
        mac = row['mac_hex']
        require(row['type_label'] == _TYPES[row['type_code']], 'Contradictory type')
        require(not re.search(r'[0-9a-f]{16}|(?:d:[0-9]+:|i:|w:(?:ble|wifi):)[0-9a-f]{12}',
                              row['vendor'], re.I), 'Unexpected identifier in vendor')
        require(row['vendor'].isascii() and row['vendor'].isprintable() and
                STAMP.fullmatch(row['when']) and row['hits'] <= 65535 and
                -127 <= row['rssi'] <= 0, 'Invalid row fields')
        require(row['watchable'] == row['writable'] and row['watch_id'] == state['watch']['id'],
                'Inconsistent watch snapshot')
        # An ignore can represent a reverse-compatible address in firmware.
        # Never infer that relationship on the host. Decline ambiguous snapshots.
        direct = 'i:' + mac
        require(row['matched_ignore_id'] == (direct if direct in ignores else None),
                'Unverified ignore address')
        snooze = snoozes.get(mac)
        require(row['snoozed'] == (snooze is not None), 'Inconsistent snooze snapshot')
        upper = ':'.join(mac[i:i+2] for i in range(0, 12, 2))
        keys = {(row['type_label'], spelling) for spelling in (upper, upper.lower())}
        if sum(stock[k] for k in keys) != 1:
            continue
        key = next(k for k in keys if stock[k])
        require(key not in extras, 'Ambiguous detection')
        extras[key] = dict(vendor=row['vendor'], board_confidence=row['confidence'],
                           board_ignored=row['ignored'], board_watched=row['watched'],
                           board_snoozed=row['snoozed'], board_type_code=row['type_code'],
                           board_watchable=row['watchable'], board_writable=row['writable'])
        if snooze is not None:
            extras[key].update(board_snooze_always=snooze['always'],
                               board_snooze_remaining_ms=snooze['remaining_ms_at_capture'])
    return extras


class _Connection:
    # The app may construct a new reader per stock snapshot on the same worker.
    session = boot = None
    rid = 0


class Reader(SnapshotReads):
    """One per persistent office connection; caller serializes with WHO/LOG."""
    def __init__(self, transport, expected_station):
        if type(expected_station) is not str or not re.fullmatch('[0-9A-F]{32}', expected_station):
            raise ValueError('Expected a private uppercase station pin')
        if getattr(transport, 'profile', OFFICE_PROFILE) != OFFICE_PROFILE:
            raise ValueError('Office read profile required')
        self._transport = transport
        self._station = expected_station
        self._connection = vars(transport).setdefault('_office_connection', _Connection())
        self._deadline = 0
        self.health = dict(attempts=0, verified=0, partial=0, failed=0, pages_ok=0,
                           pages_failed=0, retries=0, recovered=0, last_ms=0)

    def _request(self, command):
        request = validate_command(command, OFFICE_PROFILE)
        require(time.monotonic() < self._deadline, 'Office snapshot expired')
        connected = getattr(self._transport, 'connected', None)
        raw = self._transport.request(command)
        require(time.monotonic() < self._deadline, 'Office snapshot expired')
        if connected is True:
            require(self._transport.connected, 'Office transport disconnected')
        return office_response(request, raw.encode('utf-8') if isinstance(raw, str) else raw)

    def call(self, op, *args):
        self._connection.rid += 1
        suffix = 'CAPS' if op == 'CAPS' else ' '.join([self._connection.boot, op, *map(str, args)])
        frames = self._request(f'SQM1 {self._connection.rid} {suffix}')
        self._fields(op, frames)
        return frames

    @staticmethod
    def _fields(op, frames):
        for frame in frames:
            kind = frame['kind']
            schema = op + '.' + kind if kind in ('begin', 'end') else kind
            require(set(frame) == _COMMON.union(_FIELDS[schema].split()), 'Wrong office fields')

    def _negotiate(self):
        caps = self.call('CAPS')[0]
        require(caps['board'] == 'cyd-next' and caps['firmware'] == 'v1.56.0-dirty' and
                caps['build'] == _BUILD, 'Wrong office build')
        for name, value in [('max_request_bytes', 127), ('max_response_bytes', 1024), ('max_page_rows', 8)]:
            require(type(caps[name]) is int and caps[name] == value, 'Wrong office bounds')
        flags = caps['capabilities']
        require(isinstance(flags, dict) and set(flags) == set(REQUIRED) | {'vendor'} and
                all(v is True for v in flags.values()), 'Wrong office capabilities')
        require(self._connection.boot in (None, caps['boot']), 'Management boot changed')
        self._connection.boot = caps['boot']

    def _station_proof(self, previous=None):
        challenge = secrets.token_hex(16).upper()
        require(challenge != previous, 'Repeated station challenge')
        station, session = self._request('SQD1 ' + challenge)
        require(station == self._station and self._connection.session in (None, session),
                'Station changed')
        self._connection.session = session
        return challenge

    def _state(self):
        state = self.read_state()
        for snooze in state['snoozes']:
            remaining = snooze['remaining_ms_at_capture']
            require(remaining == 0 if snooze['always'] else 0 < remaining <= 14400000,
                    'Invalid snooze duration')
        return state

    @staticmethod
    def _confirm(before, after):
        # Compare every validated field except the fresh request number and
        # elapsed countdowns. Retain the initial board-issued timings at capture.
        require(before['settings'] == after['settings'], 'Settings changed')
        for name in ('watch', 'ignores', 'snoozes'):
            old, new = before[name], after[name]
            if name == 'watch':
                old, new = [old], [new]
            require(len(old) == len(new), 'State count changed')
            for left, right in zip(old, new):
                for key, value in left.items():
                    if key == 'remaining_ms_at_capture':
                        require(right[key] <= value, 'Snooze extended')
                    elif key != 'rid':
                        require(right[key] == value, 'State changed')

    def _page(self, offset, count, seen):
        # Same contract as SnapshotReads.read_list; never advance from any
        # bytes of an incomplete response, even its begin/count or next_offset.
        frames = self.call('LIST', offset)
        return self._check_page(frames, offset, count, seen, complete=True)

    def _check_page(self, frames, offset, count, seen, *, complete):
        begin = frames[0]
        require(begin['kind'] == 'begin' and begin['op'] == 'LIST', 'Invalid LIST begin')
        require(begin['consistency'] == 'page' and type(begin['offset']) is int
                and begin['offset'] == offset, 'LIST offset mismatch')
        n = begin['captured_count']
        require(integer(n, 0, 64) and count in (None, n), 'LIST count changed')
        size = min(8, max(0, n - offset))
        end = frames[-1] if frames[-1] and frames[-1]['kind'] == 'end' else None
        page = frames[1:-1] if end else frames[1:]
        if complete:
            require(end and len(page) == size, 'LIST row count mismatch')
        if end:
            require(end['op'] == 'LIST' and type(end['returned_count']) is int
                    and end['returned_count'] == size, 'LIST returned count mismatch')
            next_offset = offset + size if offset + size < n else None
            require(type(end['next_offset']) is type(next_offset) and end['next_offset'] == next_offset,
                    'Invalid LIST next page')
        for i, row in enumerate(page, offset):
            if not complete and row is None:
                continue
            require(row['kind'] == 'row' and type(row['offset']) is int
                    and row['offset'] == i < offset + size, 'LIST row offset mismatch')
            device(row, True)
            require(row['id'] not in seen, 'Duplicate LIST identity')
            seen.add(row['id'])
        return n, [dict(row, type_code=row['type']) for row in page if row is not None]

    def _check_loss(self, exc, offset, count, seen, state):
        # A worker error code alone cannot establish the absence of a
        # contradiction. Inspect surviving frames, never use them for output.
        frames = getattr(exc, 'list_evidence', None)
        require(type(frames) is list and len(frames) <= 10, 'Missing LIST evidence')
        intact = [f for f in frames if f is not None]
        for f in intact:
            require(type(f) is dict and type(f['protocol']) is int and f['protocol'] == 1
                    and type(f['rid']) is int and f['rid'] == self._connection.rid
                    and f['boot'] == self._connection.boot, 'Uncorrelated LIST evidence')
        if intact:
            require(frames[0] is not None, 'Missing LIST begin')
            self._fields('LIST', intact)
            _, rows = self._check_page(frames, offset, count, seen.copy(), complete=False)
            _enrich([], rows, state)

    def _pages(self, records, state):
        count = None
        seen, extras = set(), {}
        damaged = missing = False
        for offset in range(0, 64, 8):
            if count is not None and offset >= count:
                break
            # Reserve time for fresh station + STATE after a loss. An in-flight
            # request may finish late; _request never starts one past budget.
            if damaged and time.monotonic() >= self._deadline - 4:
                missing = True
                break
            try:
                for attempt in range(2):
                    try:
                        count, rows = self._page(offset, count, seen)
                    except ProtocolError as exc:
                        if exc.code != 'office_transmission':
                            raise
                        self._check_loss(exc, offset, count, seen, state)
                        damaged = True
                        if attempt or time.monotonic() >= self._deadline - 4:
                            self.health['pages_failed'] += 1
                            missing = True
                            break
                        self.health['retries'] += 1
                        continue
                    page = _enrich(records, rows, state)
                    require(extras.keys().isdisjoint(page), 'Ambiguous detection')
                    extras.update(page)
                    self.health['pages_ok'] += 1
                    self.health['recovered'] += attempt
                    break
            except (RuntimeError, OSError, ValueError, TypeError, KeyError):
                self.health['pages_failed'] += 1
                raise
        return extras, damaged, missing or not (len(extras) == len(records) == count)

    def read(self, records):
        started = time.monotonic()
        self._deadline = started + 15
        self.health['attempts'] += 1
        outcome = 'failed'
        try:
            challenge = self._station_proof()
            self._negotiate()
            state = self._state()
            extras, damaged, partial = self._pages(records, state)
            if damaged:
                self._station_proof(challenge)
                final = self._state()  # fresh rid, checked against negotiated boot
                self._confirm(state, final)
            watch = state['watch']['id']
            board = dict(available=True, verified=True, station_verified=True, writes=False, build=_BUILD,
                         settings=state['settings'], ignore_count=len(state['ignores']),
                         ignore_capacity=64, snooze_count=len(state['snoozes']), watch_active=watch is not None,
                         watch_radio=watch.split(':')[1] if watch else None,
                         matched_count=len(extras), vendor_available=any(x['vendor'] for x in extras.values()),
                         partial=partial)
            require(time.monotonic() < self._deadline, 'Office snapshot expired')
            outcome = 'partial' if partial else 'verified'
            return board, extras
        except (RuntimeError, OSError, ValueError, TypeError, KeyError):
            # A missing or malformed frame can hide a lock or reset. Keep the
            # connection pins for continuity checks, never an earlier public result.
            return dict(available=False, verified=False, writes=False, build=_BUILD,
                        station_verified=False, settings={}, ignore_count=None, watch_active=None,
                        matched_count=0, vendor_available=False, partial=False), {}
        finally:
            self.health[outcome] += 1
            self.health['last_ms'] = max(0, int((time.monotonic() - started) * 1000))
            self._deadline = 0