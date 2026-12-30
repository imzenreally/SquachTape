"""Container-only launcher. Never derive the browser authority from HTTP."""
import argparse
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from squachwatch.collection import add_history_options, history_options
from squachwatch.app import Manager, make_server
from squachwatch.transport import PersistentTransport

BIND = '172.30.249.2'
PORT = 8797
AUTHORITY = '127.0.0.1:8797'


def prepare(state, device=None, *, test_loopback=False, retention_days=30, **limits):
    factory = None
    if device:
        def factory():
            return PersistentTransport(host=None, port=device, local=True, profile=None)
        factory()  # Constructor validates configuration only; never open USB here.
    manager = Manager(state, factory, management_profile=None, retention_days=retention_days, **limits)
    try:
        if not device:
            manager.load_snapshot((HERE / 'demo.txt').read_text(), None)
        server = (make_server(manager, 0, bind='127.0.0.1') if test_loopback
                  else make_server(manager, PORT, bind=BIND))
        # Docker translates the destination, not the Host or Origin headers.
        # Keep exactly ONE accepted authority, before any request is processed.
        server.authority = AUTHORITY
        return server
    except BaseException:
        manager.shutdown()
        raise


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--local-serial', metavar='/dev/ttyUSBn')
    parser.add_argument('--retention-days', type=int, default=30)
    add_history_options(parser)
    args = parser.parse_args()
    limits = history_options(parser, args)
    if not 1 <= args.retention_days <= 365:
        parser.error('retention-days must be between 1 and 365')
    os.umask(0o077)
    if os.geteuid() != 10001:
        parser.error('Run as container UID 10001')
    if args.local_serial == '':
        parser.error('Missing device')
    server = prepare(Path('/data'), args.local_serial, retention_days=args.retention_days, **limits)
    print('Stock serial disconnected' if args.local_serial else 'Synthetic OFFLINE SNAPSHOT')
    print('Unauthenticated; local browser only: http://' + AUTHORITY)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.manager.shutdown()


if __name__ == '__main__':
    main()