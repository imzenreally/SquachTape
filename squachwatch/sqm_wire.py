"""Closed grammar and bounded response framing for the actual offline candidate.
Shared by local parent and remote worker, not an arbitrary console bridge.
"""
import json
import re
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
    if profile not in (None, PROFILE):
        raise ValueError('Unreviewed management profile')
    if command in ('WHO','LOG'):
        return None
    if profile != PROFILE or not isinstance(command, str):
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
    def __init__(self,rid,boot,op):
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
        if not self.done or (self.buffer and not self.buffer.startswith(b'[')):
            raise ProtocolError('Incomplete response / missing end','incomplete')
        return self.records
