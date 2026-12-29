"""Closed grammar and bounded response framing for the actual offline candidate.
Shared by local parent and remote worker, not an arbitrary console bridge.
"""
import json
import re
import zlib
OFFICE_PROFILE = 'office-r1-read'
R2_PROFILE = 'office-r2-read'
R3_PROFILE = 'office-r3-read'
R4_PROFILE = 'office-r4-read'
FROZEN_PROFILES = (R3_PROFILE, R4_PROFILE)
COMPACT_BUILDS = {R2_PROFILE: 'office-r2', R3_PROFILE: 'office-r3', R4_PROFILE: 'office-r4'}
OFFICE_PROFILES = (OFFICE_PROFILE, *COMPACT_BUILDS)
PROFILE = 'sqm1-offline-review-2'
BOOT_RE = re.compile(r'[0-9A-F]{16}\Z')
HEX_RE = re.compile(r'[0-9A-F]{12}\Z')
ID_RE = re.compile(r'(?:d:(?:[0-9]|1[0-9]|20):|i:|w:(?:ble|wifi):)[0-9A-F]{12}\Z')
MUTATIONS = frozenset(('IGNORE','WATCH','ALERT_FILTER','AUTOQUIET'))

class ProtocolError(RuntimeError):
    def __init__(self, message, code='protocol_error'):
        super().__init__(message)
        self.code = code


def validate_command(command, profile=None):
    if profile not in (None, PROFILE, *OFFICE_PROFILES):
        raise ValueError('Unreviewed management profile')
    if type(command) is not str:
        raise ValueError('Expected literal command')
    if command in ('WHO','LOG'):
        return None
    if profile in COMPACT_BUILDS:
        if re.fullmatch(r'SQD1 [0-9A-F]{32}', command):
            return dict(op='SQD1', challenge=command[5:], compact=True, build=COMPACT_BUILDS[profile])
        match = re.fullmatch(r'SQD2 ([0-9A-F]{32}) ([0-9A-F]{32}) (S|R ([0-9]|[1-5][0-9]|6[0-3]))', command)
        if not match:
            raise ValueError('Invalid compact read command')
        return dict(op='SQD2', challenge=match[1], boot=match[2], compact=True,
                    index=None if match[4] is None else int(match[4]))
    if profile == OFFICE_PROFILE and re.fullmatch(r'SQD1 [0-9A-F]{32}', command):
        return {'op': 'SQD1', 'challenge': command[5:]}
    if profile is None:
        raise ValueError('Stock mode permits WHO and LOG only')
    if not 1 <= len(command) <= 127 or any(ord(c)<32 or ord(c)>126 for c in command):
        raise ValueError('Invalid SQM1 command framing')
    parts = command.split(' ')
    if any(not p for p in parts) or len(parts)<3 or parts[0]!='SQM1':
        raise ValueError('Invalid SQM1 tokens')
    if not re.fullmatch(r'[1-9][0-9]{0,9}',parts[1]) or int(parts[1])>4294967295:
        raise ValueError('Invalid SQM1 request id')
    rid=int(parts[1])
    if parts[2:] == ['CAPS']:
        return {'rid':rid,'boot':None,'op':'CAPS','args':[]}
    if len(parts)<4 or not BOOT_RE.fullmatch(parts[2]):
        raise ValueError('Invalid boot token')
    op,args=parts[3],parts[4:]
    if profile == OFFICE_PROFILE and op not in ('STATE', 'LIST'):
        raise ValueError('Read-only office profile')
    valid = False
    if op=='STATE': valid = not args
    elif op=='LIST': valid = len(args)==1 and bool(re.fullmatch(r'0|[1-9][0-9]?',args[0])) and int(args[0])<64
    elif op in ('ALERT_FILTER','AUTOQUIET'):
        valid = len(args)==1 and args[0] in (('0','1','2') if op=='ALERT_FILTER' else ('0','5','10'))
    elif op in ('GET','IGNORE','WATCH'):
        valid = len(args)==(1 if op=='GET' else 2) and bool(ID_RE.fullmatch(args[0])) and (op=='GET' or args[1] in ('0','1'))
    if not valid: raise ValueError('Unsupported SQM1 operation or arguments')
    return {'rid':rid,'boot':parts[2],'op':op,'args':args}


def unique_object(pairs):
    result={}
    for k,v in pairs:
        if k in result: raise ProtocolError('Duplicate JSON field')
        result[k]=v
    return result


