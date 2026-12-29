"""Loopback HTTP API and computer-only state. Python standard library only."""
from . import analytics
from .recordings import ID, Recordings
from collections import Counter
import csv
import copy
import io
import ipaddress
import json
import os
import re
import sqlite3
from .collection import ClockRegression, DAYS, Store
from pathlib import Path
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from .parser import parse_log, parse_who
from .sqm import Adapter
from .workspace import Workspace
from .trust import Trust
from .live_hour import LiveHour
from .sqm_wire import PROFILE, COMPACT_BUILDS, FROZEN_PROFILES, ProtocolError
from .classifier_info import confidence_for, info_for

CAPABILITIES = {
    'protocol': 'stock-WHO-LOG', 'read_log': True, 'board_writes': False,
    'ignored_state': False, 'watched_state': False, 'alert_settings': False,
    'canonical_device_ids': False,
    'reason': 'Stock v1.56.0 exposes no reviewed management capability. Ignore, Watch and alert settings cannot be read or changed here. Local aliases never suppress alerts.'
}


MONITOR_INTERVAL = 30
MONITOR_LEASE = 45
CLOCK_ERROR = 'Host clock precedes retained history. Read withheld until time catches up.'


def _refusal(result):
    # Never surface debug lines, partial row contents or unbounded parser input.
    known = ('Unterminated LOG row; response may be truncated',
             'Malformed or duplicate LOG row', 'Multiple LOG declarations received')
    codes = {'log_unterminated_row': 'Unterminated LOG row', 'log_bad_row': 'Malformed LOG row',
             'log_duplicate_row': 'Duplicate LOG row', 'log_row_sequence': 'Invalid row order',
             'log_bad_count': 'Invalid LOG count', 'log_multiple_counts': 'Multiple LOG declarations',
             'log_duplicate_header': 'Duplicate header', 'log_header_order': 'Unexpected header order',
             'log_missing_header': 'Missing header', 'log_missing_count': 'Missing LOG declaration',
             'log_count_mismatch': 'LOG row count mismatch'}
    reason = next((codes[w] for w in result['warnings'] if w in codes), None)
    if not reason:
        reason = next((w for w in known if w in result['warnings']), None)
    if not reason:
        count = result['declared_rows']
        if count is None:
            reason = 'Missing LOG declaration'
        elif len(result['records']) != count:
            reason = 'LOG row count mismatch'
        else:
            reason = 'Missing header or noncontiguous LOG indices'
    return 'LOG incomplete or refused. ' + reason + '. Previous good records retained.'


