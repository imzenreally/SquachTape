"""Linux-only serial worker. Executed once locally or via a fixed SSH target.
JSON lines on stdin/stdout; serial debug is never interpreted as a command.
"""
import array
import fcntl
import json
import os
from pathlib import Path
import re
import select
import stat
import sys
import termios
import time
try:
    from .sqm_wire import PROFILE, OFFICE_PROFILES, COMPACT_BUILDS, validate_command, Decoder, ProtocolError, office_response, reserve_challenge
except ImportError:
    from sqm_wire import PROFILE, OFFICE_PROFILES, COMPACT_BUILDS, validate_command, Decoder, ProtocolError, office_response, reserve_challenge


def validate_port(port):
    path = Path(port).resolve(strict=True)
    if not re.fullmatch(r'ttyUSB\d+', path.name) or path.parent != Path('/dev'):
        raise ValueError('Expected a Linux ttyUSB device')
    if not stat.S_ISCHR(path.stat().st_mode):
        raise ValueError('Not a character device')
    sys_path = Path('/sys/class/tty') / path.name / 'device'
    usb = sys_path.resolve(strict=True)
    for parent in (usb,) + tuple(usb.parents):
        vendor, product = parent / 'idVendor', parent / 'idProduct'
        if vendor.is_file() and product.is_file():
            if vendor.read_text().strip().lower() == '1a86' and product.read_text().strip().lower() == '7523':
                return str(path)
            break
    raise ValueError('USB identity mismatch: expected CH340 1a86:7523')


def serial_speed(profile, t=termios):
    return t.B921600 if profile in COMPACT_BUILDS else t.B2000000


class SerialSession:
    def __init__(self, port, startup=20, profile=None):
        if profile not in (None, PROFILE, *OFFICE_PROFILES):
            raise ValueError('Unsupported worker profile')
        self.profile = profile
        path = validate_port(port)  # Must happen before opening the USB device.
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        self.original = None
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.ioctl(self.fd, termios.TIOCEXCL)
            self.original = termios.tcgetattr(self.fd)
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] = termios.CLOCAL | termios.CREAD | termios.CS8
            attrs[4] = attrs[5] = serial_speed(profile)
            attrs[6][termios.VMIN] = attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            if profile in COMPACT_BUILDS and termios.tcgetattr(self.fd)[4:6] != attrs[4:6]:
                raise RuntimeError('Unexpected compact serial speed')
            fcntl.ioctl(self.fd, termios.TIOCMBIC,
                        array.array('i', [termios.TIOCM_DTR | termios.TIOCM_RTS]))
            # Opening may reboot. Drain startup without issuing any commands.
            self.collect(startup, stop_when_quiet=False)
        except BaseException:
            self.close()
            raise

    def collect(self, seconds, stop_when_quiet=True):
        deadline = time.monotonic() + seconds
        chunks = []
        size = 0
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.fd], [], [], min(.25, max(0, deadline - time.monotonic())))
            if ready:
                data = os.read(self.fd, 65536)
                if not data:
                    raise OSError('USB disconnected')
                if stop_when_quiet:
                    size += len(data)
                    if size > 2_000_000:
                        raise RuntimeError('Serial response exceeded safety limit')
                    chunks.append(data)
            # Board emits continuous debug, so use a bounded capture window.
        return b''.join(chunks).decode('utf-8', errors='replace')

    def _office_capture(self, request):
        # Drain promptly without JSON parsing in the receive loop. A marker only
        # shortens capture; it never establishes validity. Include a bounded tail
        # for duplicate/split frames even on a continuously noisy console.
        op = request['op']
        kind = b'caps' if op == 'CAPS' else b'end'
        marker = (re.compile(rb'SQR1 [^\n]*\n') if op == 'SQD1' else
                  re.compile(rb'SQM1 [^\n]*"kind" *: *"(?:' + kind + rb'|error)"[^\n]*\n'))
        if op == 'SQD2':
            marker = re.compile(rb'SQR2 [^\n]*\n')
        deadline = time.monotonic() + (5 if op == 'STATE' else 2)
        hard_stop = deadline
        extended = False
        raw = bytearray()
        tail = False
        while True:
            remaining = deadline - time.monotonic()
            readable = select.select([self.fd], [], [], remaining)[0] if remaining > 0 else []
            if not readable:
                # Give a split console line one bounded chance to finish. Keep
                # every byte for the normal duplicate, lock and CRC checks.
                if (request.get('compact') and tail and not extended and
                        raw[raw.rfind(b'\n')+1:].startswith(b'[')):
                    extended = True
                    deadline = min(hard_stop, deadline + .15)
                    continue
                break
            part = os.read(self.fd, 65536)
            if not part:
                raise OSError('USB disconnected')
            start = max(0, len(raw) - 1024)
            raw.extend(part)
            if len(raw) > 2_000_000:
                raise ProtocolError('Office response byte limit')
            if not tail and marker.search(raw, start):
                deadline = min(deadline, time.monotonic() + .05)
                tail = True
        try:
            office_response(request, bytes(raw))
        except ProtocolError as exc:
            if exc.code == 'r2_row_crc':
                exc.capture = raw.decode('utf-8', errors='replace')
            raise
        return raw.decode('utf-8', errors='replace')

    def command(self, command):
        request = validate_command(command, getattr(self, 'profile', None))
        reserve_challenge(self, request)
        if not request:
            termios.tcflush(self.fd, termios.TCIFLUSH)
        # Management never flushes away an outstanding or uncorrelated response.
        data = ((command if request else '\n' + command) + '\n').encode('ascii')
        send_deadline = time.monotonic() + 2
        while data:
            remaining = send_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Serial send deadline; outcome unknown')
            _, writable, _ = select.select([], [self.fd], [], remaining)
            if not writable:
                raise TimeoutError('Serial write timeout')
            sent = os.write(self.fd, data)
            if sent <= 0:
                raise OSError('Serial send made no progress; outcome unknown')
            data = data[sent:]
        if not request:
            return self.collect(3 if command == 'WHO' else 5)
        if self.profile in OFFICE_PROFILES:
            return self._office_capture(request)
        decoder = Decoder(request['rid'], request['boot'], request['op'])
        deadline = time.monotonic() + 8
        chunks = []
        while not decoder.done:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Management response timeout; outcome unknown, no retry')
            readable, _, _ = select.select([self.fd], [], [], min(.25, remaining))
            if not readable:
                continue
            part = os.read(self.fd, 4096)
            if not part:
                raise OSError('USB EOF; mutation outcome unknown')
            decoder.feed(part)
            chunks.append(part)
        decoder.finish()
        return b''.join(chunks).decode('utf-8', errors='replace')

    def close(self):
        fd = getattr(self, 'fd', None)
        if fd is not None:
            self.fd = None
            try:
                if self.original is not None:
                    termios.tcsetattr(fd, termios.TCSANOW, self.original)
            except OSError:
                pass
            finally:
                os.close(fd)