class Decoder:
    """Incremental LF-only decoder. Partial/truncated frames never count as success.
    Bounds include debug traffic; uncorrelated errors are fatal, never ignored.
    """
    def __init__(self,rid,boot,op, *, office_list=False):
        self.office_list = office_list
        self.damaged = False
        self.rid,self.boot,self.op=rid,boot,op
        self.buffer=b''; self.total=0; self.records=[]; self.done=False; self.begun=False

    def feed(self,data):
        if not isinstance(data,bytes): raise ProtocolError('Expected bytes')
        self.total+=len(data)
        if self.total>2_000_000: raise ProtocolError('Response byte limit')
        self.buffer+=data
        while b'\n' in self.buffer:
            line,self.buffer=self.buffer.split(b'\n',1)
            if len(line)+1>1024: raise ProtocolError('Response line limit')
            if line.endswith(b'\r'): line=line[:-1]
            if line.startswith(b'SQM') and not line.startswith(b'SQM1 '):
                raise ProtocolError('Unexpected management version')
            if not line.startswith(b'SQM1 '): continue
            if self.done: raise ProtocolError('Unexpected trailing management frame')
            try:
                record=json.loads(line[5:].decode('ascii'),object_pairs_hook=unique_object,
                                  parse_constant=lambda _: (_ for _ in ()).throw(ProtocolError('Nonfinite JSON')))
            except (ValueError,UnicodeError) as exc:
                if self.office_list:
                    # Keep checking later envelopes for refusal, stale boot or
                    # wrong rid. Never return records from a damaged capture.
                    self.damaged = True
                    self.records.append(None)
                    if len(self.records) > 10:
                        raise ProtocolError('Damaged LIST record limit')
                    continue
                raise ProtocolError('Invalid management JSON') from exc
            if not isinstance(record,dict) or type(record.get('protocol')) is not int or record['protocol']!=1:
                raise ProtocolError('Wrong response protocol')
            rid=record.get('rid')
            if type(rid) is not int: raise ProtocolError('Invalid response rid')
            if record.get('kind')=='error':
                code=record.get('code')
                if rid not in (0,self.rid): raise ProtocolError('Uncorrelated error rid')
                if code not in ('locked','malformed','response_too_large','busy','stale_boot','unavailable','not_found','full','not_watchable'):
                    raise ProtocolError('Unknown board error')
                # Lock refusal may deliberately omit boot, and rid0 is uncorrelated.
                raise ProtocolError('Board refused request: '+code,code)
            if rid!=self.rid: raise ProtocolError('Response rid mismatch')
            boot=record.get('boot')
            if not isinstance(boot,str) or not BOOT_RE.fullmatch(boot): raise ProtocolError('Missing response boot')
            if self.boot is not None and boot!=self.boot: raise ProtocolError('Boot changed; renegotiate explicitly','stale_boot')
            if self.damaged and not self.begun:
                raise ProtocolError('Cannot check records after damaged begin')
            self._accept(record)
            self.records.append(record)
            if len(self.records)>128: raise ProtocolError('Response record limit')
        if len(self.buffer)>1023: raise ProtocolError('Partial response line limit')

    def _accept(self,r):
        kind=r.get('kind')
        if self.op in ('LIST','STATE'):
            if not self.begun:
                if kind!='begin' or r.get('op')!=self.op: raise ProtocolError('Missing stream begin')
                self.begun=True
            elif kind=='end':
                if r.get('op')!=self.op: raise ProtocolError('Wrong stream end')
                self.done=True
            elif kind not in (('row',) if self.op=='LIST' else ('settings','watch','ignore','snooze')):
                raise ProtocolError('Unexpected stream kind')
        else:
            expected='caps' if self.op=='CAPS' else 'device' if self.op=='GET' else 'result'
            if kind!=expected: raise ProtocolError('Unexpected response kind')
            self.done=True

    def finish(self):
        # A bounded bracketed debug tail cannot be the prefix of an SQM frame.
        # Never accept a partial SQM frame, missing end, or ambiguous suffix.
        if self.damaged:
            raise ProtocolError('Damaged LIST', 'office_transmission')
        if not self.done or (self.buffer and not self.buffer.startswith(b'[')):
            raise ProtocolError('Incomplete response / missing end','incomplete')
        return self.records

_STATION = re.compile(rb'SQR1 ([0-9A-F]{32}) ([0-9A-F]{32}) ([0-9A-F]{32}) office-r1 ([0-9A-F]{8})')


