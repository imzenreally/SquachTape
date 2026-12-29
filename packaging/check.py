"""Check a clean, assembled build tree offline. Not a substitute for privacy review."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def check(condition, message):
    if not condition:
        raise SystemExit(message)


def main():
    rules = (ROOT / '.dockerignore').read_text().splitlines()
    check(rules[0] == '**', 'Build context must default deny')
    paths = []
    for rule in rules[1:]:
        check(rule.startswith('!') and '..' not in rule and not rule.startswith('!/'), 'Unexpected context rule')
        pattern = rule[1:]
        check(pattern == 'squachwatch/*.py' or not re.search(r'[*?\[]', pattern), 'Unexpected wildcard')
        matches = list(ROOT.glob(pattern))
        check(matches, 'Missing: ' + pattern)
        for path in matches:
            check(path.is_file() and path.resolve() == path, 'Not a regular unlinked path: ' + pattern)
            paths.append(path)
    notice = (ROOT / 'NOTICE.md').read_text()
    for path in sorted(paths):
        name = path.relative_to(ROOT).as_posix()
        print(name, flush=True)
        if path.suffix in ('.png', '.ttf', '.h', '.cpp') or name == 'LICENSE':
            check(hashlib.sha256(path.read_bytes()).hexdigest() in notice, 'Digest absent from NOTICE: ' + name)
        elif path.name == 'OFL.txt':
            check('SIL OPEN FONT LICENSE Version 1.1' in path.read_text(), 'Check font license: ' + name)
        elif path.suffix in ('.py', '.html', '.css', '.js', '.json', '.md'):
            check(not re.search(r'/(?:Users|home)/[^/\s]+/|-----BEGIN [A-Z ]*PRIVATE KEY-----', path.read_text()), 'Review possible private material in ' + name)
    for args in (['tools/generate_upstream_info.py', '--check'], ['packaging/smoke.py', '--local']):
        subprocess.run([sys.executable, '-E', '-B', *args], cwd=ROOT, check=True)


if __name__ == '__main__':
    main()
