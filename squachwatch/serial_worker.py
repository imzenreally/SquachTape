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
    from .sqm_wire import PROFILE, validate_command, Decoder, ProtocolError
except ImportError:
    from sqm_wire import PROFILE, validate_command, Decoder, ProtocolError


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


class SerialSession:
    def __init__(self, port, startup=20, profile=None):
        if profile not in (None, PROFILE):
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
            attrs[4] = attrs[5] = termios.B2000000
            attrs[6][termios.VMIN] = attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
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

    def command(self, command):
        request = validate_command(command, getattr(self, 'profile', None))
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
