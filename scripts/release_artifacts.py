"""Retrieve only the release files approved by the maintainer in the merge commit."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def restore(group):
    # Only a trusted push to main or a release tag can opt into promotion.
    if os.environ['GITHUB_EVENT_NAME'] != 'push':
        return False
    message = git('log', '-1', '--format=%B')
    run = re.search(r'^Build-Run: ([0-9]+)$', message, re.M)
    if not run:
        if os.environ['GITHUB_REF_TYPE'] == 'tag':
            raise SystemExit('A release tag requires a reviewed Build-Run')
        return False
    tree = git('rev-parse', 'HEAD^{tree}')
    if f'Build-Tree: {tree}' not in message.splitlines():
        raise SystemExit('The reviewed tree does not match the checkout')
    expected = dict(re.findall(r'^Build-SHA256: ([A-Za-z0-9_.+-]+) ([0-9a-f]{64})$', message, re.M))
    directory = Path('dist')
    directory.mkdir()
    subprocess.run(['gh', 'run', 'download', run[1], '--name', group, '--dir', str(directory)], check=True)
    files = list(directory.iterdir())
    suffixes = ['.gz', '.whl'] if group == 'distributions' else ['.whl']
    if sorted(p.suffix for p in files) != suffixes:
        raise SystemExit(f'Unexpected file set for {group}')
    for path in files:
        if not path.is_file() or path.is_symlink() or path.name not in expected:
            raise SystemExit('Unexpected distribution')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != expected[path.name]:
            raise SystemExit(f'Failed SHA-256 verification for {path.name}')
        print(f'Verified {path.name} {digest} from run {run[1]}')
    return True


if __name__ == '__main__':
    reused = restore(sys.argv[1])
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'reused={str(reused).lower()}', file=output)
