# Review: S30 departed members in team views

- Branch: origin/fix/claude_cli_s30-departed-members-in-team-views
- Base: origin/master (6fecccc3c8c06d9c36fb61492e5764512cb1c05d)
- Head: 8904a0d82c384c4b19ec3c83b0c734e612d0f1c0
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent (did not write the change)
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` -> 909 passed, 28 deselected

## Verified (no finding)

- Coverage: every team read surface that filters by team_code on Match / LiveStatus / MatchEvent / TeamLineup / TeamNext is covered: formation, stats, matches, live, events, lineup `slots`, next `in`; GET /teams/X members list already iterates active rows only. No other team view exists: /devices/<id>/matches and /export are own-device only (actor_denial); entitlement routes do not list members; there is no per-player stats endpoint. team_admin `_member_count` counts all rows, but that's an operator/admin count, not a member view.
- Blocks on events: `visible_device_ids = active - requesting_blocked_device_ids()` keeps blocked authors hidden; the existing gate test (`e-blocked` filtered) still passes.
- Indexing `active_members[device_id]` cannot KeyError: every query is constrained by `device_id__in=list(active_members)` (or derived from it).
- Pre-migrate_v3 rows lacking member_id/role: `active_members_by_device` filters only on `removed_at=None`, so such devices are included (member_id is backfilled by ensure_team_roles, which every touched view calls; lineup/next filtering keeps name slots and member slots whose id is active).
- Legacy Match/MatchEvent rows with device_id null are now excluded (`$in` never matches null). Previously stats grouped them under a `None` device and events listed them with member_id null; the doc states authorless events are no longer listed. Improvement, not a regression.
- `device_id__in` size: bounded by the team's active roster; trivial for Mongo.
- Soft-remove then restore: row reactivated with same member_id, so matches, stats, formation, events and stored lineup/next slots return; live returns on next POST (snapshot deleted on removal). Restored captain demoted to player and `reassign_captain` now guarantees a captain (race test added).
- Leave then rejoin: new member_id; history (device-keyed uploads) returns; old lineup/next slots stay hidden (new id) -- consistent with the doc, which promises only history for rejoiners.
- LiveStatus deletion: LiveStatus is one row per device (primary key device_id); `delete()` is filtered on `team_code=` the left/removed team, so a snapshot for another team is untouched.
- No regression to untagging: master's leave_team also did not untag Match.team_code.

## Findings

### S30-1 -- Low (pre-existing, out-of-scope note confirmed) -- match_tracks/comments.py:63-66
Scenario: member B leaves or is removed. Their matches keep `team_code`, and their match uuids were already exposed to teammates via `GET /teams/X/events` (`match_uuid`). `_comment_access_denial` only checks the caller's membership in `match.team_code`, so current members can still `GET`/`POST /matches/<B's uuid>/comments` after B has departed, while B (no longer a member) is refused on comments for their own match. Not a regression (master behaves the same) and the data is chat, not tracks, so severity is Low. However, it contradicts the new doc line that a departed member's data leaves "every team view".
Fix: in `_comment_access_denial`, for a team match whose `match.device_id` has no active membership in `match.team_code`, answer as for a non-member (or allow only the match's own device), or state the exception in docs/BACKEND_DEVICE_REGISTRATION.md.

### S30-2 -- Low -- match_tracks/teams.py:415-419
Scenario: coach C sets the lineup, then leaves or is removed. `GET /teams/X/lineup` still returns `updated_by: <C's display name>`, so the departed member's name stays in a team view. (Erasure clears `updated_by_device`, but leave/remove don't.)
Fix: return `updated_by: null` when `lineup.updated_by_device` is not in `memberships.active_members_by_device(canonical)`. Do this at read time, so a restore brings the name back.
