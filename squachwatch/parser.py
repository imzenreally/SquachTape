"""Preserve stock LOG observations; never turn a row index into identity."""
import re

HEADER = 'row,type,mac,rssi,hits,state,when'
ADDRESS = re.compile(r'^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$')


# Clock::formatStamp can also emit elapsed minutes. Never infer wall time.
STAMP = re.compile(r'(?:[0-9]{2,5}:[0-5][0-9]|--:--|(?:[1-9]|1[0-2])/(?:[1-9]|[12][0-9]|3[01]))')


def supported_fields(kind, mac, rssi, hits, state, when):
    """Shared storage bounds; wire syntax and stamp grammar are checked separately."""
    return (all(isinstance(v, str) and 1 <= len(v) <= 128 and v.strip() and v.isprintable()
                and '\ufffd' not in v for v in (kind, mac, state, when))
            and type(rssi) is int and -127 <= rssi <= 0
            and type(hits) is int and 0 <= hits <= 0xffffffff)


def parse_log(text):
    result = dict(declared_rows=None, records=[], warnings=[], locked=False, complete=False)
    started = False
    indices = set()

    def warn(code):
        # Only bounded, literal codes leave this boundary, never row contents.
        if code not in result['warnings']:
            result['warnings'].append(code)

    for received_line in text.splitlines(keepends=True):
        line = received_line.removesuffix('\n').removesuffix('\r')
        if re.search(r'\[(?:log|security)\].*(?:locked|unlock|denied)', line, re.I):
            result['locked'] = True
            warn('log_locked')
            continue
        count = re.fullmatch(r'\[log\]\s+([0-9]+) rows(?:, newest first)?', line)
        if count:
            if result['declared_rows'] is not None:
                warn('log_multiple_counts')
            elif len(count[1]) > 3 or int(count[1]) > 255:  # logDump: uint8_t
                warn('log_bad_count')
            else:
                result['declared_rows'] = int(count[1])
            continue
        if line == HEADER:
            if started:
                warn('log_duplicate_header')
            if result['declared_rows'] is None:
                warn('log_header_order')
            started = True
            continue
        if line.lstrip().startswith('[log]'):
            warn('log_bad_count')
        if not started or not line or line.startswith('['):
            continue
        if not received_line.endswith('\n'):
            warn('log_unterminated_row')
            continue
        try:
            # Firmware prints seven literal fields; never unquote or repair them.
            fields = line.split(',', 7)
            if len(fields) != 7 or not line.isprintable() or '\ufffd' in line or '[' in line or '"' in line:
                raise ValueError
            row, kind, mac, rssi, hits, state, when = fields
            if not (re.fullmatch('[0-9]{1,3}', row) and re.fullmatch('-?[0-9]{1,3}', rssi)
                    and re.fullmatch('[0-9]{1,10}', hits) and kind.strip() and mac.strip()
                    and state in ('here', 'gone', 'KEPT') and STAMP.fullmatch(when)):
                raise ValueError
            row, rssi, hits = int(row), int(rssi), int(hits)
            if row in indices:
                warn('log_duplicate_row')
                continue
            if not supported_fields(kind, mac, rssi, hits, state, when):
                raise ValueError
            if row != len(indices):
                warn('log_row_sequence')
            indices.add(row)
            result['records'].append(dict(row=row, type=kind, mac=mac, rssi=rssi,
                                          hits=hits, state=state, when=when,
                                          address_valid=bool(ADDRESS.fullmatch(mac))))
        except ValueError:
            warn('log_bad_row')
    count = result['declared_rows']
    if count is None:
        warn('log_missing_count')
    if not started:
        warn('log_missing_header')
    if count is not None and len(indices) != count:
        warn('log_count_mismatch')
    result['complete'] = not result['warnings']
    return result


def parse_who(text):
    match = re.search(r'\[who\] board=([^\s]+) version=([^\s]+)', text)
    return {'board': match[1], 'version': match[2]} if match else None
