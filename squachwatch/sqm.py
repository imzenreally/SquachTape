"""Version-pinned candidate adapter; opt-in selected by CLI, never by board flags.
All writes are single-shot. Acknowledgement plus independent read-back is required.
"""
import time
from .sqm_wire import (PROFILE, ID_RE, HEX_RE, Decoder, ProtocolError,
                       MUTATIONS, validate_command)

REQUIRED = ('list','state','get','ignore','watch','alert_filter','autoquiet','persistence_reporting')

def require(condition,message):
    if not condition: raise ProtocolError(message)

def integer(value,lo,hi): return type(value) is int and lo<=value<=hi

def identity(value,prefix=None):
    return isinstance(value,str) and bool(ID_RE.fullmatch(value)) and (prefix is None or value.startswith(prefix+':'))

def identity_address(value):
    """Compare validated board-issued address components, never build request IDs.
    No type-to-radio inference, address normalization or byte reversal for WATCH.
    """
    require(identity(value),'Invalid identity for address relationship')
    return value.rsplit(':',1)[1]

def settings(r):
    require(integer(r.get('alert_filter'),0,2) and type(r.get('autoquiet')) is int and r['autoquiet'] in (0,5,10),'Invalid settings fields')

def device(r,full=False):
    require(identity(r.get('id')),'Invalid board-issued id')
    require(all(k in r for k in ('matched_ignore_id','watch_id','ignore_scope')),'Missing device state fields')
    for k in ('ignored','snoozed'):
        require(type(r.get(k)) is bool,'Invalid device status')
    matched=r.get('matched_ignore_id')
    require((identity(matched,'i') if r['ignored'] else matched is None),'Missing or inconsistent matched ignore id')
    require(r.get('ignore_scope')=='mac_global_reverse_compatible','Unknown ignore semantics')
    require(r.get('watch_id') is None or identity(r['watch_id'],'w'),'Invalid current watch id')
    if full:
        require(identity(r['id'],'d') and isinstance(r.get('mac_hex'),str) and bool(HEX_RE.fullmatch(r['mac_hex'])),'Invalid detection identity')
        require(integer(r.get('type'),0,20) and r['id'].split(':')[1]==str(r['type']) and r['id'].split(':')[2]==r['mac_hex'],'Inconsistent detection identity fields')
        require(isinstance(r.get('type_label'),str) and 0<len(r['type_label'])<=32,'Invalid type label')
        require(isinstance(r.get('when'),str) and 0<len(r['when'])<=16,'Invalid received time')
        require(integer(r.get('rssi'),-128,127) and integer(r.get('hits'),0,4294967295),'Invalid numeric detection fields')
        require(r.get('presence') in ('here','gone','kept') and integer(r.get('confidence'),0,2),'Invalid presence/confidence')
        require(all(type(r.get(k)) is bool for k in ('watchable','writable','watched')),'Missing detection permissions')
        if r['watched']:
            require(identity(r.get('watch_id'),'w') and identity_address(r['watch_id'])==identity_address(r['id']),
                    'Watched detection/current-watch address contradiction')
        if 'vendor' in r:
            require(isinstance(r['vendor'],str) and len(r['vendor'])<=64,'Invalid optional board vendor label')
    return r


class SnapshotReads:
    """Shared STATE/LIST validation; subclasses supply the request boundary."""
    def read_state(self):
        records=self.call('STATE'); begin,end=records[0],records[-1]
        require(begin.get('consistency')=='per_module','Unsupported STATE consistency')
        middle=records[1:-1]
        require(len(middle)>=2 and middle[0]['kind']=='settings' and middle[1]['kind']=='watch','Missing STATE settings/watch')
        settings(middle[0]); watch=middle[1]
        require('id' in watch and watch.get('persistence')=='session_only' and (watch.get('id') is None or identity(watch['id'],'w')),'Invalid session watch')
        ignores=[]; snoozes=[]; ids=set(); macs=set(); snooze_started=False
        for r in middle[2:]:
            if r['kind']=='ignore':
                require(not snooze_started and identity(r.get('id'),'i') and r['id'] not in ids,'Duplicate/invalid ignore id or stream order')
                require(integer(r.get('type'),0,20) and r.get('ignore_scope')=='mac_global_reverse_compatible','Invalid ignore metadata')
                ids.add(r['id']); ignores.append(r)
            elif r['kind']=='snooze':
                snooze_started=True
                mac=r.get('mac_hex')
                require(isinstance(mac,str) and bool(HEX_RE.fullmatch(mac)) and mac not in macs,'Duplicate/invalid snooze address')
                require(type(r.get('always')) is bool and integer(r.get('remaining_ms_at_capture'),0,4294967295),'Invalid snooze timing')
                macs.add(mac); snoozes.append(r)
            else: raise ProtocolError('Unexpected STATE record/order')
        require(integer(end.get('ignore_count'),0,64) and end['ignore_count']==len(ignores),'STATE ignore count mismatch')
        require(integer(end.get('snooze_count'),0,32) and end['snooze_count']==len(snoozes),'STATE snooze count mismatch')
        return dict(settings={k:middle[0][k] for k in ('alert_filter','autoquiet')},watch=watch,
                    ignores=ignores,snoozes=snoozes,consistency='per_module',snooze_consistency='best_effort_at_capture')

    def read_list(self):
        offset=0; count=None; rows=[]; ids=set()
        while True:
            records=self.call('LIST',offset); begin,end=records[0],records[-1]
            require(begin.get('consistency')=='page' and type(begin.get('offset')) is int and begin['offset']==offset,'LIST page consistency/offset mismatch')
            n=begin.get('captured_count')
            require(integer(n,0,64) and (count is None or n==count),'LIST count changed between pages; refresh explicitly')
            count=n; page=records[1:-1]
            require(len(page)==min(8,max(0,count-offset)),'LIST page row count mismatch')
            for i,r in enumerate(page):
                require(type(r.get('offset')) is int and r['offset']==offset+i,'LIST row offset mismatch')
                device(r,True)
                require(r['id'] not in ids,'Duplicate LIST identity; inter-page log mutation, refresh explicitly')
                ids.add(r['id']); rows.append(r)
            require(type(end.get('returned_count')) is int and end['returned_count']==len(page),'LIST returned count mismatch')
            next_offset=end.get('next_offset')
            expected=offset+len(page) if offset+len(page)<count else None
            require('next_offset' in end and next_offset==expected and (next_offset is None or type(next_offset) is int),'Invalid LIST next page')
            if next_offset is None: break
            offset=next_offset
        # Compatibility fields for the existing log/alias/search view; no address normalization.
        return [dict(r,row=i,type_code=r['type'],type=r['type_label'],mac=r['mac_hex'],
                     state=r['presence'],address_valid=True) for i,r in enumerate(rows)]


