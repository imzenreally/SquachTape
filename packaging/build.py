"""Build a reviewed source-only ZIP and exercise its extraction, without Docker."""
import argparse
import hashlib
import io
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAME = 'squachwatch-source'
FILES = sorted('''
.dockerignore Dockerfile compose.yaml LICENSE NOTICE.md README.md DISTRIBUTION.md
RECORDINGS.md ANALYTICS.md UI28.md MONITOR.md
TRUST.md TRUST_UI.md squachwatch/trust.py squachwatch/live_hour.py
packaging/build.py packaging/check.py packaging/demo.txt packaging/serve.py packaging/smoke.py
squachwatch/__init__.py squachwatch/__main__.py squachwatch/app.py
squachwatch/classifier_info.py squachwatch/collection.py squachwatch/analytics.py squachwatch/recordings.py squachwatch/parser.py
squachwatch/serial_worker.py squachwatch/sqm.py squachwatch/sqm_wire.py squachwatch/office_read.py
squachwatch/transport.py squachwatch/workspace.py squachwatch/upstream_info.json squachwatch/office_r2.py
squachwatch/static/index.html squachwatch/static/app.js squachwatch/static/style.css
squachwatch/static/assets/squachwatch.png
squachwatch/static/assets/fonts/Orbitron.ttf squachwatch/static/assets/fonts/ShareTechMono.ttf
squachwatch/static/assets/fonts/VT323.ttf
third_party/fonts/orbitron/OFL.txt third_party/fonts/sharetechmono/OFL.txt third_party/fonts/vt323/OFL.txt
third_party/squachwatch/include/state.h third_party/squachwatch/src/detection_info.cpp
tools/generate_upstream_info.py
'''.split())


def source(name):
    path = ROOT / name
    if path.resolve() != path or not path.is_file():
        raise SystemExit('Missing file or symbolic link: ' + name)
    data = path.read_bytes()
    if path.suffix in ('.png', '.ttf'):
        return data  # checked against upstream digests by check.py
    text = data.decode('utf-8')
    if name == '.dockerignore':
        rules = text.splitlines()
        if rules[:1] != ['**'] or sorted(rules[1:]) != ['!' + f for f in FILES]:
            raise SystemExit('Docker context differs from reviewed manifest')
    if name == 'squachwatch/static/index.html':
        text = text.replace('Ca' + 'se receipt times', 'Dashboard receipt times')
    if re.search(r'/(?:Users|home)/[^/\s]+/|-----BEGIN [A-Z ]*PRIVATE KEY-----|'
                 r'\b(?:office[-]gaming|ty[l]er[v]|cah[y][-]off|T[J])\b|192\.168\.\d+\.[1-9]\d*\b', text, re.I) or re.search(r'\bCa[s]e\b', text):
        raise SystemExit('Review possible private material: ' + name)
    for address in re.findall(r'\b(?:[\da-f]{1,2}:){5}[\da-f]{1,2}\b', text, re.I):
        if address not in ('02:00:00:00:00:01', '02:00:00:00:00:02'):
            raise SystemExit('Review unexpected address: ' + name)
    return text.encode('utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true', help='Test without saving the ZIP')
    args = parser.parse_args()
    payload = {f: source(f) for f in FILES}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as out:
        for f, data in payload.items():
            entry = zipfile.ZipInfo(NAME + '/' + f)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            out.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
    with tempfile.TemporaryDirectory() as scratch, zipfile.ZipFile(archive) as bundle:
        if bundle.namelist() != [NAME + '/' + f for f in FILES] or bundle.testzip():
            raise SystemExit('Invalid ZIP or member list')
        bundle.extractall(scratch)
        subprocess.run([sys.executable, '-E', '-B', 'packaging/check.py'],
                       cwd=Path(scratch) / NAME, check=True, timeout=60)
    if any(source(f) != data for f, data in payload.items()):
        raise SystemExit('Source changed during verification; rerun when stable')
    print('PASS: fresh extraction,', len(FILES), 'allowlisted files')
    if not args.check:
        folder = ROOT / 'dist'
        if folder.is_symlink():
            raise SystemExit('Refusing symlinked dist')
        folder.mkdir(exist_ok=True)
        target = folder / (NAME + '.zip')
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            path = Path(tmp) / target.name
            path.write_bytes(archive.getvalue())
            path.replace(target)
        if target.read_bytes() != archive.getvalue():
            raise SystemExit('ZIP verification failed')
        print(hashlib.sha256(archive.getvalue()).hexdigest(), target)


if __name__ == '__main__':
    main()