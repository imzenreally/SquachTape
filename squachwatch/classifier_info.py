"""GPL-3.0: pinned upstream general INFO import; original sources/headers vendored.
Never infer a sighting's confidence/vendor/signature from a type or address prefix.
"""
import json
from pathlib import Path
DATA=json.loads(Path(__file__).with_name('upstream_info.json').read_text())
BY_LABEL={r['label']:r for r in DATA['types']}
BY_CODE={r['type_code']:r for r in DATA['types']}

def confidence_for(record):
    value=record.get('confidence')
    if type(value) is int and value in (0,1,2):
        return dict(value=value,label=('LOW','MEDIUM','HIGH')[value],source='board_sighting',
                    explanation='Reported per sighting by firmware; not a type grade, prefix assessment or proof of ownership.')
    return dict(value=None,label='UNKNOWN',source='not_exported',explanation='Stock LOG does not export per-sighting confidence. Never inferred from the type or MAC prefix.')

def info_for(record):
    # SQM1's actual label remains authoritative in the list; the numeric type selects general INFO.
    info=BY_CODE.get(record.get('type_code')) if type(record.get('type_code')) is int else BY_LABEL.get(record.get('type'))
    if info is None: return None
    vendor=record.get('vendor') if isinstance(record.get('vendor'),str) else None
    return dict(info,source_commit=DATA['source_commit'],scope='general_type_info_not_match_reason',
                vendor=vendor,actual_match_reason=None,
                limitation=('Board vendor label is exported; the signature rule/name is not. ' if vendor is not None else
                            'This response exports no vendor, name or signature reason. ')+
                           'General upstream type INFO cannot identify which rule matched this sighting.')
