"""One-off migration (T11-06): complimentary Team features for existing teams.

Team features were free before subscriptions, so every team that exists when
this runs gets one ``Entitlement`` row with ``source='legacy_complimentary'``
and its ``team_code``. The row stores no expiry: ``team_features`` reads
``LEGACY_TEAM_COMPLIMENTARY_EXPIRES`` (default ``2027-12-31``) on every check,
so ops change or remove the period with ``dokku config:set`` alone. A real
Team subscription on the team takes precedence.

Run it before the subscription build serves traffic. Safe to re-run: a team
that already has its row is skipped, but a re-run also covers teams created
since the first run.

    ENV=prod PYTHONPATH=. python scripts/grant_legacy_team_complimentary.py
"""

import sys
from datetime import datetime


def run():
    from match_tracks import app
    from match_tracks.entitlements import LEGACY_COMPLIMENTARY_SOURCE
    from match_tracks.models import Entitlement, Team

    with app.app_context():
        now = datetime.utcnow()
        granted = 0
        for team in Team.objects.only('code'):
            result = Entitlement.objects(
                team_code=team.code, source=LEGACY_COMPLIMENTARY_SOURCE).update_one(
                    upsert=True, full_result=True,
                    set_on_insert__product_id=LEGACY_COMPLIMENTARY_SOURCE,
                    set_on_insert__kind='team', set_on_insert__status='active',
                    set_on_insert__updated_at=now)
            if result.upserted_id is not None:
                granted += 1
        print(f'teams granted complimentary Team features: {granted}')


if __name__ == '__main__':
    sys.exit(run())
