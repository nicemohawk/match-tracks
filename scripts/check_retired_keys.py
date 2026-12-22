"""Fail when a retired app key is quoted somewhere new in the repo.

Docs, reviews and code should say "the old shared key" or "the seed-script
default" instead of quoting either string. The strings are stored here only as
SHA-256 hashes, so this file doesn't quote them. They are short, so the hashes
only avoid repeating them; they don't keep them secret.

Every window of the key length in every line of every tracked file is hashed,
ignoring case, so punctuation around a key doesn't hide it. It catches
accidental quoting, not a key split across lines. ``tests/`` is exempt.
Files that already held a key when this check was added must keep exactly that
count: lower it here when text is cleaned up, so it can only go down.

Run from the repo root: ``python scripts/check_retired_keys.py``.
"""

import hashlib
import subprocess
import sys
from pathlib import Path

KEY_LENGTH = 6
RETIRED_KEY_HASHES = {
    'b22ea88b5088dc7a809cf3dc45c72fd90de6ee898ee8a9869ee6eaad0097af1e': 'the old shared key',
    'd938dc7691a3a108c09a0887c00df2d42b3dcb89f4b1fec49488e0f92f601fba': 'the seed-script default',
}
EXEMPT_DIRECTORY = 'tests/'
# path -> occurrences allowed, both keys together.
ALLOWED_OCCURRENCES = {
    # Production refuses to boot with the old shared key, so it must name it.
    'match_tracks/__init__.py': 3,
    # Written before this check existed.
    'docs/DEPLOY_RUNBOOK.md': 6,
    'docs/HOTFIX_NO_DEFAULT_ADMIN_KEY.md': 17,
    'docs/review/00-master-baseline.md': 5,
    'docs/review/01-launch-security.md': 7,
    'docs/review/03-abuse-limits.md': 2,
    'docs/review/04-content-reports.md': 2,
    'docs/review/05-server-team-codes.md': 3,
    'docs/review/06-ugc-moderation.md': 1,
    'docs/review/09-device-auth-no-api-key.md': 2,
    'docs/review/16e-auth-config-hardening.md': 1,
    'docs/review/18-19-auth-fixes-and-certs.md': 1,
    'docs/review/24-26-events-and-prod-guards.md': 1,
    'docs/review/64-hotfix-disables.md': 15,
}


def find_retired_keys(text, key_hashes=RETIRED_KEY_HASHES, key_length=KEY_LENGTH):
    """``[(line number, key label), ...]`` for every retired key in ``text``."""
    label_by_window = {}
    found = []
    for line_number, line in enumerate(text.lower().splitlines(), start=1):
        for start in range(len(line) - key_length + 1):
            window = line[start:start + key_length]
            if window not in label_by_window:
                digest = hashlib.sha256(window.encode('utf-8')).hexdigest()
                label_by_window[window] = key_hashes.get(digest)
            if label_by_window[window]:
                found.append((line_number, label_by_window[window]))
    return found


def check_files(paths, root=Path('.'), allowed=ALLOWED_OCCURRENCES, **key_options):
    """Messages for every file whose retired-key count isn't the one it is allowed."""
    problems = []
    for path in sorted({*paths, *allowed}):
        if path.startswith(EXEMPT_DIRECTORY):
            continue
        try:
            text = (root / path).read_text(encoding='utf-8', errors='replace')
        except (FileNotFoundError, IsADirectoryError):
            text = ''  # deleted, or a submodule
        found = find_retired_keys(text, **key_options)
        limit = allowed.get(path, 0)
        if len(found) > limit:
            where = ', '.join(f'line {line} ({label})' for line, label in found)
            problems.append(f'{path}: {len(found)} retired key(s), {limit} allowed: {where}')
        elif len(found) < limit:
            problems.append(f'{path}: only {len(found)} retired key(s) left; '
                            f'lower its ALLOWED_OCCURRENCES from {limit}')
    return problems


def main():
    tracked = subprocess.run(['git', 'ls-files', '-z'], check=True, capture_output=True,
                             text=True).stdout.split('\0')
    problems = check_files([path for path in tracked if path])
    for problem in problems:
        print(problem)
    if problems:
        print('Say "the old shared key" or "the seed-script default" instead of quoting it.')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
