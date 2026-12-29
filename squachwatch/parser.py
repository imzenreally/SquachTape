"""Preserve stock LOG observations; never turn a row index into identity."""
import csv
import re

HEADER = 'row,type,mac,rssi,hits,state,when'
ADDRESS = re.compile(r'^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$')


def parse_log(text):
    result = dict(declared_rows=None, records=[], warnings=[], locked=False, complete=False)
    started = False
    indices = set()
    for received_line in text.splitlines(keepends=True):
        line = received_line.strip()
        if re.search(r'\[(?:log|security)\].*(?:locked|unlock|denied)', line, re.I):
            result['locked'] = True
        count = re.fullmatch(r'\[log\]\s+(\d+) rows(?:, newest first)?', line)
        if count:
            # More than one dump is ambiguous, not a merged success.
            if result['declared_rows'] is not None:
                result['warnings'].append('Multiple LOG declarations received')
            result['declared_rows'] = int(count[1])
            continue
        if line == HEADER:
            started = True
            continue
        if not started or not line or line.startswith('['):
            continue
        if not re.match(r'^\d+,', line):
            continue
        if not received_line.endswith('\n'):
            result['warnings'].append('Unterminated LOG row; response may be truncated')
            continue
        try:
            fields = next(csv.reader([line], strict=True))
            if len(fields) != 7:
                raise ValueError('expected seven fields')
            row, kind, mac, rssi, hits, state, when = fields
            row, rssi, hits = int(row), int(rssi), int(hits)
            if row in indices or hits < 0 or not -127 <= rssi <= 0:
                raise ValueError('duplicate row or invalid numeric range')
            if not kind or not mac or not state or not when:
                raise ValueError('empty received field')
            indices.add(row)
            result['records'].append(dict(row=row, type=kind, mac=mac, rssi=rssi,
                                          hits=hits, state=state, when=when,
                                          address_valid=bool(ADDRESS.fullmatch(mac))))
        except (ValueError, csv.Error):
            result['warnings'].append('Malformed or duplicate LOG row')
    count = result['declared_rows']
    result['complete'] = (started and count is not None and
                          len(result['records']) == count and sorted(indices) == list(range(count)) and not result['locked'] and
                          not result['warnings'])
    if not result['complete']:
        result['warnings'].append('LOG unavailable, refused, or incomplete; not a fresh snapshot')
    return result


def parse_who(text):
    match = re.search(r'\[who\] board=([^\s]+) version=([^\s]+)', text)
    return {'board': match[1], 'version': match[2]} if match else None
