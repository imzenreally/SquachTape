"""One long-lived subprocess; no port reopen per HTTP request, no retries."""
import json
from pathlib import Path
import queue
import re
import shlex
import subprocess
import sys
import threading
from .sqm_wire import PROFILE, OFFICE_PROFILES, COMPACT_BUILDS, validate_command, Decoder, ProtocolError, office_response, reserve_challenge


class PersistentTransport:
    def __init__(self, host=None, port='/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0',
                 local=False, timeout=40, argv=None, profile=None):
        if profile not in (None, PROFILE, *OFFICE_PROFILES):
            raise ValueError('Unsupported management profile')
        self.profile = profile
        if host is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', host):
            raise ValueError('SSH host must be an explicitly configured SSH alias or hostname')
        if not isinstance(port, str) or not port.startswith('/dev/') or '\n' in port or len(port) > 256:
            raise ValueError('Expected explicitly configured /dev/ serial path')
        worker = Path(__file__).with_name('serial_worker.py')
        if argv is not None:  # Test boundary only; never accepted by HTTP or CLI.
            self.argv = argv
        elif local:
            if not sys.platform.startswith('linux'):
                raise ValueError('Local serial transport requires Linux; use --ssh-host on macOS')
            self.argv = [sys.executable, '-u', str(worker), port, profile or 'stock']
        elif host:
            # Inject the same strict codec without installing files on the SSH target.
            wire = worker.with_name('sqm_wire.py').read_text()
            source = ('import types,sys\n_m=types.ModuleType("sqm_wire")\n'
                      'exec(' + repr(wire) + ',_m.__dict__)\nsys.modules["sqm_wire"]=_m\n' + worker.read_text())
            remote = 'python3 -u -c ' + shlex.quote(source) + ' ' + shlex.quote(port) + ' ' + shlex.quote(profile or 'stock')
            self.argv = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                         '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=2',
                         '--', host, remote]
        else:
            self.argv = None
        self.timeout = timeout
        self.process = None
        self.messages = queue.Queue()
        self.lock = threading.Lock()
        self.sequence = 0

    @property
    def connected(self):
        return self.process is not None and self.process.poll() is None

    def _read(self):
        try:
            while True:
                line = self.process.stdout.readline(4_000_001)
                if not line:
                    break
                if len(line) > 4_000_000:
                    raise RuntimeError('Worker frame too large')
                self.messages.put(json.loads(line))
        except Exception:
            self.messages.put({'error': 'Invalid worker response'})
        finally:
            self.messages.put({'error': 'Transport disconnected (SSH/USB worker ended)'})

    def _receive(self, timeout):
        try:
            message = self.messages.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise TimeoutError('Worker timed out; disconnected without retry')
        if 'error' in message:
            if (self.profile in OFFICE_PROFILES and 'protocol_code' in message
                    and self.sequence and type(message.get('id')) is int and message['id'] == self.sequence):
                if self.profile in COMPACT_BUILDS and message['protocol_code'] == 'r2_row_crc':
                    return message  # revalidate failed bytes against this exact outstanding request
                failure = ProtocolError('Office snapshot refused', message['protocol_code'])
                if self.profile not in COMPACT_BUILDS and failure.code == 'office_transmission':
                    failure.list_evidence = message.get('list_evidence')
                raise failure
            self.close()
            if self.profile in OFFICE_PROFILES:
                raise RuntimeError('Uncorrelated office worker failure')
            if 'protocol_code' in message:
                raise ProtocolError(message['error'], message['protocol_code'])
            raise RuntimeError(message['error'])
        return message

    def connect(self):
        if self.process is not None:
            raise RuntimeError('Transport already started; explicitly disconnect before reconnecting')
        if self.argv is None:
            raise RuntimeError('No transport configured; use --ssh-host or --local-serial')
        self.process = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        ready = self._receive(self.timeout)
        if ready.get('ready') is not True:
            self.close()
            raise RuntimeError('Worker did not acknowledge startup')

    def request(self, command):
        request = validate_command(command, self.profile)
        with self.lock:
            if not self.connected:
                raise RuntimeError('Transport is disconnected')
            reserve_challenge(self, request)
            self.sequence += 1
            try:
                self.process.stdin.write(json.dumps({'id': self.sequence, 'command': command}) + '\n')
                self.process.stdin.flush()
                reply = self._receive(min(self.timeout, 12))
                if 'error' in reply:
                    if request and request.get('index') is not None and set(reply) == {'error','protocol_code','capture','id'}:
                        office_response(request, reply['capture'].encode('utf-8'))
                    raise ProtocolError('Inconsistent worker refusal')
                if type(reply.get('id')) is not int or reply['id'] != self.sequence or not isinstance(reply.get('text'), str):
                    raise RuntimeError('Worker response mismatch')
                if request and self.profile in OFFICE_PROFILES:
                    office_response(request, reply['text'].encode('utf-8'))
                elif request:
                    decoder = Decoder(request['rid'], request['boot'], request['op'])
                    decoder.feed(reply['text'].encode('utf-8'))
                    decoder.finish()
                return reply['text']
            except ProtocolError:
                if self.profile not in OFFICE_PROFILES:
                    self.close()
                raise
            except Exception:
                self.close()
                raise

    def close(self):
        process = self.process
        if process is None:
            return
        try:
            process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        reader = getattr(self, 'reader', None)
        if reader and reader is not threading.current_thread():
            reader.join(timeout=1)
        if process.stdout:
            process.stdout.close()