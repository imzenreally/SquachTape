"""Loopback HTTP API and computer-only state. Python standard library only."""
import csv
import copy
import io
import ipaddress
import json
import os
import sqlite3
from .collection import DAYS, Store
from pathlib import Path
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from .parser import parse_log, parse_who
from .sqm import Adapter
from .workspace import Workspace
from .sqm_wire import PROFILE, ProtocolError
from .classifier_info import confidence_for, info_for

CAPABILITIES = {
    'protocol': 'stock-WHO-LOG', 'read_log': True, 'board_writes': False,
    'ignored_state': False, 'watched_state': False, 'alert_settings': False,
    'canonical_device_ids': False,
    'reason': 'Stock v1.56.0 exposes no reviewed management capability. Ignore, Watch and alert settings cannot be read or changed here. Local aliases never suppress alerts.'
}


class Manager:
    def __init__(self, state_dir, transport_factory=None, management_profile=None, retention_days=DAYS):
        if management_profile not in (None, PROFILE):
            raise ValueError('Unsupported management profile')
        self.management_profile = management_profile
        self.adapter = None
        self.management_outcome = None
        self.state_dir = Path(state_dir).expanduser()
        self.history = Store(self.state_dir, retention_days=retention_days)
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

        self.running = False
        self.interval = 60
        self.timer = None
        self.collect_error = None
        self.collect_status = 'off'
        self.collect_last = None
        self.factory = transport_factory
        self.transport = None
        self.lock = threading.RLock()
        self.job = None
        self.busy = False
        self.shutting_down = False
        self.records = []
        self.identity = None
        self.last_received = None
        self.source = 'none'
        self.error = None
        self.locked = False
        self.result = dict(declared_rows=None, complete=False, warnings=[])

    def _can_start(self):
        return bool(not (self.running or self.management_profile or self.busy or self.shutting_down)
                    and self.source != 'snapshot' and self.transport and self.transport.connected)

    def collection_view(self):
        with self.lock:
            now = time.time()
            view = self.history.view(now)
            view['types'] = sorted(set(view['types']) | {r['type'] for r in self.records})
            status = self.collect_status
            if self.running:
                if not self.transport.connected:
                    status = 'disconnected'
                elif self.collect_last is not None and now - self.collect_last > 60:
                    status = 'stale'
            return dict(view, running=self.running, can_start=self._can_start(),
                        interval_seconds=self.interval, status=status, error=self.collect_error)

    def item_change(self, data, delete=False):
        with self.lock:
            current = {(r['type'], r['mac']) for r in self.records} if self.source in ('usb','snapshot') else set()
            self.history.item_change(time.time(), data, delete, current)

    def _cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def _event(self, kind, detail, records=None, now=None):
        if not self.running:
            return
        try:
            self.history.record(time.time() if now is None else now, kind, detail, records)
        except (sqlite3.Error, OSError, ValueError, OverflowError):
            self.running = False
            self._cancel_timer()
            self.collect_status = 'error'
            self.collect_error = 'History could not be saved. Collection stopped.'
            return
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
            try:
                self.start('refresh')
            except Exception:
                self._event('disconnect', 'Cannot start refresh; stopped')
                raise

    def collect_stop(self):
        with self.lock:
            self._event('stop', 'Collection stopped')

    def _schedule_failed(self):
        detail = 'Could not schedule refresh; collection stopped.'
        self._event('stop', detail)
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
            if timer is not self.timer or not self.running:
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
            self.records = result['records']
            self.result = result
            self.identity = parse_who(who or '')
            self.source = 'snapshot'
            self.last_received = None  # A file import has no known capture timestamp.

    def view(self):
        with self.lock:
            connected = self.transport is not None and self.transport.connected
            age = time.time() - self.last_received if self.last_received is not None else None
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
            return dict(status=status, connected=bool(connected), busy=self.busy,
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
                        records=[dict(r, alias=self.aliases.get(r['mac'], ''), local=self.workspace.local(r['mac']), confidence_info=confidence_for(r),
                                      type_info=info_for(r)) for r in self.records])

    def _refresh(self):
        if self.management_profile:
            self.adapter.refresh()
            self._publish_management()
            return
        who = parse_who(self.transport.request('WHO'))
        if who is None:
            raise RuntimeError('WHO not acknowledged; no fresh LOG accepted')
        result = parse_log(self.transport.request('LOG'))
        with self.lock:
            self.locked = result['locked']
            if not result['complete']:
                self.error = ('Board locked: unlock on the device, then refresh.' if self.locked
                              else 'LOG incomplete or refused. Previous good records retained.')
                self._event('locked' if self.locked else 'incomplete', self.error)
                # Do not attach a failed count to the retained previous snapshot.
                return
            self.records = result['records']
            self.identity = who  # Identity belongs to accepted records, never a refused refresh.
            self.result = result
            self.last_received = time.time()
            self.source = 'usb'
            self._event('read', '%d LOG rows' % len(self.records), self.records, self.last_received)
            self.error = None
            self.locked = False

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
            self.busy = True
            if self.running:
                self._cancel_timer()
                if action != 'refresh':
                    self._event('disconnect', 'Session ended; collection stopped')
            self.job = threading.Thread(target=self._run, args=(action,), daemon=True)
            try:
                self.job.start()
            except RuntimeError:
                self.busy = False
                self.job = None
                if self.running:
                    self._schedule_failed()
                raise RuntimeError('Could not start worker') from None

    def _run(self, action):
        try:
            if action == 'disconnect':
                if self.transport:
                    self.transport.close()
            else:
                if action == 'connect':
                    if self.transport:
                        self.transport.close()
                    self.transport = self.factory()
                    self.transport.connect()
                    if self.management_profile:
                        self.adapter = Adapter(self.transport)
                self._refresh()
        except Exception as exc:
            with self.lock:
                # Worker exceptions may contain private paths or payload fragments.
                self.error = (str(exc) if self.management_profile else
                              'Stock %s failed. Check worker, connection and permissions.' % action)
                self.locked = isinstance(exc, ProtocolError) and exc.code == 'locked'
                self._event('error', 'Read failed; no LOG accepted')
                if self.adapter:
                    self.adapter.ready = False
        finally:
            with self.lock:
                self.busy = False
                if self.running:
                    if not self.transport.connected:
                        self._event('disconnect', 'Transport lost; stopped without reconnect')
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
        if self.path == '/api/collection':
            try:
                view = app.collection_view()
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
            if not 0 < length <= 8192:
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
            if self.path in ('/api/collection/start', '/api/collection/stop', '/api/items', '/api/items/delete'):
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