class Manager:
    def __init__(self, state_dir, transport_factory=None, management_profile=None, retention_days=DAYS,
                 *, office_station=None, **history_options):
        if office_station is not None:
            if management_profile is not None:
                raise ValueError('Office reads and management are mutually exclusive')
            if type(office_station) is not str or not re.fullmatch('[0-9A-F]{32}', office_station):
                raise ValueError('Expected uppercase 32-digit hexadecimal station')
        self._office_station = office_station
        self._vendor_cache = {}
        self._usb_health = {}
        self._office_reader = None
        self._office = None
        self._office_pending = False
        if management_profile not in (None, PROFILE):
            raise ValueError('Unsupported management profile')
        self.management_profile = management_profile
        self.adapter = None
        self.management_outcome = None
        self.state_dir = Path(state_dir).expanduser()
        self.history = Store(self.state_dir, retention_days=retention_days, **history_options)
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(directory).st_uid != os.getuid():
                raise OSError('State directory must belong to the current user')
            os.fchmod(directory, 0o700)
        finally:
            os.close(directory)
        self.alias_file = self.state_dir / 'aliases.json'
        self.aliases = {}
        if self.alias_file.exists():
            data = json.loads(self.alias_file.read_text())
            if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
                raise ValueError('Invalid local aliases file; preserve and repair it manually')
            self.aliases = data
        self.workspace = Workspace(self.state_dir)
        self.trust = Trust(self.state_dir)
        self.live_hour = LiveHour()
        self.recordings = Recordings(self.history)
        self.deadline_timer = None

        self.running = False
        self.interval = 60
        self.timer = None
        self.collect_error = None
        self.collect_status = 'off'
        self.collect_last = None
        self.last_event = None
        self.factory = transport_factory
        self.transport = None
        self.lock = threading.RLock()
        self.job = None
        self.monitor_job = False
        self.monitor_until = None
        self.last_attempt = None
        self.busy = False
        self.shutting_down = False
        self.records = []
        self.identity = None
        self.last_received = None
        self.source = 'none'
        self.error = None
        self.locked = False
        self.result = dict(declared_rows=None, complete=False, warnings=[])

    def monitor(self):
        with self.lock:
            now = time.monotonic()
            if (self.shutting_down or self.management_profile or self.locked
                    or self.source not in ('none', 'usb') or not self.transport
                    or not self.transport.connected):
                status = 'unavailable'
            elif self.running or self.recordings.active:
                status = 'collecting'
            else:
                # A heartbeat may extend an in-flight lease, never resurrect
                # expired or superseded work after a collector has stopped.
                if not self.monitor_job or (self.monitor_until is not None and now < self.monitor_until):
                    self.monitor_until = now + MONITOR_LEASE
                status = 'busy' if self.busy else 'monitoring'
                due = self.last_attempt is None or now - self.last_attempt >= MONITOR_INTERVAL
                old = self.last_received is None or time.time() - self.last_received >= MONITOR_INTERVAL
                if not self.busy and due and old:
                    try:
                        self.monitor_job = True
                        self.start('refresh')
                    except RuntimeError:
                        self.monitor_job = False
                        status = 'unavailable'
            return dict(status=status, interval_seconds=MONITOR_INTERVAL)

    def _can_start(self):
        return bool(not (self.running or self.management_profile or self.shutting_down
                         or (self.busy and not self.monitor_job))
                    and self.source != 'snapshot' and self.transport and self.transport.connected)

    def collection_view(self):
        with self.lock:
            now = time.time()
            view = self.history.view(now)
            view['types'] = sorted(set(view['types']) | {r['type'] for r in self.records})
            status = self.collect_status
            if view['clock_behind'] or (self.last_received is not None and now < self.last_received):
                return dict(view, running=self.running, can_start=False, interval_seconds=self.interval,
                            status='error', error=CLOCK_ERROR)
            if self.running:
                if not self.transport.connected:
                    status = 'disconnected'
                elif self.collect_last is not None and now - self.collect_last > 60:
                    status = 'stale'
            return dict(view, running=self.running, can_start=self._can_start(),
                        interval_seconds=self.interval, status=status, error=self.collect_error)

    def health_view(self):
        with self.lock:
            now = time.time()
            view = self.history.health(now)
            reasons = []
            if self.source == 'snapshot':
                status = 'snapshot'
                reasons.append('Offline snapshot; no collection.')
            elif view['clock_behind'] or (self.last_received is not None and now < self.last_received):
                status = 'error'
                reasons.append(CLOCK_ERROR)
            elif self.collect_status == 'error':
                status = 'error'
                reasons.append(self.collect_error or 'Collector stopped unexpectedly.')
            elif self.collect_status == 'disconnected' or (self.running and not self.transport.connected):
                status = 'disconnected'
                reasons.append('Stock transport disconnected.')
            elif not self.running:
                status = 'off'
                reasons.append('Collection is off.')
            else:
                if self.collect_error:
                    reasons.append(self.collect_error)
                if view['accepted'] < view['attempts']:
                    reasons.append('Some reads were not accepted in the last 24 hours.')
                if self.collect_last is None:
                    status = 'stale'
                    reasons.append('No accepted read since collection started.')
                elif now - self.collect_last > 60:
                    status = 'stale'
                    reasons.append('Last accepted read is more than 60 seconds old.')
                elif now < self.collect_last:
                    status = 'error'
                    reasons.append('Host clock precedes the last accepted read.')
                else:
                    status = 'degraded' if reasons else 'ok'
            for name in ('raw','session'):
                if view[name + '_count'] >= view[name + '_limit']:
                    reasons.append(name.capitalize() + ' history at capacity; oldest entries rotate.')
            return dict(view, status=status, reasons=reasons)

    def _current_pairs(self):
        return {(r['type'], r['mac']) for r in self.records} if self.source in ('usb','snapshot') else set()

    def trust_view(self, data=None):
        with self.lock:
            view = self.trust.access(self.history, self._current_pairs(), data)
            view['board'], _ = self._board_view()
            return view

    def item_change(self, data, delete=False):
        with self.lock:
            now = time.time()
            linked = self.trust.guard_item(data, delete)
            if linked is not None:
                with self.history.open(now, readonly=True) as db:
                    row = db.execute('SELECT type,mac FROM items WHERE id=?', (linked,)).fetchone()
                if row is None or tuple(row) != (data.get('type'), data.get('mac')):
                    raise RuntimeError('Unlink trust entries before changing inventory targets')
            self.history.item_change(now, data, delete, self._current_pairs())

    def _cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def recording_start(self, data):
        with self.lock:
            if not self._can_start():
                raise RuntimeError('Requires idle, connected stock session and stopped collector')
            self.recordings.begin(data)
            try:
                self.collect_start(data['interval_seconds'])
            except Exception:
                if self.recordings.active:
                    self._finish_recording('interrupted', 'schedule')
                raise

    def recording_stop(self, data):
        with self.lock:
            if set(data) != {'id'} or not isinstance(data['id'], str) or not ID.fullmatch(data['id']):
                raise ValueError('Recording id required')
            if not self.recordings.active or self.recordings.active['id'] != data['id']:
                raise RuntimeError('Recording is no longer active')
            self.collect_stop()
            if self.collect_status == 'error':
                raise OSError('Recording could not be stopped cleanly')

    def _arm_deadline(self):
        delay = self.recordings.deadline - time.monotonic()
        def expire():
            with self.lock:
                if timer is self.deadline_timer and not self._expire_recording():
                    self._arm_deadline()  # Early wakeup; never shorten a run.
        timer = threading.Timer(max(0, delay), expire)
        timer.daemon = True
        self.deadline_timer = timer
        try:
            timer.start()
        except RuntimeError:
            self._schedule_failed()
            raise RuntimeError('Could not schedule recording deadline') from None

    def _expire_recording(self):
        deadline = self.recordings.deadline
        if deadline is None or time.monotonic() < deadline:
            return False
        self._event('stop', 'Recording duration reached', reason='completed')
        return True

    def _finish_recording(self, status, reason=None):
        if self.deadline_timer:
            self.deadline_timer.cancel()
            self.deadline_timer = None
        try:
            self.recordings.finish(status, reason)
        except OSError:
            self._clear_board()
            self.collect_status = 'error'
            self.collect_error = 'Report checkpoint failed. Collection stopped.'

    def _event(self, kind, detail, records=None, now=None, *, reason=None):
        # A normal stop ends sampling, not the accepted frozen LOG. Never
        # promote a pending read or retain separately sampled legacy rows.
        if kind == 'disconnect' or (kind == 'stop' and not (
                reason in (None, 'completed') and not self.busy and not self._office_pending
                and getattr(self.transport, 'profile', None) in FROZEN_PROFILES
                and self._office is not None and self._office_live())):
            self._clear_board()
        if reason != 'completed' and self._expire_recording():
            return False
        ok = self._history_event(kind, detail, records, now)
        if ok is False:
            self._clear_board()
        if not self.recordings.active:
            return ok
        if not ok:
            self.running = False
            self._cancel_timer()
            reason = 'clock' if self.collect_error == CLOCK_ERROR else 'storage'
            self._finish_recording('interrupted', reason)
        elif kind in ('stop', 'disconnect'):
            if kind == 'disconnect':
                reason = 'disconnect'
            if reason == 'completed':
                self._finish_recording('completed')
            else:
                self._finish_recording('interrupted' if reason else 'stopped', reason)
        else:
            try:
                self.recordings.checkpoint(kind, records)
            except OSError:
                self._clear_board()
                self.running = False
                self._cancel_timer()
                self._finish_recording('interrupted', 'storage')
                self.collect_status = 'error'
                self.collect_error = 'Report checkpoint failed. Collection stopped.'
                return False
        return ok

    def _history_event(self, kind, detail, records=None, now=None):
        if not self.running:
            return
        try:
            now = time.time() if now is None else now
            if self.last_received is not None and now < self.last_received:
                raise ClockRegression(CLOCK_ERROR)
            self.history.record(now, kind, detail, records)
        except ClockRegression:
            # Do not invent an attempt timestamp. Existing timers can recover;
            # never let a failed start, stop or disconnect arm another read.
            if kind in ('start', 'stop', 'disconnect'):
                self.running = False
                self._cancel_timer()
            self.collect_status = 'error'
            self.collect_error = CLOCK_ERROR
            self.error = CLOCK_ERROR
            return False
        except (sqlite3.Error, OSError, ValueError, OverflowError):
            self.running = False
            self._cancel_timer()
            self.collect_status = 'error'
            self.collect_error = 'History could not be saved. Collection stopped.'
            return False
        self.last_event = now
        if kind == 'read':
            self.collect_last = now
            self.collect_status = 'running'
            self.collect_error = None
        elif kind in ('locked', 'incomplete', 'error', 'gap'):
            self.collect_status = 'stale'
            self.collect_error = detail
        elif kind in ('stop', 'disconnect'):
            self.running = False
            self._cancel_timer()
            self.collect_status = 'off' if kind == 'stop' else 'disconnected'
            self.collect_error = None if kind == 'stop' else detail
        return True

    def collect_start(self, interval):
        if type(interval) is not int or not 15 <= interval <= 3600:
            raise ValueError('Interval must be 15–3600 whole seconds')
        with self.lock:
            if not self._can_start():
                raise RuntimeError('Requires idle, connected stock session and stopped collector')
            self.running = True
            self.interval = interval
            self.collect_status = 'running'
            self.collect_error = self.collect_last = None
            self._event('start', 'Stock collection every %d seconds' % interval)
            if not self.running:
                raise OSError('History unavailable')
            if self.recordings.deadline is not None:
                self._arm_deadline()
            if self.monitor_job:
                # Let the outstanding command drain. Its worker hands off to a
                # separate first collector read only if still running then.
                self.monitor_until = None
                return
            try:
                self.start('refresh')
            except Exception:
                self._event('disconnect', 'Cannot start refresh; stopped')
                raise

    def collect_stop(self):
        with self.lock:
            self._event('stop', 'Collection stopped', reason='shutdown' if self.shutting_down else None)

    def _schedule_failed(self):
        detail = 'Could not schedule refresh; collection stopped.'
        self._event('stop', detail, reason='schedule')
        if self.collect_status == 'off':
            self.collect_status = 'error'
            self.collect_error = detail

    def _schedule(self):
        # The ordinary refresh job owns all I/O. Timers can only request it.
        self._cancel_timer()
        due = time.time() + self.interval
        timer = threading.Timer(self.interval, lambda: self._tick(timer, due))
        timer.daemon = True
        self.timer = timer
        try:
            timer.start()
        except RuntimeError:
            self._schedule_failed()

    def _tick(self, timer, due):
        with self.lock:
            if timer is not self.timer or not self.running or self._expire_recording():
                return
            if not self.transport.connected:
                self._event('disconnect', 'Transport lost; stopped without reconnect')
                return
            if time.time() - due > self.interval:
                self._event('gap', 'Scheduled interval missed; no backfill')
            if self.running and not self.busy:
                try:
                    self.start('refresh')
                except RuntimeError:
                    self._event('disconnect', 'Refresh unavailable; stopped')

    def load_snapshot(self, text, who=None):
        result = parse_log(text)
        if not result['complete']:
            raise ValueError('Snapshot LOG is incomplete or locked; refusing to present it as a complete read')
        with self.lock:
            self._clear_board()
            self.records = result['records']
            self.result = result
            self.identity = parse_who(who or '')
            self.source = 'snapshot'
            self.last_received = None  # A file import has no known capture timestamp.

    def _clear_board(self, *, refreshing=False):
        if not refreshing or not self._office_live():
            self._vendor_cache.clear()
        self._office = None
        self._office_pending = False

    def _age(self):
        now = time.time()
        if (self.last_received is None or now < self.last_received or
                (self.last_event is not None and now < self.last_event)):
            return None
        return now - self.last_received

    def _office_live(self):
        age = self._age()
        return (self.source == 'usb' and not self.shutting_down and not self.locked
                and not self.error and self.transport and self.transport.connected
                and age is not None and age <= 60)

    def _board_view(self):
        if self.busy and self._office_pending:
            return dict(available=False, verified=False, writes=False), {}
        if self._office is not None and self._office[0] is self.records and self._office_live():
            _, board, extras = self._office
            return copy.deepcopy(board), extras
        if self._office is not None:
            self._clear_board()
        return dict(available=False, verified=False, writes=False), {}

    def _remember_vendors(self, board, extras):
        # Reader pins station, session and boot across verified exchanges.
        # Never carry a label through a missing/ambiguous stock key, or
        # substitute one for a currently matched row (even a blank vendor).
        counts = Counter((r['type'], r['mac'].lower()) for r in self.records)
        keep = {}
        for r in self.records:
            key = r['type'], r['mac']
            if counts[r['type'], r['mac'].lower()] != 1:
                continue
            if key in extras:
                vendor = extras[key].get('vendor', '')
                if board['vendor_available'] and vendor.strip():
                    keep[key] = (self.last_received, vendor, self._office_reader)
            elif board.get('partial') is True and key in self._vendor_cache:
                stamp, vendor, reader = self._vendor_cache[key]
                if reader is self._office_reader and 0 <= time.time() - stamp <= 60:
                    keep[key] = (stamp, vendor, reader)
        self._vendor_cache = keep

    def _last_known(self, board, extras):
        if board.get('build') in COMPACT_BUILDS.values():
            self._vendor_cache.clear()
            return []
        if not board['verified'] or board.get('partial') is not True or self.busy:
            return []
        now = time.time()
        history = []
        for r in self.records:
            key = r['type'], r['mac']
            if key not in self._vendor_cache or key in extras:
                continue
            stamp, vendor, reader = self._vendor_cache[key]
            if reader is not self._office_reader or not 0 <= now - stamp <= 60:
                del self._vendor_cache[key]
            else:
                history.append(dict(row=r['row'], vendor=vendor, received=stamp))
        return history

    def _row_view(self, record, extras):
        row = dict(record, alias=self.aliases.get(record['mac'], ''),
                   local=self.workspace.local(record['mac']))
        extra = extras.get((record['type'], record['mac']))
        if extra:
            row.update(extra)
        row['confidence_info'] = confidence_for(
            dict(confidence=row['board_confidence']) if 'board_confidence' in row else row)
        row['type_info'] = info_for(row)
        return row

    def view(self):
        with self.lock:
            connected = self.transport is not None and self.transport.connected
            age = self._age()
            status = 'disconnected'
            if self.busy and self.source == 'none':
                status = 'connecting'
            elif self.source == 'snapshot':
                status = 'snapshot'
            elif connected:
                status = 'stale' if self.error or age is None or age > 60 else 'live'
            capabilities = dict(CAPABILITIES)
            management = None
            if self.management_profile:
                fresh = bool(self.adapter and self.adapter.ready and status == 'live' and not self.busy)
                capabilities.update(protocol='SQM1', board_writes=fresh,
                                    ignored_state=bool(self.adapter and self.adapter.state),
                                    watched_state=bool(self.adapter and self.adapter.state),
                                    alert_settings=bool(self.adapter and self.adapter.state),
                                    canonical_device_ids=bool(self.adapter and self.adapter.boot),
                                    reason=('Reviewed-profile opt-in selected; writes require fresh capabilities, acknowledgement and independent read-back. Watch is session-only. Ignore is MAC-global and reverse-compatible. Local aliases never suppress alerts.' if fresh else
                                            'SQM1 opt-in selected but management writes are blocked. Connect/refresh explicitly for fresh validated capabilities and state; no automatic retry.'))
                management = dict(profile=self.management_profile, ready=fresh,
                                  boot=self.adapter.boot if self.adapter else None,
                                  state=copy.deepcopy(self.adapter.state) if self.adapter else None,
                                  board_capabilities=copy.deepcopy(self.adapter.caps) if self.adapter else None,
                                  outcome=copy.deepcopy(self.management_outcome),
                                  consistency='LIST page-consistent only; inter-page mutation can skip records. STATE per-module; snooze expiry best-effort. Counts are records, not unique devices or owners.')
            board, extras = self._board_view()
            if board['verified']:
                capabilities.update(ignored_state=board['ignore_count'] is not None, watched_state=True, alert_settings=True,
                                    reason='Verified office board, read-only. Local labels never suppress alerts.')
            elif self._office_station:
                capabilities['reason'] = 'Office board details unavailable. Board writes are disabled.'
            return dict(board=board, status=status, connected=bool(connected), busy=self.busy,
                        board_refreshing=self.busy and self._office_pending,
                        last_known=self._last_known(board, extras),
                        usb_health=dict(self._usb_health) if connected and not self.shutting_down else {},
                        configured=self.factory is not None, source=self.source,
                        identity=self.identity, last_received=self.last_received,
                        age_seconds=age, stale_after_seconds=60,
                        locked=self.locked, error=self.error,
                        declared_rows=self.result['declared_rows'],
                        complete=self.result['complete'], warnings=list(self.result['warnings']),
                        capabilities=capabilities, management=management,
                        alias_scope='Computer-only label for the exact received address; not a stable board device identity; does not suppress alerts.',
                        saved_filters=copy.deepcopy(self.workspace.data['filters']),
                        workspace_scope='Dashboard-host local; exact received addresses only, which may rotate. Hiding never suppresses board alerts.',
                        records=[self._row_view(r, extras) for r in self.records])

    def _read_cancelled(self, recording):
        with self.lock:
            if self.monitor_job:
                return (self.monitor_until is None or time.monotonic() >= self.monitor_until
                        or self.running or self.shutting_down or self.locked
                        or self.source == 'snapshot' or not self.transport.connected)
            return recording is not None and self._recording_ended(recording)

    def _refresh(self, recording=None):
        if self.management_profile:
            self.adapter.refresh()
            self._publish_management()
            return
        if self._read_cancelled(recording):
            return
        who = parse_who(self.transport.request('WHO'))
        if who is None:
            raise RuntimeError('WHO not acknowledged; no fresh LOG accepted')
        if self._read_cancelled(recording):
            return
        result = parse_log(self.transport.request('LOG'))
        with self.lock:
            if self._read_cancelled(recording):
                return
            if not result['complete']:
                # A refusal describes this attempt; only an accepted read proves unlock.
                self.live_hour.note(False)
                self.locked = self.locked or result['locked']
                self.error = ('Board locked: unlock on the device, then refresh.' if result['locked']
                              else _refusal(result))
                if not self.monitor_job:
                    self._event('locked' if result['locked'] else 'incomplete', self.error)
                # Do not attach a failed count to the retained previous snapshot.
                return
            received = time.time()
            records = result['records']
            if self.running:
                if not self._event('read', '%d LOG rows' % len(records), records, received):
                    self.live_hour.note(False)
                    return  # Never publish WHO, LOG or receipt time from a failed transaction.
            elif ((self.last_received is not None and received < self.last_received)
                  or self.history.clock_behind(received)):
                self.error = CLOCK_ERROR
                self.live_hour.note(False)
                return
            self.live_hour.note(True)
            self.records = records
            self.identity = who  # Identity belongs to accepted records, never a refused refresh.
            self.result = result
            self.last_received = received
            self.source = 'usb'
            self.error = None
            self.locked = False

            if not (self._office_pending and who['board'] == 'cyd-next' and self._office_live()):
                return
        self._enrich(records, recording)

    def _enrich(self, records, recording):
        # The accepted stock transaction stands alone. Never hold the manager
        # lock across I/O or hand mutable history rows to the optional reader.
        snapshot = None
        profile = getattr(self.transport, 'profile', None)
        compact = profile in COMPACT_BUILDS
        refused_locked = False
        try:
            if self._office_reader is None:
                if compact:
                    from .office_r2 import Reader
                else:
                    from .office_read import Reader
                self._office_reader = Reader(self.transport, self._office_station)
            board, extras = self._office_reader.read(copy.deepcopy(records))
            refused_locked = compact and board.get('locked') is True
            if not refused_locked and board.get('build') == COMPACT_BUILDS.get(profile, 'office-r1'):
                snapshot = self._public_board(board, extras)
        except Exception:
            pass  # A private reader failure is not a stock LOG failure.
        try:
            health = getattr(self._office_reader, 'health', None)
            keys = ('attempts', 'verified', 'partial', 'failed', 'pages_ok',
                    'pages_failed', 'retries', 'recovered', 'last_ms')
            if compact:
                from .office_r2 import REASONS, STAGES
                keys += ('crc_events','request_ms') + tuple('diag_'+x for x in sorted(REASONS))
            counters = {k: health[k] for k in keys if type(health) is dict
                        and type(health.get(k)) is int and health[k] >= 0}
            if compact and type(health) is dict:
                for key, allowed in [('reason', REASONS), ('stage', STAGES)]:
                    if type(health.get(key)) is str and health[key] in allowed:
                        counters[key] = health[key]
        except Exception:
            counters = {}
        with self.lock:
            if not self.shutting_down:
                if compact:
                    counters['unit'] = 'rows'
                    self._vendor_cache.clear()
                    if refused_locked and self.records is records:
                        self.locked = True
                        self.error = 'Board locked: unlock on the device, then refresh.'
                        self._office = None
                self._usb_health = counters
            if (self._office_pending and self.records is records and self._office_live()
                    and not self._read_cancelled(recording)):
                if snapshot is not None and not compact:
                    self._remember_vendors(*snapshot)
                self._office = (records, *snapshot) if snapshot is not None else None

    @staticmethod
    def _public_board(board, extras):
        if (board['available'] is not True or board['verified'] is not True
                or board['station_verified'] is not True or board['writes'] is not False
                or board['build'] not in ('office-r1', *COMPACT_BUILDS.values())):
            return
        compact = board['build'] in COMPACT_BUILDS.values()
        unknown = compact and board['ignore_count'] is None and board['snooze_count'] is None
        if compact and (board['matched_count'] != len(extras) or len(extras) > 64
                        or (unknown and board.get('partial') is not True)):
            return
        # Project public fields only, never wire IDs or diagnostics.
        summary = {key: board[key] for key in (
            'available', 'verified', 'writes', 'build', 'station_verified',
            'ignore_count', 'watch_active', 'matched_count', 'vendor_available')}
        summary['settings'] = {k: board['settings'][k] for k in ('alert_filter', 'autoquiet')}
        if (type(summary['matched_count']) is not int
                or (not unknown and type(summary['ignore_count']) is not int)
                or any(type(summary[k]) is not bool for k in ('watch_active', 'vendor_available'))
                or any(type(v) is not int for v in summary['settings'].values())):
            return
        for key in ('ignore_capacity', 'snooze_count'):
            if key in board:
                if key == 'snooze_count' and unknown:
                    summary[key] = None
                    continue
                if type(board[key]) is not int or board[key] < 0:
                    return
                summary[key] = board[key]
        if 'watch_radio' in board:
            if board['watch_radio'] not in (None, 'ble', 'wifi', 'BLE', 'WiFi', 'WIFI'):
                return
            summary['watch_radio'] = board['watch_radio']
        if type(board.get('partial')) is bool:
            summary['partial'] = board['partial']
        # Report firmware capability flags as observations only. They are
        # never consulted by the management authorization path.
        fields = dict(vendor=str, board_confidence=int, board_ignored=bool, board_watched=bool,
                      board_snoozed=bool, board_watchable=bool, board_writable=bool,
                      board_type_code=int, board_snooze_remaining_ms=int, board_snooze_always=bool)
        if compact:
            fields.update(board_channel=int, board_first_seen_raw=int, board_restored=bool)
            if (not unknown and not (0 <= summary['ignore_count'] <= 64 and summary['snooze_count'] <= 32)
                    or summary['settings']['alert_filter'] not in (0, 1, 2)
                    or summary['settings']['autoquiet'] not in (0, 5, 10)):
                return
        labels = {}
        for pair, values in extras.items():
            if compact and (not 0 <= values['board_channel'] <= 255
                            or not 0 <= values['board_first_seen_raw'] <= 4294967295
                            or type(values['board_restored']) is not bool
                            or unknown and ('board_ignored' in values or 'board_snoozed' in values)):
                return
            if any(type(values[k]) is not typ for k, typ in fields.items() if k in values):
                return
            vendor = values.get('vendor', '')
            if (not vendor.isprintable() or re.search(
                    r'(?:[0-9a-f]{16}|(?:d:[0-9]+:|i:|w:(?:ble|wifi):)[0-9a-f]{12})', vendor, re.I)):
                return
            if (not 0 <= values.get('board_confidence', 0) <= 2
                    or not 0 <= values.get('board_type_code', 0) <= 20
                    or not 0 <= values.get('board_snooze_remaining_ms', 0) <= 14400000):
                return
            labels[pair] = {k: values[k] for k in fields if k in values}
        return summary, labels

    def _publish_management(self):
        with self.lock:
            self.records = copy.deepcopy(self.adapter.records)
            self.identity = dict(board=self.adapter.caps['board'], version=self.adapter.caps['firmware'])
            self.result = dict(declared_rows=len(self.records), complete=True, warnings=[
                'LIST pages are not an atomic entire-log snapshot; counts are records, not unique devices.'])
            self.last_received = self.adapter.last_read
            self.source = 'sqm1'
            self.error = None
            self.locked = False

    def start_mutation(self, payload):
        with self.lock:
            if not self.management_profile:
                raise PermissionError(CAPABILITIES['reason'])
            if self.shutting_down or self.busy or not self.view()['capabilities']['board_writes']:
                raise RuntimeError('Management blocked; explicit fresh read required')
            self.adapter.validate_mutation(payload)
            self.busy = True
            self.management_outcome = dict(outcome='pending', message='Awaiting acknowledgement and independent read-back. Not confirmed.')
            self.job = threading.Thread(target=self._mutate, args=(copy.deepcopy(payload),), daemon=True)
            self.job.start()

    def _mutate(self, payload):
        try:
            outcome = self.adapter.mutate(payload)
            with self.lock:
                self.management_outcome = outcome
                if outcome['outcome'] == 'confirmed':
                    self._publish_management()
                else:
                    self.error = outcome['message']
                    self.locked = outcome.get('code') == 'locked'
        except Exception as exc:
            with self.lock:
                self.adapter.ready = False
                self.locked = isinstance(exc, ProtocolError) and exc.code == 'locked'
                self.error = str(exc)
                self.management_outcome = dict(outcome='not_sent', message='Preflight refused; no mutation sent: ' + str(exc))
        finally:
            with self.lock:
                self.busy = False

    def start(self, action):
        with self.lock:
            if self.shutting_down or self.busy:
                raise RuntimeError('Another connection/read operation is active')
            if action == 'connect':
                if self.factory is None:
                    raise ValueError('No transport configured. Restart with --ssh-host or --local-serial.')
                if self.transport is not None and self.transport.connected:
                    raise RuntimeError('Already connected; use Refresh without reopening USB')
            elif action == 'refresh':
                if self.transport is None or not self.transport.connected:
                    raise RuntimeError('Not connected; connect explicitly first')
            elif action != 'disconnect':
                raise ValueError('Unsupported action')
            self._clear_board(refreshing=action == 'refresh')
            if action != 'refresh':
                self._office_reader = None
                self._usb_health = {}
            if action in ('connect', 'refresh') and not self.management_profile:
                self._office_pending = self._office_station is not None
                self.last_attempt = time.monotonic()
            self.busy = True
            if self.running:
                self._cancel_timer()
                if action != 'refresh':
                    self._event('disconnect', 'Session ended; collection stopped')
            self.job = threading.Thread(target=self._run, args=(action, self.recordings.active), daemon=True)
            try:
                self.job.start()
            except RuntimeError:
                self.busy = False
                self.job = None
                self._clear_board()
                if self.running:
                    self._schedule_failed()
                raise RuntimeError('Could not start worker') from None

    def _recording_ended(self, recording):
        with self.lock:
            return recording is not self.recordings.active or self._expire_recording()

    def _run(self, action, recording=None):
        try:
            if action == 'disconnect':
                if self.transport:
                    self.transport.close()
            else:
                if action == 'connect':
                    if self.transport:
                        self.transport.close()
                    self.transport = self.factory()
                    if getattr(self.transport, 'profile', None) in COMPACT_BUILDS and not self._office_station:
                        raise ValueError('Compact reader requires an explicit station pin')
                    self.transport.connect()
                    if self.management_profile:
                        self.adapter = Adapter(self.transport)
                self._refresh(recording)
        except Exception as exc:
            with self.lock:
                if self._read_cancelled(recording):
                    return  # Late failures are no fresher than late LOG rows.
                # Worker exceptions may contain private paths or payload fragments.
                if not self.management_profile and action in ('connect', 'refresh'):
                    self.live_hour.note(False)
                self.error = (str(exc) if self.management_profile else
                              'Stock %s failed. Check worker, connection and permissions.' % action)
                if isinstance(exc, ProtocolError) and exc.code == 'locked':
                    self.locked = True
                if not self.monitor_job:
                    self._event('error', 'Read failed; no LOG accepted')
                if self.adapter:
                    self.adapter.ready = False
        finally:
            with self.lock:
                self.busy = False
                self._office_pending = False
                if self._office is None:
                    self._vendor_cache.clear()
                handoff = self.monitor_job
                self.monitor_job = False
                if self.running:
                    if not self.transport.connected:
                        self._event('disconnect', 'Transport lost; stopped without reconnect')
                    elif handoff:
                        if not self._expire_recording():
                            try:
                                self.start('refresh')
                            except RuntimeError:
                                if self.running:
                                    self._schedule_failed()
                    else:
                        self._schedule()

    def set_alias(self, mac, alias):
        if not isinstance(mac, str) or not isinstance(alias, str) or len(alias) > 80 or any(ord(c) < 32 for c in alias):
            raise ValueError('Alias must be text of at most 80 characters without control characters')
        with self.lock:
            if mac not in {r['mac'] for r in self.records}:
                raise ValueError('Choose an exact received address from the current records')
            updated = dict(self.aliases)
            if alias.strip():
                updated[mac] = alias.strip()
            else:
                updated.pop(mac, None)
            fd, temp = tempfile.mkstemp(prefix='.aliases-', dir=str(self.state_dir))
            try:
                with os.fdopen(fd, 'w') as file:
                    json.dump(updated, file, ensure_ascii=True)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temp, self.alias_file)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
            self.aliases = updated  # No optimistic persistence before replace succeeds.

    def update_workspace(self, addresses, changes):
        with self.lock:
            if not isinstance(addresses, list) or not 1 <= len(addresses) <= 100 or not all(isinstance(a, str) for a in addresses):
                raise ValueError('Select 1–100 exact received addresses')
            if len(set(addresses)) != len(addresses) or not set(addresses) <= {r['mac'] for r in self.records}:
                raise ValueError('Choose distinct exact received addresses from current records')
            self.workspace.update(addresses, changes)

    def save_filter(self, name, value):
        with self.lock:
            self.workspace.save_filter(name, value)

    def selected_view(self, rows):
        with self.lock:
            if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
                raise ValueError('Select 1–100 current received rows')
            chosen = set()
            for row in rows:
                if not isinstance(row, dict) or set(row) != {'row', 'mac'} or type(row['row']) is not int or not isinstance(row['mac'], str):
                    raise ValueError('Exact received row and address required')
                pair = (row['row'], row['mac'])
                if pair in chosen: raise ValueError('Duplicate selection')
                chosen.add(pair)
            view = self.view()
            records = [r for r in view['records'] if (r['row'], r['mac']) in chosen]
            if len(records) != len(chosen): raise ValueError('Selection changed; select current rows again')
            view.pop('saved_filters', None)  # Unrelated workspace queries are not record exports.
            view.update(records=records, export_scope='selected received rows', selected_rows=len(records), retained_rows=len(view['records']))
            return view

    def shutdown(self):
        with self.lock:
            self.shutting_down = True
            self._clear_board()
            self._usb_health = {}
            self.collect_stop()
            job = self.job
        if job and job.is_alive():
            job.join(timeout=50)
        if self.transport:
            self.transport.close()


