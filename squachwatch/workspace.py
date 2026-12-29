"""Private host-local metadata. Exact received strings are keys, never identities.

Aliases deliberately retain the existing aliases.json authority (including unseen
keys). No destructive alias migration or second name database is introduced.
"""
import copy
import json
import os
import tempfile

DEFAULT = dict(notes='', tags=[], pinned=False, hidden=False)
MAX_FILE = 4 * 1024 * 1024

def text(value, limit, multiline=False):
    if not isinstance(value, str) or len(value) > limit or any(
            (ord(c) < 32 and not (multiline and c == '\n')) or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError('Invalid local text or length')
    return value

def changes_valid(changes):
    if not isinstance(changes, dict) or not changes or not set(changes) <= set(DEFAULT):
        raise ValueError('Only notes, tags, pinned and hidden are accepted')
    for k, v in changes.items():
        if k in ('pinned', 'hidden') and type(v) is not bool:
            raise ValueError('Local flags must be booleans')
        if k == 'notes': text(v, 1000, multiline=True)
        if k == 'tags':
            if not isinstance(v, list) or len(v) > 12:
                raise ValueError('At most 12 tags required as a list')
            for tag in v:
                text(tag, 32)
                if not tag or tag != tag.strip() or ',' in tag:
                    raise ValueError('Tags must be nonempty, trimmed and comma-free')
            if len(set(v)) != len(v): raise ValueError('Duplicate tags')

def filter_valid(value):
    if not isinstance(value, dict) or set(value) != {'search','type','presence','sort','show_hidden','tag','pinned_only'}:
        raise ValueError('Invalid saved filter fields')
    for k, n in (('search',200),('type',80),('tag',32)):
        text(value[k], n)
    if value['presence'] not in ('','here','gone') or value['sort'] not in ('row','rssi','hits','alias','type'):
        raise ValueError('Invalid filter choice')
    if type(value['show_hidden']) is not bool or type(value['pinned_only']) is not bool:
        raise ValueError('Invalid filter flag')

class Workspace:
    def __init__(self, state_dir):
        self.path = state_dir / 'workspace.json'
        self.data = dict(version=1, addresses={}, filters={})
        if self.path.exists():
            if self.path.stat().st_size > MAX_FILE: raise ValueError('Workspace too large; preserve and repair manually')
            self.data = json.loads(self.path.read_text())
            self.validate(self.data)
            os.chmod(self.path, 0o600)

    @staticmethod
    def validate(data):
        if not isinstance(data, dict) or set(data) != {'version','addresses','filters'} or type(data['version']) is not int or data['version'] != 1:
            raise ValueError('Invalid workspace version; preserve and repair manually')
        if not isinstance(data['addresses'], dict) or len(data['addresses']) > 10000 or not isinstance(data['filters'], dict) or len(data['filters']) > 20:
            raise ValueError('Workspace storage limit exceeded')
        for address, fields in data['addresses'].items():
            text(address, 256)
            if not address: raise ValueError('Empty address')
            changes_valid(fields)
        for name, value in data['filters'].items():
            text(name, 40)
            if not name or name != name.strip(): raise ValueError('Invalid filter name')
            filter_valid(value)

    def local(self, address):
        return copy.deepcopy(dict(DEFAULT, **self.data['addresses'].get(address, {})))

    def commit(self, updated):
        self.validate(updated)
        body = json.dumps(updated, ensure_ascii=True).encode('utf-8')
        if len(body) > MAX_FILE: raise ValueError('Workspace storage limit exceeded')
        fd, temp = tempfile.mkstemp(prefix='.workspace-', dir=str(self.path.parent))
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(body); file.flush(); os.fsync(file.fileno())
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp): os.unlink(temp)
        self.data = updated

    def update(self, addresses, changes):
        changes_valid(changes)
        updated = copy.deepcopy(self.data)
        for address in addresses:
            updated['addresses'][address] = dict(updated['addresses'].get(address, {}), **copy.deepcopy(changes))
        self.commit(updated)

    def save_filter(self, name, value):
        text(name, 40)
        if not name or name != name.strip(): raise ValueError('Invalid filter name')
        if value is not None: filter_valid(value)
        updated = copy.deepcopy(self.data)
        if value is None: updated['filters'].pop(name, None)
        else: updated['filters'][name] = copy.deepcopy(value)
        self.commit(updated)
