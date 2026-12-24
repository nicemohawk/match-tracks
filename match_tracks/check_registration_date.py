"""Check ``LEGACY_REGISTRATION_CLOSES_AT`` around a deploy; reads the configuration only.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    python -m match_tracks.check_registration_date

Prints the closing date and the days remaining. Exits 1 when the date is unset,
in the past or more than 60 days ahead.
"""

import sys

from match_tracks import app
from match_tracks.legacy_registration import closing_date_line, closing_date_problem


def main():
    closes_at = app.config.get('LEGACY_REGISTRATION_CLOSES_AT')
    if closes_at is None:
        sys.exit('LEGACY_REGISTRATION_CLOSES_AT is not set')
    print(closing_date_line(closes_at))
    problem = closing_date_problem(closes_at)
    if problem:
        sys.exit(f'STOP: {problem}')
    print('OK')


if __name__ == '__main__':
    main()