def office_response(request, raw):
    """Check captured bytes before text conversion; SQR1 is LF-only, not CRLF."""
    if not isinstance(raw, bytes) or len(raw) > 2_000_000:
        raise ProtocolError('Invalid office capture')
    if request.get('compact'):
        return compact_response(request, raw)
    lines = raw.split(b'\n')
    listing = request['op'] == 'LIST'
    if any(line.startswith((b'[security] locked', b'[log] locked')) for line in lines):
        raise ProtocolError('Office locked', 'locked')
    if any(len(line) > 1023 for line in lines) or (
            lines[-1] and not lines[-1].startswith(b'[') and not listing):
        raise ProtocolError('Incomplete or oversized office frame')
    diagnostic = request['op'] == 'SQD1'
    match = None
    for line in lines[:-1]:
        if not line or line.startswith(b'['):
            continue
        if diagnostic:
            if match is not None:
                raise ProtocolError('Duplicate station response')
            match = _STATION.fullmatch(line)
            if (not match or match[1] != request['challenge'].encode('ascii')
                    or zlib.crc32(line[:113]) != int(match[4], 16)):
                raise ProtocolError('Invalid station response')
        elif not line.startswith(b'SQM1 ') or b'\r' in line:
            raise ProtocolError('Unexpected office response')
    if diagnostic:
        if match is None:
            raise ProtocolError('Missing station response')
        return match[2].decode('ascii'), match[3].decode('ascii')
    decoder = Decoder(request['rid'], request['boot'], request['op'], office_list=listing)
    decoder.feed(raw)
    if listing:
        if decoder.buffer and not decoder.buffer.startswith(b'['):
            if not (decoder.buffer.startswith(b'SQM1 ') or b'SQM1 '.startswith(decoder.buffer)):
                raise ProtocolError('Unexpected office tail')
            # Check a possible refusal/contradiction even if its LF was lost.
            # The synthetic delimiter is for rejection only, never acceptance.
            decoder.feed(b'\n')
            decoder.damaged = True
        if decoder.damaged or not decoder.done:
            failure = ProtocolError('Damaged LIST', 'office_transmission')
            failure.list_evidence = decoder.records
            raise failure
    return decoder.finish()


def reserve_challenge(owner, request):
    """One-use challenge ledger for a single worker lifetime; no eviction/reuse."""
    if request and request['op'] in ('SQD1', 'SQD2'):
        ledger = vars(owner).setdefault('_office_challenges', set())
        challenge = bytes.fromhex(request['challenge'])
        if challenge in ledger or len(ledger) >= 262144:
            raise ValueError('Repeated challenge or office session limit')
        ledger.add(challenge)


def _check(condition):
    if not condition:
        raise ProtocolError('Invalid compact reply')


def _uint(value, maximum):
    _check(re.fullmatch(r'0|[1-9][0-9]*', value) and int(value) <= maximum)
    return int(value)


def _compact_fields(request, fields):
    _check(len(fields) >= 4 and fields[1] == request['challenge'])
    if request['op'] == 'SQD1':
        _check(len(fields) == 5 and fields[0] == 'SQR1' and fields[4] == request['build']
               and all(re.fullmatch('[0-9A-F]{32}', x) for x in fields[2:4]))
        return fields[2], fields[3]
    _check(fields[0] == 'SQR2' and fields[2] == request['boot'])
    if request['index'] is None:
        _check(len(fields) == 11 and fields[3] == 'S')
        count, level, quiet, ignores, snoozes, radio, mac = fields[4:]
        _check(quiet in ('0', '5', '10'))
        _check((radio == 'N' and mac == '-') or (radio in ('B', 'W') and HEX_RE.fullmatch(mac)))
        if ignores == snoozes == '255':
            ignores = snoozes = None
        else:
            ignores, snoozes = _uint(ignores, 64), _uint(snoozes, 32)
        return dict(count=_uint(count, 64), alert_filter=_uint(level, 2), autoquiet=int(quiet),
                    ignores=ignores, snoozes=snoozes, radio=radio, watch=mac)
    _check(len(fields) == 16 and fields[3] == 'R')
    count, index, kind, mac, channel, rssi, hits, conf, first, flags, remaining, vendor = fields[4:]
    count = _uint(count, 64)
    _check(request['index'] == _uint(index, 63) < count and HEX_RE.fullmatch(mac))
    _check(re.fullmatch(r'0|-?[1-9][0-9]*', rssi) and -128 <= int(rssi) <= 127)
    _check(re.fullmatch('[0-9A-F]{2}', flags))
    flags, remaining = int(flags, 16), _uint(remaining, 14400000)
    kind, channel = _uint(kind, 20), _uint(channel, 255)
    supported = kind != 18 and channel <= 14 and mac not in ('0'*12, 'F'*12)
    _check(bool(flags & 8) == supported)
    _check(not (flags & 128 and flags & 0x64))
    _check(not flags & 64 or flags & 32)
    _check(bool(remaining) == (flags & 0x60 == 0x20))
    label = b''
    if vendor != '-':
        _check(kind != 19 and re.fullmatch(r'(?:[0-9A-F]{2}){1,26}', vendor))
        label = bytes.fromhex(vendor)
        _check(0 not in label)
    return dict(count=count, kind=kind, mac=mac, channel=channel, rssi=int(rssi),
                hits=_uint(hits, 65535), confidence=_uint(conf, 2), first=_uint(first, 4294967295),
                flags=flags, remaining=remaining, vendor=label)


