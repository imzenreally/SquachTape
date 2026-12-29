"""Pinned read-only compact stations (r2 and frozen-LOG r3). No management negotiation or fallback."""
import re
import secrets
import time

from .sqm_wire import COMPACT_BUILDS, FROZEN_PROFILES, ProtocolError, office_response, validate_command

# station-r2 source/include/state.h detectionTypeName; not enum spellings.
_TYPES = ('UNKNOWN', 'FLOCK', 'AXON', 'META', 'SKIMMER', 'RAVEN', 'AIRTAG',
          'DRONE', 'ALPR', 'CAMERA', 'SAMSUNG_TAG', 'GOOGLE_TAG', 'TILE', 'RING',
          'DEAUTH', 'EVIL TWIN', 'IBEACON', 'HACKER', 'LORAWAN', 'MY ALERT', 'LISTENER')


REASONS = frozenset(('complete','log_growth','count_change','identity','summary_change',
    'extra_protocol','extra_tail','extra_fragment','extra_cr','extra_binary',
    'extra_sdk','extra_numeric','extra_space','extra_bracket',
    'session','silence','debug_only','truncated','framing','crc_field','malformed_crc',
    'crc','frame_with_extra','frame_or_fields','locked','deadline','timeout','connection','consistency',
    'row_loss','unknown_ignore','other'))
STAGES = ('station','summary','join','row','final_station','final_summary','publish')


def _require(ok, code='consistency'):
    if not ok:
        raise ProtocolError('Inconsistent compact snapshot', code)


def _key(row):
    # Render the engine bytes exactly as detection.cpp logDump (%02x).
    # Do not parse, repair or case-fold the received LOG address.
    mac = row['mac']
    return _TYPES[row['kind']], ':'.join(mac[i:i+2].lower() for i in range(0, 12, 2))


def _project(row, state):
    flags = row['flags']
    unknown = state['ignores'] is None
    _require(row['count'] == state['count'], 'count_change')
    _require(bool(flags & 128) == unknown)
    watched = (state['radio'] == ('B' if row['channel'] == 0 else 'W')
               and state['watch'] == row['mac'])
    _require(bool(flags & 16) == watched)
    _require(not flags & 4 or state['ignores'])
    _require(not flags & 32 or state['snoozes'])
    # Escape nonprinting bytes, including newlines, without interpreting HTML.
    vendor = ''.join(chr(b) if 32 <= b <= 126 else f'\\x{b:02X}' for b in row['vendor'])
    _require(not re.search(r'[0-9a-f]{12}|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', vendor, re.I))
    extra = dict(vendor=vendor, board_type_code=row['kind'], board_channel=row['channel'],
                 board_first_seen_raw=row['first'], board_restored=bool(flags & 2),
                 board_confidence=row['confidence'], board_watched=watched,
                 board_watchable=bool(flags & 8), board_writable=bool(flags & 8))
    if not unknown:
        extra.update(board_ignored=bool(flags & 4), board_snoozed=bool(flags & 32))
        if flags & 32:
            extra.update(board_snooze_always=bool(flags & 64), board_snooze_remaining_ms=row['remaining'])
    return extra


