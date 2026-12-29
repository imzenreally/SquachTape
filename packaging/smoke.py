"""Offline integration test, plus explicit read-only health and mapped-port probes."""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
from serve import AUTHORITY, BIND, PORT, prepare


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def request(address, path='/api/state', host=AUTHORITY, origin=None, post=False, expected=200):
    conn = HTTPConnection(*address, timeout=3)
    headers = {'Host': host, 'Content-Type': 'application/json'}
    if origin:
        headers['Origin'] = origin
    data = json.dumps({'mac': '02:00:00:00:00:01', 'alias': 'Synthetic'} if post is True else post) if post else None
    try:
        conn.request('POST' if post else 'GET', path, data, headers)
        response = conn.getresponse()
        body = response.read()
        check(response.status == expected, f'{path}: expected {expected}, got {response.status}')
        return body
    finally:
        conn.close()


def demo(address):
    state = json.loads(request(address))
    check(state['status'] == state['source'] == 'snapshot', 'Not a snapshot')
    check(not state['configured'] and not state['connected'] and not state['capabilities']['board_writes'], 'Unexpected transport or management')
    check([r['mac'] for r in state['records']] == ['02:00:00:00:00:01', '02:00:00:00:00:02'], 'Wrong fixture')
    request(address, host=f'{BIND}:{PORT}', expected=403)
    request(address, host=f'localhost:{PORT}', expected=403)
    for path in ('/', '/app.js', '/style.css', '/assets/squachwatch.png', '/assets/fonts/Orbitron.ttf', '/assets/fonts/ShareTechMono.ttf', '/assets/fonts/VT323.ttf'):
        check(request(address, path), 'Missing ' + path)
    return state['records'][0]['alias']


@contextmanager
def temporary_server(state):
    server = prepare(state, test_loopback=True)
    thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        server.manager.shutdown()


def native():
    with tempfile.TemporaryDirectory() as state:
        cmd = [sys.executable, '-E', '-B', '-m', 'squachwatch', '--snapshot', 'packaging/demo.txt',
               '--port', '0', '--state-dir', state]
        for invalid in ('0', '366', '1.5'):
            result = subprocess.run(cmd + ['--retention-days', invalid], capture_output=True, timeout=5)
            check(result.returncode == 2 and b'retention-days' in result.stderr, 'Invalid retention accepted')
        item = dict(kind='equipment', name='Synthetic kit', verified=True)
        for days in (30, 1, 365):
            args = [] if days == 30 else ['--retention-days', str(days)]
            with subprocess.Popen(cmd + args, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    line = proc.stdout.readline().strip()
                    check(line.startswith('SquachWatch: http://127.0.0.1:'), 'Expected loopback CLI')
                    host = line.split('/')[-1]
                    address = ('127.0.0.1', int(host.split(':')[-1]))
                    current = json.loads(request(address, host=host))
                    check(current['status'] == 'snapshot' and not current['configured'], 'Not offline')
                    view = json.loads(request(address, '/api/collection', host))
                    check(view['retention']['days'] == days and not view['can_start'] and not view['observation_count'], 'Retention or snapshot collection')
                    if days == 30:
                        check(not view['items'], 'State not fresh')
                        view = json.loads(request(address, '/api/items', host, 'http://' + host, post=item))
                    check(len(view['items']) == 1 and all(view['items'][0][k] == v for k,v in item.items()), 'Inventory mismatch')
                finally:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        raise
                check(proc.returncode == 0, 'Unclean CLI shutdown')
            db = Path(state) / 'collection.sqlite3'
            check(db.is_file(), 'Missing SQLite inventory')
            conn = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)
            try:
                check(conn.execute('SELECT name FROM items').fetchall() == [(item['name'],)], 'Inventory not on disk')
            finally:
                conn.close()
    print('PASS: native demo, retention default 30 / 1 / 365, invalid values rejected, SQLite inventory across two restarts')


def local():
    with tempfile.TemporaryDirectory() as state:
        with temporary_server(state) as address:
            check(not demo(address), 'Not fresh')
            for origin in (None, f'http://{BIND}:{PORT}', 'https://' + AUTHORITY):
                request(address, '/api/alias', post=True, origin=origin, expected=403)
            check(not demo(address), 'Rejected request changed state')
            request(address, '/api/alias', post=True, origin='http://' + AUTHORITY)
        with temporary_server(state) as address:
            check(demo(address) == 'Synthetic', 'Alias lost after restart')
    print('PASS: offline snapshot, static assets, exact Host/Origin, no transport, alias persistence')
    native()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--local', action='store_true')
    mode.add_argument('--health', action='store_true')
    mode.add_argument('--published', action='store_true')
    args = parser.parse_args()
    if args.health:
        request((BIND, PORT), '/')
    elif args.published:
        demo(('127.0.0.1', PORT))
        print('PASS: published synthetic demo')
    else:
        local()
