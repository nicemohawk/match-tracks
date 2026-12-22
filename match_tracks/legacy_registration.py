"""Registration of pre-1.0 devices: it closes on a configured date and is audited.

Every write by a device needs a secret in this build, so data stored under a
device id that has none was written before 1.0. The one exception is a
subscription an operator moved to a device, which may not have registered yet.
"""

import math
from collections import defaultdict
from datetime import datetime, timedelta

from flask import current_app

from match_tracks.models import (CommunityField, Device, DeviceSecret, DeviceTeamMembership,
                                 Entitlement, LiveStatus, Match, Player, SeedRequest, Team)

MAXIMUM_DAYS_AHEAD = 60  # a date further off than this is probably a typing error

# Checked: devices, players, matches, team memberships and owners, live status,
# seed requests, fields and (below) subscriptions. Comments and events alone
# don't count.
DEVICE_ID_FIELDS = (
    (Device, 'vendor_identifier'), (Player, 'device_id'), (Match, 'device_id'),
    (DeviceTeamMembership, 'device_id'), (Team, 'owner_device_id'),
    (LiveStatus, 'device_id'), (SeedRequest, 'device_id'), (CommunityField, 'device_id'),
)


def registration_closed(now=None):
    """True from ``LEGACY_REGISTRATION_CLOSES_AT`` on; never when it is unset."""
    closes_at = current_app.config.get('LEGACY_REGISTRATION_CLOSES_AT')
    return closes_at is not None and (now or datetime.utcnow()) >= closes_at


def days_remaining(closes_at, now=None):
    """Days until ``closes_at``, a started day counting whole; 0 once closed."""
    return max(0, math.ceil((closes_at - (now or datetime.utcnow())) / timedelta(days=1)))


def closing_date_problem(closes_at, now=None):
    """What is wrong with ``closes_at`` as the date of a new deploy, or None.

    Never a reason not to boot: the server restarts after the date too.
    """
    now = now or datetime.utcnow()
    if closes_at <= now:
        return 'the date is in the past: registration of pre-1.0 devices is closed'
    if closes_at - now > timedelta(days=MAXIMUM_DAYS_AHEAD):
        return f'the date is more than {MAXIMUM_DAYS_AHEAD} days ahead'
    return None


def closing_date_line(closes_at):
    """The date and the days remaining, for the boot log and the check command."""
    return (f'LEGACY_REGISTRATION_CLOSES_AT is {closes_at:%Y-%m-%dT%H:%M:%SZ}, '
            f'{days_remaining(closes_at)} day(s) remaining')


def known_to_server(device_id):
    """True when data is stored under ``device_id``; pre-1.0 if it also has no secret."""
    querysets = [model.objects(**{field: device_id}) for model, field in DEVICE_ID_FIELDS]
    querysets.append(Entitlement.objects(device_id=device_id, payer_moved_by__ne='operator'))
    return any(queryset.only('pk').as_pymongo().first() is not None for queryset in querysets)


def unregistered_holdings(team_roles):
    """``{device_id: [(role, team_code or None)]}`` for pre-1.0 devices with no secret.

    ``team_roles`` lists ``(role, team_code, device_id)`` for captains and
    owners; the subscriptions each device pays for are added here.
    """
    holdings = defaultdict(list)
    for role, team_code, device_id in team_roles:
        holdings[device_id].append((role, team_code))
    for row in Entitlement.objects(device_id__ne=None).only('device_id', 'team_code').as_pymongo():
        holdings[row['device_id']].append(('subscription', row.get('team_code')))
    registered = set(DeviceSecret.objects(device_id__in=list(holdings)).scalar('device_id'))
    return {device_id: held for device_id, held in sorted(holdings.items())
            if device_id not in registered and known_to_server(device_id)}
