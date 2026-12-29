"""Generate general INFO data from vendored pinned GPLv3 SquachWatch sources.
This imports explanations/labels, NOT a second classifier or a prefix assessment.
Original headers remain in third_party/squachwatch. Run from any directory.
"""
import hashlib
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[1]
SOURCE=ROOT/'third_party/squachwatch'
COMMIT='d5179a1d687151c5efeec63547b54021617c265d'

def build():
    state=(SOURCE/'include/state.h').read_text()
    info=(SOURCE/'src/detection_info.cpp').read_text()
    enum=state.split('enum class DetectionType : uint8_t {',1)[1].split('};',1)[0]
    enum=re.sub(r'//[^\n]*','',enum)
    codes={name:int(number) for name,number in re.findall(r'(\w+)\s*=\s*(\d+)',enum)}
    labels={codes[name]:json.loads('"'+label+'"') for name,label in re.findall(r'case DetectionType::(\w+):\s*return "((?:[^"\\]|\\.)*)";',state)}
    labels[0]='UNKNOWN'
    table=info.split('static const char* const EXPLAIN_TEXT[] = {',1)[1].split('\n};',1)[0]
    strings=re.findall(r'^\s*"((?:[^"\\]|\\.)*)",\s*$',table,re.M)
    assert len(strings)==codes['COUNT']==21,'Pinned source shape changed; review before regenerating'
    explanations=[json.loads('"'+s+'"') for s in strings]
    data={'source_commit':COMMIT,'upstream':'https://github.com/skizzophrenic/SquachWatch-CYD',
          'license':'GPL-3.0','scope':'General type INFO, not the actual signature/vendor match reason.',
          'source_sha256':{str(p.relative_to(SOURCE)):hashlib.sha256(p.read_bytes()).hexdigest() for p in [SOURCE/'include/state.h',SOURCE/'src/detection_info.cpp']},
          'types':[{'type_code':i,'label':labels[i],'explanation':text} for i,text in enumerate(explanations)]}
    return json.dumps(data,indent=2,ensure_ascii=True)+'\n'

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(); parser.add_argument('--check',action='store_true'); args=parser.parse_args()
    output=ROOT/'squachwatch/upstream_info.json'
    generated=build()
    if args.check:
        assert output.read_text()==generated,'Generated data differs'
        print('PASS: 21 general type explanations/labels match pinned vendored sources')
    else:
        output.write_text(generated)
        print('Generated',output)
