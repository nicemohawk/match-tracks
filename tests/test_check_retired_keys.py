"""scripts/check_retired_keys.py: a retired key can't be quoted anywhere new."""

import hashlib

from scripts.check_retired_keys import check_files, find_retired_keys

FAKE_KEY = 'zq-9xw'
KEY_OPTIONS = {'key_hashes': {hashlib.sha256(FAKE_KEY.encode()).hexdigest(): 'a fake key'},
               'key_length': len(FAKE_KEY)}


def test_key_is_found_inside_punctuation_and_in_any_case():
    text = f'first line\nsend `APIKey {FAKE_KEY}`, or {{"{FAKE_KEY.upper()}": 1}}\n'
    assert find_retired_keys(text, **KEY_OPTIONS) == [(2, 'a fake key'), (2, 'a fake key')]
    assert find_retired_keys('nothing to see\n', **KEY_OPTIONS) == []


def test_new_occurrences_fail_and_the_message_never_quotes_the_key(tmp_path):
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'new.md').write_text(f'key {FAKE_KEY}')
    (tmp_path / 'old.md').write_text(f'key {FAKE_KEY}')
    (tmp_path / 'grown.md').write_text(f'{FAKE_KEY} {FAKE_KEY}')
    (tmp_path / 'tests' / 'test_x.py').write_text(FAKE_KEY)
    (tmp_path / 'not-utf8.txt').write_bytes(b'\xff\xfe' + FAKE_KEY.encode())

    problems = check_files(
        ['new.md', 'old.md', 'grown.md', 'tests/test_x.py', 'not-utf8.txt', 'gone.md'],
        root=tmp_path, allowed={'old.md': 1, 'grown.md': 1}, **KEY_OPTIONS)

    assert [problem.split(':')[0] for problem in problems] == ['grown.md', 'new.md', 'not-utf8.txt']
    assert FAKE_KEY not in ' '.join(problems)


def test_allowance_must_be_lowered_when_text_is_cleaned_up_or_deleted(tmp_path):
    (tmp_path / 'cleaned.md').write_text(FAKE_KEY)
    problems = check_files(['cleaned.md'], root=tmp_path,
                           allowed={'cleaned.md': 2, 'deleted.md': 1}, **KEY_OPTIONS)
    assert ['lower its ALLOWED_OCCURRENCES' in problem for problem in problems] == [True, True]