def compact_response(request, raw):
    try:
        return _parse_compact(request, raw)
    except ProtocolError as exc:
        # Classify already-rejected captures only. Never change retry eligibility.
        if exc.code == 'protocol_error':
            exc.code = _rejected_shape(raw)
        raise


def _rejected_shape(raw):
    if not raw:
        return 'silence'
    # A checksum-valid line plus rejected material is distinct from a
    # damaged frame. This scan is diagnostic only, never a recovery path.
    for m in re.finditer(rb'(?m)^(SQR[12] [^\n]{1,190}) ([0-9A-F]{8})\n', raw):
        if zlib.crc32(m[1]) == int(m[2],16) and (m.start() or m.end()!=len(raw)):
            noise = raw[:m.start()] + raw[m.end():]
            if any(tag in noise for tag in (b'SQR', b'SQM', b'SQD')): return 'extra_protocol'
            if not noise.endswith(b'\n'):
                return 'extra_tail' if noise.rsplit(b'\n',1)[-1].startswith(b'[') else 'extra_fragment'
            for line in noise.split(b'\n'):
                if not line or line.startswith(b'['): continue
                if line == b'\r': return 'extra_cr'
                if any(c < 32 or c > 126 for c in line.removesuffix(b'\r')): return 'extra_binary'
                if re.match(rb'[EWIDV] \([0-9]+\) ',line): return 'extra_sdk'
                if line[:1].isdigit(): return 'extra_numeric'
                if line.startswith(b' '): return 'extra_space'
                if line.startswith(b']'): return 'extra_bracket'
            return 'frame_with_extra'
    if not raw.endswith(b'\n'):
        return 'truncated'
    frames = [line for line in raw.split(b'\n') if line and not line.startswith(b'[')]
    if not frames:
        return 'framing' if b'SQR' in raw else 'debug_only'
    if len(frames) != 1 or not frames[0].startswith((b'SQR1 ', b'SQR2 ')):
        return 'framing'
    body, _, crc = frames[0].rpartition(b' ')
    if not re.fullmatch(rb'[0-9A-F]{8}', crc):
        return 'crc_field'
    if zlib.crc32(body) != int(crc,16):
        return 'malformed_crc'
    return 'frame_or_fields'


def _parse_compact(request, raw):
    # Never repair a line, strip CR, or find a station frame inside debug data.
    if re.search(rb'\[(?:security|log)\][^\n]*(?:locked|unlock|denied)', raw, re.I):
        raise ProtocolError('Office locked', 'locked')
    _check(raw.endswith(b'\n'))
    reply = None
    for line in raw[:-1].split(b'\n'):
        _check(len(line) <= 1023 and b'SQM' not in line and b'SQD' not in line)
        if not line or line.startswith(b'['):
            _check(b'SQR' not in line)
            continue
        _check(reply is None and len(line) < 200 and line.isascii() and line.count(b'SQR') == 1)
        reply = line
    _check(reply is not None)
    body, _, crc = reply.rpartition(b' ')
    _check(re.fullmatch(rb'[0-9A-F]{8}', crc))
    parsed = _compact_fields(request, body.decode('ascii').split(' '))
    # Only isolated checksum damage on a correlated, otherwise valid row
    # qualifies for a retry. Silence can indicate lock or lost session.
    if zlib.crc32(body) != int(crc, 16):
        error = ProtocolError('Compact checksum mismatch',
                              'r2_row_crc' if request.get('index') is not None else 'crc')
        error.damaged = parsed  # rejection/continuity only; never publish this row
        raise error
    return parsed