# Follow-up review: S25 legacy teams migration (PR #55)

- Branch: `origin/fix/claude_cli_s25-legacy-teams-migration`
- Base: `origin/master` (ce44dcf)
- Head: a28e29431c4f10181aae16c7056d077d400de404
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent (did not write the change)
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. pytest tests/ -q` on head: 818 passed, 28 deselected.

## Findings

### S25-1x-1 (Low): on a legacy team, leaving hands ownership to a non-original captain, but erasure leaves the same captain unable to claim it
`match_tracks/privacy.py:210`, `match_tracks/team_admin.py:204-205`, `match_tracks/memberships.py:270`

Scenario (reproduced on head with a throwaway test):
1. Legacy team, original member A. `migrate_v3` runs, then A claims the team (owner).
2. B joins later and is approved (not an original member).
3. **A leaves:** `reassign_captain` makes B captain and `hand_ownership_to_captain` makes B the owner. B can `PATCH` the team (200).
4. **Same setup, but A erases the device (`DELETE /devices/A`, 202):** `delete_device_data` unsets the owner. `reassign_captain` makes B captain, and A is pulled from `legacy_member_device_ids` (now `[]`). `POST /teams/<code>/claim` as B returns `403 not_original_member`. No device can own the team again, so rename and archive are operator-only for good.

The ownership rule depends on how the owner left. Hand-off already trusts an approved later joiner with ownership, and claim refuses that same device. After migration, `join_team` holds every non-original joiner of a memberless legacy team for approval, and a migrated legacy team is `approval` unless its captain opens it. So every captain is an original member, approved by a captain, or admitted under a policy the captain chose. The claim check adds little protection once the team is migrated.

Fix (pick one, and test it):
- (a) In `delete_device_data`, call `hand_ownership_to_captain(team_code, device_id)` after `reassign_captain`, as leave and remove do, instead of unsetting the owner.
- (b) Keep the original-member claim check only while the team is unmigrated (`team.join_policy is None`).

Either way, update the `privacy.py:207-209` comment and `test_captain_who_joined_after_migration_cannot_claim` (`tests/test_legacy_teams.py:89`) to match.

### S25-1x-2 (Low): migrate_v3 is now required before the new build serves and is destructive, but its docstring says the opposite, and the runbook doesn't name the lockout
`match_tracks/migrate_v3.py:3-5`, `docs/DEPLOY_RUNBOOK.md:111-130`

Since S23-1, `is_member` is the `device_teams` row alone. Until `migrate_v3` runs, a V1 device whose only link is `Player.team_code` gets two effects:
- It gets `403 not_a_member` on `/teams/<code>/stats`, live, comments and formation.
- `_drop_unauthorized_team_tags` (`routes.py:501-531`) stores its uploads **untagged**. That loss is permanent, because the migration doesn't re-tag them.

`clear_stale_default_teams` also nulls `Player.team_code` (restoring needs the backup). Yet the module docstring still says "Additive and safe to re-run. The lazy backfill in `memberships.ensure_team_roles` keeps live reads correct regardless". `ensure_team_roles` creates no memberships, so that sentence is no longer true.

The runbook ordering is correct (step 5 before `web=1`). But the step-5 "Until it runs, the new build..." paragraph lists only the safety side. It omits that default-only members are locked out and their uploads untagged.

Fix: change the docstring to say the migration is required before the V3 build serves, and that step (d) removes data. Add one sentence to runbook step 5 naming the lockout and the permanent untagging.

## Checked, no finding

- **Claim rule (item 1).**
  - `is_legacy_team and not is_original_member` gates claim only for legacy teams. Modern teams whose owner erased are claimable (S25-1 regression test present).
  - Leave and remove both call `reassign_captain` then `hand_ownership_to_captain`. Erasure pulls the device from `legacy_member_device_ids` (leaving `[]`, so the team stays legacy).
  - The only inconsistency is S25-1x-1.
- **S23-1 callers (item 2).**
  - `is_member` is used by `require_member` (comments, formation, live, team stats, `team_admin.claim`), `principal_may_read_team`, `device_owns_team` (owner powers, entitlement team attach/captain checks) and `_drop_unauthorized_team_tags`.
  - Stats aggregate over `Match.team_code` plus active rows, never `Player.team_code`.
  - Entitlement team gating (`require_team_features`) and `grant_legacy_team_complimentary.py` don't read `Player.team_code`.
  - Export reads membership rows.
  - `team_admin._member_count` still counts `Player.team_code` devices, but that is a count only and harmless (it also counts removed rows; that predates this change).
- **Can a team with a `join_policy` have members without rows?** No.
  - Every team on prod (PR #14, `30c7e11`) has no `join_policy`: that build's model doesn't declare it. So every prod team is legacy and in the backfill set.
  - In the new build only `POST /teams` creates teams, always with a `join_policy` and a creator row. `join_team` never creates teams.
  - Uploads set `Player.team_code` only to a tag that survived `is_member`.
  - Leave and remove clear the matching `Player.team_code`.
- **Backfill scope.**
  - `unmigrated_team_codes` uses exact codes, and PR #14 stores `Player.team_code` and `Team.code` as the same string via `_ensure_team`.
  - A default team naming a team with no `Team` row gets no row and is cleared. Its stats route 404s anyway.
  - An interrupted run is safe to resume. Backfill runs before the move, and the move runs before the clear. A partly moved set still backfills the unmigrated teams, and the clear only follows the backfill.
- **Runbook (item 3).**
  - `config:set/unset --no-restart` is correct. PR #14's `config.py` reads only `MONGO_URL` and `DEV_ACCEPT_ANY_API_KEY` from the env, so an early restart under the new config doesn't change it. No `app.json` (no `formation`, no predeploy/release scripts) and no `CHECKS` file.
  - `ps:scale web=0` persists across deploys, so `git push dokku master:main` builds and releases without starting web.
  - `dokku run` uses the app's latest built image with its config, so the `ENV=prod` boot checks pass (certs ship in `certs/`, the config was set in item 1).
  - `env PYTHONPATH=. python scripts/...` is needed and correct for the scripts (cwd `/app`). `python -m match_tracks.migrate_v3` needs no `PYTHONPATH`.
  - `mongodump/mongorestore --uri --gzip --archive --drop` is correct. The runbook already tells the operator to check whether `mongo:import` drops.
  - The forced push to the dokku remote is correct.
- **Open decision (item 4): leavers under PR #14.**
  - Under PR #14, `leave_team` deletes the row and keeps `Player.team_code`, and `is_member` (`30c7e11:memberships.py:19-27`) still admits the device through that default. Every upload tagged with the team also rewrites `Player.team_code` and passes.
  - So a "left" device still has access on prod today. Backfilling a row reproduces its current access and doesn't widen it. The remaining effects are small: it appears in the members list and counts as an original member.
  - The proposed `db.sport_profiles.countDocuments()` check for whether `migrate_v2` ran is **not sound**. PR #14 seeds `sport_profiles` lazily in `sports_config.plausibility_bounds`/`all_profiles` (`30c7e11:match_tracks/sports_config.py:92-94,111-112`), which every track ingest calls (`field_service.py:253`). Prod will have profiles whether or not `migrate_v2` ran.
  - Even if `migrate_v2` did run, a missing row can't separate a leaver from a device whose default team changed on a later upload.
  - Recommendation: accept the backfill as written. Print the number of rows created per team in the migration output so the operator can spot anything unexpected, and let captains remove members through the normal route.
