import argparse
import json
from pathlib import Path
from .collection import add_history_options, history_options
from .app import Manager, make_server
from .transport import PersistentTransport
from .sqm_wire import PROFILE


def main():
    parser = argparse.ArgumentParser(description='SquachWatch USB Manager; stock read-only by default, explicit SQM1 management opt-in')
    connection = parser.add_mutually_exclusive_group()
    connection.add_argument('--ssh-host', help='Fixed existing SSH alias; BatchMode only')
    connection.add_argument('--local-serial', action='store_true', help='Local Linux CH340 transport')
    parser.add_argument('--serial-port', default='/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0')
    parser.add_argument('--port', type=int, default=8765, help='HTTP port')
    parser.add_argument('--bind', default='127.0.0.1', help='Explicit private IPv4 for approved unauthenticated LAN testing; default 127.0.0.1')
    parser.add_argument('--state-dir', type=Path, default=Path.home()/'.local/share/squachwatch-usb-manager')
    connection.add_argument('--snapshot', type=Path, help='Stock LOG text or capture JSON; explicitly offline')
    parser.add_argument('--retention-days', type=int, default=30, help='History and event retention in days (1..365; default 30)')
    parser.add_argument('--management-profile', choices=[PROFILE], help='Explicit reviewed candidate-profile opt-in. Requires separately approved firmware; NEVER use against stock for testing.')
    parser.add_argument('--r4-pin-file', type=Path, help='Read-only R4 telemetry on local Linux USB; path to a private station identifier file')
    add_history_options(parser)
    args = parser.parse_args()
    limits = history_options(parser, args)
    if not 1 <= args.retention_days <= 365:
        parser.error('retention-days must be between 1 and 365')
    if not 0 <= args.port <= 65535:
        parser.error('port must be between 0 and 65535')
    station = None
    profile = args.management_profile
    if args.r4_pin_file is not None:
        import re
        if not args.local_serial or profile or args.bind != '127.0.0.1':
            parser.error('R4 requires local serial, loopback and no management profile')
        try:
            with args.r4_pin_file.open('rb') as pin_file:
                raw = pin_file.read(35)
        except OSError:
            parser.error('Cannot read station identifier file')
        if not re.fullmatch(rb'[0-9A-F]{32}(?:\r?\n)?', raw) or raw[:32] == b'0' * 32:
            parser.error('Expected one nonzero uppercase 32-digit hex station identifier')
        station = raw[:32].decode('ascii')
        profile = 'office-r4-read'
    factory = None
    if args.ssh_host or args.local_serial:
        # Validate configuration before starting the HTTP server, without opening any port.
        PersistentTransport(host=args.ssh_host, port=args.serial_port, local=args.local_serial, profile=profile)
        factory = lambda: PersistentTransport(host=args.ssh_host, port=args.serial_port, local=args.local_serial, profile=profile)
    app = Manager(args.state_dir, factory, management_profile=args.management_profile, office_station=station,
                  retention_days=args.retention_days, **limits)
    if args.snapshot:
        if args.snapshot.stat().st_size > 2_000_000:
            parser.error('snapshot exceeds 2 MB')
        text = args.snapshot.read_text()
        who = None
        if text.lstrip().startswith('{'):
            capture = json.loads(text)
            records = capture.get('records', [])
            text = next(r['text'] for r in records if r.get('phase') == 'LOG')
            who = next((r.get('identity') for r in records if r.get('phase') == 'WHO'), None)
        app.load_snapshot(text, who)
    try:
        server = make_server(app, args.port, bind=args.bind)
    except ValueError as exc:
        parser.error(str(exc))
    print('SquachWatch: http://' + server.authority, flush=True)
    if args.bind != '127.0.0.1':
        print('LAN TEST: no authentication. Reachable clients can read records, edit aliases and operate connection controls. With management opt-in AND validated capabilities they can change board Ignore/Watch/settings.', flush=True)
    if args.management_profile:
        print('MANAGEMENT OPT-IN: '+args.management_profile+'. Separate firmware review/flash approval required; no automatic fallback or write retries.', flush=True)
    if args.snapshot:
        print('OFFLINE SNAPSHOT: no hardware connection or collection.', flush=True)
    else:
        print('No USB opened yet. Connect explicitly in the browser; opening may reboot the board.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.shutdown()


if __name__ == '__main__':
    main()