def handle_request(serial, request):
    result = {'id': request.get('id')}
    try:
        if set(request) != {'id', 'command'} or type(request.get('id')) is not int or request['id'] <= 0:
            raise ValueError('Invalid worker envelope')
        validate_command(request.get('command'), getattr(serial, 'profile', None))
        return dict(result, text=serial.command(request['command']))
    except ProtocolError as exc:
        if exc.code == 'office_transmission' and hasattr(exc, 'list_evidence'):
            result['list_evidence'] = exc.list_evidence
        if exc.code == 'r2_row_crc' and hasattr(exc, 'capture'):
            return dict(result, error='Damaged row', protocol_code=exc.code, capture=exc.capture)
        return dict(result, error=str(exc), protocol_code=exc.code)
    except Exception as exc:
        return dict(result, error=str(exc))


def main():
    serial = None
    try:
        profile = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] != 'stock' else None
        serial = SerialSession(sys.argv[1], profile=profile)
        print(json.dumps({'ready': True}), flush=True)
        while True:
            ready, _, _ = select.select([sys.stdin, serial.fd], [], [], 1)
            if sys.stdin in ready:
                line = sys.stdin.readline(8193)
                if not line:
                    break
                if len(line) > 8192:
                    raise ValueError('Oversize worker request')
                request = json.loads(line)
                reply = handle_request(serial, request)
                print(json.dumps(reply), flush=True)
                if serial.profile in OFFICE_PROFILES and 'protocol_code' in reply:
                    continue  # Refused snapshot, not a send failure. Never replay.
                if 'error' in reply:
                    break  # Fail closed; never retry automatically.
            elif serial.fd in ready:
                if not os.read(serial.fd, 65536):
                    raise OSError('USB disconnected')
    except Exception as exc:
        print(json.dumps({'error': str(exc)}), flush=True)
    finally:
        if serial is not None:
            serial.close()


if __name__ == '__main__':
    main()