class Adapter(SnapshotReads):
    def __init__(self,transport):
        self.transport=transport; self.rid=0; self.boot=None; self.caps=None
        self.ready=False; self.records=[]; self.state=None; self.last_read=None
        self.outcome=None

    def call(self,op,*args):
        self.rid+=1
        if self.rid>4294967295: raise ProtocolError('Request id exhausted; reconnect explicitly')
        cmd=(f'SQM1 {self.rid} CAPS' if op=='CAPS' else
             f'SQM1 {self.rid} {self.boot} {op}'+(' '+' '.join(str(a) for a in args) if args else ''))
        validate_command(cmd,PROFILE)
        decoder=Decoder(self.rid,None if op=='CAPS' else self.boot,op)
        try:
            text=self.transport.request(cmd)
            decoder.feed(text.encode('utf-8'))
            return decoder.finish()
        except Exception:
            self.ready=False
            raise

    def negotiate(self):
        caps=self.call('CAPS')[0]
        require(caps.get('build')==PROFILE and caps.get('board')=='cyd-next','Unreviewed firmware profile/board')
        require(isinstance(caps.get('firmware'),str) and len(caps['firmware'])<=64,'Invalid firmware identifier')
        require(all(type(caps.get(k)) is int and caps[k]==v for k,v in [('max_request_bytes',127),('max_response_bytes',1024),('max_page_rows',8)]),'Unsupported protocol bounds')
        require(isinstance(caps.get('capabilities'),dict) and all(caps['capabilities'].get(k) is True for k in REQUIRED),'Incomplete management capabilities')
        if self.boot is not None:
            require(self.boot==caps['boot'],'Boot changed; disconnect and reconnect explicitly')
        self.boot=caps['boot']; self.caps=caps

    def get(self,id):
        r=self.call('GET',id)[0]
        device(r,id.startswith('d:'))
        require(r['id']==id,'GET returned another identity')
        return r

    def refresh(self):
        self.ready=False
        try:
            self.negotiate()
            state=self.read_state(); rows=self.read_list()
            self.state=state; self.records=rows; self.last_read=time.time(); self.ready=True
        except Exception:
            self.ready=False
            raise

    def validate_mutation(self,payload):
        if not isinstance(payload,dict): raise ValueError('Expected mutation object')
        op=payload.get('op')
        if op not in MUTATIONS: raise ValueError('Unsupported mutation; no snooze or console operation')
        expected={'op','boot','value'}|({'id'} if op in ('IGNORE','WATCH') else set())|({'expected_watch_id'} if op=='WATCH' else set())
        if set(payload)!=expected: raise ValueError('Unexpected mutation fields')
        require(self.ready and self.last_read is not None and time.time()-self.last_read<=60,'Fresh capability/state/list read required before writing')
        require(payload['boot']==self.boot,'Stale browser boot token')
        value=payload['value']
        if type(value) is not int or value not in ((0,1) if op in ('IGNORE','WATCH') else (0,1,2) if op=='ALERT_FILTER' else (0,5,10)):
            raise ValueError('Invalid mutation value')
        if op in ('IGNORE','WATCH'):
            id=payload['id']
            known={r['id'] for r in self.records}|{r['id'] for r in self.state['ignores']}
            if self.state['watch']['id']: known.add(self.state['watch']['id'])
            require(identity(id) and id in known,'ID was not issued in the current board view')
            if op=='IGNORE': require(not id.startswith('w:'),'Watch identity cannot modify ignore storage')
            else:
                require(not id.startswith('i:') and not (id.startswith('w:') and value),'Invalid watch identity/action')
                require(payload['expected_watch_id'] is None or identity(payload['expected_watch_id'],'w'),'Invalid expected watch identity')
        return op

    def mutate(self,payload):
        op=self.validate_mutation(payload)
        self.ready=False  # A refused/malformed preflight also requires an explicit fresh read.
        value=payload['value']; original_id=payload.get('id'); target=original_id
        # Read before sending any write, including replacement/stale-unwatch protection.
        before=self.read_state()
        current=self.get(original_id) if original_id else None
        if current and original_id.startswith('d:'):
            require(current['writable'] if op=='IGNORE' else current['watchable'],'Board marks record unavailable for this operation')
        if op=='WATCH':
            require(before['watch']['id']==payload['expected_watch_id'],'Watch target changed; refresh before replacing/clearing')
            if not value:
                require(before['watch']['id'] is not None and (current.get('watched') is True if original_id.startswith('d:') else original_id==before['watch']['id']),'Unwatch target is not the current session watch')
        # Reverse-compatible, MAC-global ignores must be removed by the exact matched storage ID.
        if op=='IGNORE' and not value and current['ignored']:
            target=current['matched_ignore_id']
            require(target in {r['id'] for r in before['ignores']},'Matched ignore ID not found in fresh STATE')
        self.ready=False
        try:
            ack=self.call(op,*(([target,value]) if target else [value]))[0]
            require(ack.get('op')==op and type(ack.get('requested_value')) is int and ack['requested_value']==value,'Acknowledgement operation/value mismatch')
            if target: require(ack.get('id')==target,'Acknowledgement identity mismatch')
            require(type(ack.get('changed')) is bool and ack.get('status') in ('ok','unchanged','error'),'Invalid mutation status')
            if ack['status']=='error':
                require(ack.get('code')=='storage_failed' and ack.get('persistence')=='unknown','Invalid failure acknowledgement')
                self.outcome=dict(outcome='unknown',op=op,persistence='unknown',message='Storage failed; disk may differ from RAM. No retry. Explicit refresh required.')
                return self.outcome
            require(ack['changed']==(ack['status']=='ok'),'Inconsistent changed/status acknowledgement')
            allowed=('session_only',) if op=='WATCH' else ('verified_nvs',) if op=='IGNORE' else ('verified_nvs','unchanged_unverified')
            require(ack.get('persistence') in allowed,'Unknown persistence semantics')
            require(not (ack['changed'] and ack['persistence']=='unchanged_unverified'),'Changed settings durability not verified')
            settings(ack)
            require('watch_id' in ack and (ack.get('watch_id') is None or identity(ack['watch_id'],'w')),'Invalid acknowledged watch identity')
            if target:
                # Result lacks a top-level GET id shape for settings only.
                device(ack)
            after=self.read_state()
            observed=self.get(original_id) if original_id and original_id.startswith('d:') else None
            if op=='IGNORE':
                require(ack['ignored']==bool(value),'Acknowledged ignore state mismatch')
                if observed:
                    require(observed['ignored']==bool(value),'Ignore GET read-back mismatch')
                    require(observed['matched_ignore_id']==ack['matched_ignore_id'],'Ignore matched ID read-back mismatch')
                if value:
                    require(ack['matched_ignore_id'] in {r['id'] for r in after['ignores']},'Ignore missing from STATE read-back')
                else: require(target not in {r['id'] for r in after['ignores']},'Removed ignore still in STATE read-back')
            elif op=='WATCH':
                require(after['watch']['id']==ack.get('watch_id'),'Watch STATE read-back mismatch')
                if value:
                    require(identity(ack.get('watch_id'),'w') and identity_address(ack['watch_id'])==identity_address(original_id),
                            'Acknowledged watch address does not match the requested target')
                    require(identity(ack.get('watch_id'),'w') and observed and observed['watched'] and observed['watch_id']==ack['watch_id'],'Watch GET read-back mismatch')
                else:
                    require(ack.get('watch_id') is None and (observed is None or not observed['watched']),'Unwatch read-back mismatch')
            else:
                field='alert_filter' if op=='ALERT_FILTER' else 'autoquiet'
                require(ack.get(field)==value and after['settings'][field]==value,'Settings STATE read-back mismatch')
            # Republish only fully validated independent reads. A failed final read is unknown, not confirmed.
            rows=self.read_list()
            self.state=after; self.records=rows; self.last_read=time.time(); self.ready=True
            self.outcome=dict(outcome='confirmed',op=op,persistence=ack['persistence'],changed=ack['changed'],
                              message='Acknowledged and independently read back; '+ack['persistence']+'. No power-loss guarantee.')
        except Exception as exc:
            self.ready=False
            self.outcome=dict(outcome='unknown',op=op,persistence='unknown',code=getattr(exc,'code',None),message=str(exc)+'. Outcome unknown; do not retry. Refresh explicitly.')
        return self.outcome