def csv_export(view):
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    fields = ['row', 'id', 'type', 'mac', 'rssi', 'hits', 'confidence', 'confidence_label', 'state', 'when', 'local_alias', 'local_notes', 'local_tags', 'local_pinned', 'local_hidden', 'address_valid', 'ignored', 'matched_ignore_id', 'ignore_scope', 'watched', 'watch_id', 'snoozed', 'source', 'status']
    writer.writerow(fields)
    def safe(value):
        # Spreadsheet formula injection protection on all received text, not just aliases.
        if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value
    for row in view['records']:
        record = dict(row, local_alias=row['alias'], confidence_label=row['confidence_info']['label'], source=view['source'], status=view['status'])
        local = row.get('local', {})
        record.update(local_notes=local.get('notes', ''), local_tags=', '.join(local.get('tags', [])),
                      local_pinned=local.get('pinned', False), local_hidden=local.get('hidden', False))
        writer.writerow([safe(record.get(field, '')) for field in fields])
    return output.getvalue().encode('utf-8')


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer normally does a reverse DNS lookup. Only numeric IPv4 is allowed.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, fmt, *args):
        pass  # No addresses or aliases in application request logs.

    def send(self, status, body, content_type='application/json; charset=utf-8', filename=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=True).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if filename:
            self.send_header('Content-Disposition', 'attachment; filename="' + filename + '"')
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, write=False):
        expected = self.server.authority
        if self.headers.get_all('Host', []) != [expected]:
            self.close_connection = True
            self.send(403, {'error': 'Use the exact server URL printed at startup'})
            return False
        if self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site'):
            self.close_connection = True
            self.send(403, {'error': 'Cross-site request rejected'})
            return False
        origins = self.headers.get_all('Origin', [])
        if (write or origins) and origins != ['http://' + expected]:
            self.close_connection = True
            self.send(403, {'error': 'Exact local Origin required for state changes'})
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        app = self.server.manager
        if self.path.partition('?')[0] == '/api/analytics':
            choices = {'/api/analytics?hours=' + str(h): h for h in (1, 6, 24, 168, 720)}
            if self.path not in choices:
                self.send(400, {'error': 'One hours value required: 1, 6, 24, 168 or 720'})
                return
            try:
                with app.lock:
                    view = analytics.report(app.history, choices[self.path])
            except (sqlite3.Error, OSError, ValueError, OverflowError):
                self.send(500, {'error': 'Local history unavailable'})
                return
            self.send(200, view)
        elif self.path == '/api/live-hour':
            with app.lock:
                view = app.live_hour.report()
            self.send(200, view)
        elif self.path == '/api/trust':
            try:
                view = app.trust_view()
            except RuntimeError as exc:
                self.send(409, {'error': str(exc)})
            except (OSError, sqlite3.Error, ValueError):
                self.send(500, {'error': 'Local trust or inventory unavailable'})
            else:
                self.send(200, view)
        elif self.path == '/api/recordings':
            with app.lock:
                view = app.recordings.view()
            self.send(200, view)
        elif self.path.partition('?')[0] == '/api/recordings/export':
            ident = self.path.partition('?id=')[2]
            if not ID.fullmatch(ident) or self.path != '/api/recordings/export?id=' + ident:
                self.send(400, {'error': 'One recording id required'})
                return
            with app.lock:
                report = app.recordings.export(ident)
            if report is None:
                self.send(404, {'error': 'Unknown recording'})
            else:
                self.send(200, report, filename='recording-' + ident + '.json')
        elif self.path in ('/api/collection', '/api/health'):
            try:
                view = app.health_view() if self.path == '/api/health' else app.collection_view()
            except (sqlite3.Error, OSError):
                self.send(500, {'error': 'Local history unavailable'})
                return
            self.send(200, view)
        elif self.path in ('/api/state', '/api/export.json'):
            view = app.view()
            if self.path == '/api/export.json':
                view.pop('saved_filters', None)
            self.send(200, view, filename='squachwatch-records.json' if self.path.endswith('.json') else None)
        elif self.path == '/api/export.csv':
            self.send(200, csv_export(app.view()), 'text/csv; charset=utf-8', 'squachwatch-records.csv')
        elif self.path == '/assets/squachwatch.png':
            self.send(200, (Path(__file__).parent / 'static/assets/squachwatch.png').read_bytes(), 'image/png')
        elif self.path in ('/assets/fonts/Orbitron.ttf', '/assets/fonts/VT323.ttf', '/assets/fonts/ShareTechMono.ttf'):
            fonts = {'/assets/fonts/Orbitron.ttf': 'Orbitron.ttf',
                     '/assets/fonts/VT323.ttf': 'VT323.ttf',
                     '/assets/fonts/ShareTechMono.ttf': 'ShareTechMono.ttf'}
            self.send(200, (Path(__file__).parent / 'static/assets/fonts' / fonts[self.path]).read_bytes(), 'font/ttf')
        elif self.path in ('/', '/app.js', '/style.css'):
            names = {'/': ('index.html', 'text/html; charset=utf-8'),
                     '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                     '/style.css': ('style.css', 'text/css; charset=utf-8')}
            name, kind = names[self.path]
            self.send(200, (Path(__file__).parent / 'static' / name).read_bytes(), kind)
        else:
            self.send(404, {'error': 'Not found'})

    def do_POST(self):
        if not self.allowed(write=True):
            return
        if 'Transfer-Encoding' in self.headers or self.headers.get_all('Content-Type', []) != ['application/json']:
            self.close_connection = True
            self.send(415, {'error': 'Bounded application/json required'})
            return
        try:
            if len(self.headers.get_all('Content-Length', [])) != 1:
                raise ValueError('One Content-Length required')
            raw_length = self.headers['Content-Length']
            if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length)>5:
                raise ValueError('Invalid body length')
            length = int(raw_length)
            if not 0 < length <= (65535 if self.path == '/api/trust' else 8192):
                raise ValueError('Invalid body size')
            def unique(pairs):
                obj = dict(pairs)
                if len(obj) != len(pairs):
                    raise ValueError('Duplicate JSON key')
                return obj
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Incomplete JSON body')
            data = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
            if not isinstance(data, dict):
                raise ValueError('Expected JSON object')
            if self.path == '/api/trust':
                try:
                    view = self.server.manager.trust_view(data)
                except (OSError, sqlite3.Error):
                    self.send(500, {'error': 'Local trust or inventory unavailable; reload before retrying'})
                    return
                self.send(200, view)
            elif self.path == '/api/monitor':
                if data:
                    raise ValueError('Expected empty object')
                self.send(200, self.server.manager.monitor())
            elif self.path in ('/api/recordings/start', '/api/recordings/stop'):
                app = self.server.manager
                try:
                    with app.lock:
                        if self.path == '/api/recordings/start':
                            app.recording_start(data)
                        else:
                            app.recording_stop(data)
                        view = app.recordings.view()
                except (OSError, sqlite3.Error):
                    self.send(500, {'error': 'Recording persistence failed; check state before retrying'})
                    return
                self.send(200, view)
            elif self.path in ('/api/collection/start', '/api/collection/stop', '/api/items', '/api/items/delete'):
                app = self.server.manager
                try:
                    with app.lock:
                        if self.path == '/api/collection/start':
                            if set(data) != {'interval_seconds'}:
                                raise ValueError('Only interval_seconds required')
                            app.collect_start(data['interval_seconds'])
                        elif self.path == '/api/collection/stop':
                            if data:
                                raise ValueError('Expected empty object')
                            app.collect_stop()
                        else:
                            app.item_change(data, delete=self.path == '/api/items/delete')
                        view = app.collection_view()
                except (OSError, sqlite3.Error):
                    self.send(500, {'error': 'Local history unavailable; check state before retrying'})
                    return
                self.send(200, view)
            elif self.path == '/api/manage':
                self.server.manager.start_mutation(data)
                self.send(202, {'accepted': True, 'outcome': 'pending', 'message': 'Not confirmed until acknowledgement and read-back'})
            elif self.path == '/api/workspace':
                if set(data) != {'addresses', 'changes'}:
                    raise ValueError('Only addresses and changes accepted')
                self.server.manager.update_workspace(data['addresses'], data['changes'])
                self.send(200, self.server.manager.view())
            elif self.path == '/api/filters':
                if set(data) != {'name', 'filter'}:
                    raise ValueError('Only name and filter accepted')
                self.server.manager.save_filter(data['name'], data['filter'])
                self.send(200, self.server.manager.view())
            elif self.path == '/api/export-selected':
                if set(data) != {'rows', 'format'} or data['format'] not in ('json', 'csv'):
                    raise ValueError('Only rows and json/csv format accepted')
                view = self.server.manager.selected_view(data['rows'])
                if data['format'] == 'csv':
                    self.send(200, csv_export(view), 'text/csv; charset=utf-8', 'squachwatch-selected.csv')
                else:
                    self.send(200, view, filename='squachwatch-selected.json')
            elif self.path == '/api/alias':
                if set(data) != {'mac', 'alias'}:
                    raise ValueError('Only mac and alias fields accepted')
                self.server.manager.set_alias(data['mac'], data['alias'])
                self.send(200, self.server.manager.view())
            elif self.path in ('/api/connect', '/api/refresh', '/api/disconnect'):
                if data:
                    raise ValueError('Connection parameters are CLI-only, not accepted over HTTP')
                self.server.manager.start(self.path.rsplit('/', 1)[1])
                self.send(202, {'accepted': True})
            else:
                self.send(404, {'error': 'Not found'})
        except PermissionError as exc:
            self.send(403, {'error': str(exc)})
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            self.close_connection = True
            self.send(400, {'error': str(exc)})
        except RuntimeError as exc:
            self.send(409, {'error': str(exc)})
        except OSError:
            self.send(500, {'error': 'Local persistence failed; alias not saved'})


def make_server(manager, port=8765, bind='127.0.0.1'):
    address = ipaddress.ip_address(bind)
    private = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
    if not isinstance(address, ipaddress.IPv4Address) or (
            bind != '127.0.0.1' and not any(address in ipaddress.ip_network(n) for n in private)):
        raise ValueError('Bind must be 127.0.0.1 or a specific RFC1918 private IPv4 address')
    server = LocalServer((bind, port), Handler)
    server.manager = manager
    server.authority = bind + ':' + str(server.server_port)
    return server