class Reader:
    def __init__(self, transport, expected_station):
        self._profile = getattr(transport, 'profile', None)
        if (self._profile not in COMPACT_BUILDS or type(expected_station) is not str
                or not re.fullmatch('[0-9A-F]{32}', expected_station)):
            raise ValueError('Explicit compact profile and station pin required')
        self.transport = transport
        self._pin = expected_station
        self.health = dict(attempts=0, verified=0, partial=0, failed=0, pages_ok=0,
                           pages_failed=0, retries=0, recovered=0, last_ms=0)

    def _live(self):
        _require(self.transport.profile == self._profile and getattr(self.transport, 'connected', True), 'connection')
        _require(time.monotonic() < self._deadline, 'deadline')

    def _call(self, suffix=None):
        self._live()
        challenge = secrets.token_hex(16).upper()
        _require(challenge not in self._used)
        self._used.add(challenge)
        command = (f'SQD1 {challenge}' if suffix is None else
                   f'SQD2 {challenge} {self.transport._r2_boot} {suffix}')
        request = validate_command(command, self._profile)
        started = time.monotonic()
        try:
            raw = self.transport.request(command)
        finally:
            self.health['request_ms'] = max(0, int((time.monotonic()-started)*1000))
        self._live()
        return office_response(request, raw.encode() if isinstance(raw, str) else raw)

    def _summary(self, prefix=''):
        self.stage = prefix + 'station'
        board, boot = self._call()
        _require(board == self._pin and getattr(self.transport, '_r2_boot', boot) == boot, 'session')
        # Continuity guard, not authority: re-probe every time. A different
        # session requires an explicit new transport, never a retry/rebind.
        self.transport._r2_boot = boot
        self.stage = prefix + 'summary'
        return self._call('S')

    def _scan(self, records, state):
        expected = {(r['type'], r['mac']): r for r in records}
        _require(len(expected) == len(records), 'identity')
        if self._profile in FROZEN_PROFILES:
            _require(len(records) == state['count'], 'count_change')
        else:
            _require(len(records) <= state['count'], 'count_change')
        if len(records) < state['count']:
            # Insertions since LOG invalidate the row set. Caller still has to
            # re-probe the station and confirm the entire summary on time.
            return {}
        extras, suppression, snoozed = {}, {}, set()
        ignore_classes = {}
        retries = 0
        self.stage = 'row'
        for index in range(state['count']):
            damaged = None
            try:
                for attempt in range(2):
                    try:
                        row = self._call(f'R {index}')
                        valid = True
                    except ProtocolError as exc:
                        if exc.code != 'r2_row_crc' or not hasattr(exc, 'damaged'):
                            raise
                        self._live()
                        self.health['crc_events'] = self.health.get('crc_events', 0) + 1
                        row, valid = exc.damaged, False
                    # Apply all contradiction checks BEFORE allowing a retry.
                    # A new nonce and CRC cannot rehabilitate different data.
                    key = _key(row)
                    _require(key in expected, 'identity')
                    if self._profile in FROZEN_PROFILES:
                        # logDump gives restored precedence over active. Watch
                        # and suppression remain live, not part of this join.
                        log = expected[key]
                        flags = row['flags']
                        status = 'KEPT' if flags & 2 else ('here' if flags & 1 else 'gone')
                        _require((row['rssi'], row['hits'], status) ==
                                 (log['rssi'], log['hits'], log['state']))
                    _require(damaged is None or row == damaged, 'crc')
                    extra = _project(row, state)
                    mac, bits = row['mac'], row['flags'] & 0x64
                    _require(suppression.setdefault(mac, bits) == bits)
                    if state['ignores'] is not None:
                        # ignore_list.cpp indexOf compares both byte orders.
                        # Rejection only: never use this class for LOG joins,
                        # snoozes, watch checks or deriving a row's ignored bit.
                        address = bytes.fromhex(mac)
                        group = min(address, address[::-1])
                        ignored = bool(bits & 4)
                        _require(ignore_classes.setdefault(group, ignored) == ignored)
                        _require(sum(ignore_classes.values()) <= state['ignores'])
                    if bits & 32:
                        snoozed.add(mac)
                        _require(len(snoozed) <= state['snoozes'])
                    if valid:
                        extras[key] = extra
                        self.health['pages_ok'] += 1
                        self.health['recovered'] += attempt
                        break
                    if attempt or retries >= 3:
                        # A frozen detection set must be complete. The outer
                        # exception handler counts this failed row exactly once.
                        _require(self._profile not in FROZEN_PROFILES, 'row_loss')
                        self.health['pages_failed'] += 1
                        break  # withhold damaged row; confirm summary independently
                    damaged = row
                    retries += 1
                    self.health['retries'] += 1
                del expected[key]
            except (RuntimeError, OSError, ValueError, TypeError, KeyError):
                self.health['pages_failed'] += 1
                raise
        return extras

    def read(self, records):
        start = time.monotonic()
        self._deadline = start + 15
        self._used = set()  # worker and transport also enforce lifetime uniqueness
        self.health['attempts'] += 1
        outcome = 'failed'
        reason = 'other'
        self.stage = 'station'
        try:
            state = self._summary()
            self.stage = 'join'
            extras = self._scan(records, state)
            final = self._summary('final_')
            _require(final['count'] == state['count'], 'count_change')
            _require(final == state, 'summary_change')
            self.stage = 'publish'
            partial = len(extras) != state['count'] or state['ignores'] is None
            board = dict(available=True, verified=True, station_verified=True, writes=False,
                         build=COMPACT_BUILDS[self._profile], partial=partial, matched_count=len(extras),
                         settings={k: state[k] for k in ('alert_filter', 'autoquiet')},
                         ignore_count=state['ignores'], snooze_count=state['snoozes'], ignore_capacity=64,
                         watch_active=state['radio'] != 'N', watch_radio={'B':'ble','W':'wifi'}.get(state['radio']),
                         vendor_available=any(e['vendor'] for e in extras.values()))
            self._live()
            outcome = 'partial' if partial else 'verified'
            reason = ('log_growth' if len(records) < state['count'] else
                      'row_loss' if len(extras) < state['count'] else
                      'unknown_ignore' if partial else 'complete')
            return board, extras
        except (RuntimeError, OSError, ValueError, TypeError, KeyError) as exc:
            code = getattr(exc, 'code', None)
            if isinstance(exc, TimeoutError): reason = 'timeout'
            elif isinstance(exc, OSError): reason = 'connection'
            elif type(code) is str and code in REASONS: reason = code
            return dict(available=False, verified=False, station_verified=False, writes=False,
                        locked=getattr(exc, 'code', None) == 'locked', build=COMPACT_BUILDS[self._profile]), {}
        finally:
            self.health.update(reason=reason, stage=self.stage)
            self.health['diag_'+reason] = self.health.get('diag_'+reason, 0) + 1
            self.health[outcome] += 1
            self.health['last_ms'] = max(0, int((time.monotonic() - start) * 1000))
            self._deadline = 0