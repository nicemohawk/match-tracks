# Review S31: stale-owner claim, narrowed migrate_v3, runbook rollback/secrets

- Branches: #60 `fix/claude_cli_s31a-stale-owner-claim` (6f756b2), #61 `fix/claude_cli_s31b-narrow-migrate-v3-backfill` (fc4c6ff), #62 `docs/claude_cli_s31c-runbook-rollback-and-secrets` (61d752d)
- Base: `origin/master` 1e1811b93381b431c62688f7927089bf7fd6ba81
- Head SHAs: 6f756b2f2e5bec8c986f3a4208806e7201763ab6 / fc4c6ff6167a6c68676739d0bb093e20ac18c60b / 61d752da4b153204a4d072bc6e83f39dec152cd7
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent (did not write the change)
- Date: 2026-12-21
- Tests at #62 head: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` → 925 passed, 28 deselected.

## Findings

### S31-1 (#61) Medium: the narrowed backfill doesn't narrow anything on real PR #14 data, so pre-deploy leavers are still re-admitted
`match_tracks/migrate_v3.py:96-110` (`plan_v3_migration` step (a)); runbook `docs/DEPLOY_RUNBOOK.md:210-215`.

On PR #14 (`30c7e11`), `Player.team_code` is written in one place only: `_upsert_player` in `routes.py:70-91`. Its only caller is `_upsert_match_from_session` (`routes.py:362-410`), which saves a `Match` with the same `team_code` in the same call. This has been true since `Player` and `Match` were introduced together in 47021c0. Uploads with `team_code=None` leave `Player.team_code` alone. A re-upload that re-tags a match re-tags `Player` too. Erase (`privacy.py:141-164`) deletes the `Match` and `Player` rows together. `leave_team` (`memberships.py:107-115`) hard-deletes the `device_teams` row and keeps `Player.team_code`.

So every `Player.team_code` in prod has a `Match` from that device tagged to that team. The exception is a one-day window (47021c0 → 7a8d8be) in which a 500 on a degenerate track could leave a Player without its Match. The test fixtures (`tests/test_migrate_v3.py:27-47`: a default team with an untagged match or a match for another team) are states PR #14 cannot produce.

Scenario: a device leaves team T under PR #14. Its `Player.team_code` is still T and it once uploaded a match tagged T. The migration gives it a new active row and records it in `legacy_member_device_ids`, so it may claim the team or take its empty captain seat. Its `joined_at` is its first match, so it can win the captain election over members who are still on the team. A departed owner in this state is backfilled too: `owner_change` (`:126`) no longer fires, the owner-first rule elects them captain, and after the migration #60's `claim_team` answers `already_owned` again. That is the exact M2 scenario the stack meant to close.

The runbook's "a default team with no tagged match (often a device that 'left' under PR #14 …) is cleared instead" is the wrong way round. A leaver almost always has a tagged match, and the cleared set is close to empty. The commit message claims the same. "Widens nothing relative to PR #14" is still true, because PR #14's `is_member` falls back to `Player.team_code`. The M3 goal (don't re-admit pre-deploy leavers) is not met.

Fix: tagged matches can't separate leavers from members, so use the signal that can. If `scripts/migrate_v2.py` ran in prod, every pre-V2 default-team player got a row then. After that, a PR #14 upload could only set `Player.team_code=T` for a device that was a member of T (by row or by the same fallback). So "`Player.team_code=T` and no `(device, T)` row" means the device left T. Check read-only in a prod shell whether migrate_v2 ran: count players with a `team_code` and no matching `device_teams` row, and look at the earliest `device_teams` rows against the V2 deploy date. If it ran, make no backfill the default (today's `--skip-first-run-backfill`) and keep the backfill behind a flag. Either way:
- Correct the runbook (`:210-215`), `CAPTAIN_APPROVED_JOINS.md` and the module docstring.
- Add that count to the dry-run preview.
- Replace the fixture-only test with one built from the PR #14 upload → leave sequence (upload tagged T, then delete the row).

### S31-2 (#61) Low: `--dry-run` builds indexes in prod; "writes nothing" is not literally true
`match_tracks/migrate_v3.py:76-86, 104` (the first `Team`/`DeviceTeamMembership`/`Player`/`Match` queries); runbook `:197-198`.

mongoengine 0.29.3 `Document._get_collection()` calls `ensure_indexes()` on first use when `auto_create_index` is unset (the default) and the client is primary (`mongoengine/document.py:230-234`). The dry run therefore creates the new build's indexes on shared collections:
- `teams`: `current_code`, `previous_code`
- `device_teams`: unique sparse `member_id`
- `matches`: `(device_id, recorded_at, uuid)`

These are compatible with PR #14's data, and a rollback's `mongorestore --drop` resets them. The harm is small: the doc claim is wrong, and an index build error (for example a conflict) would surface in the "harmless" preview. `_snapshot()` in the tests compares documents only, so the tests can't see this.

Fix: say "writes no documents (mongoengine still builds the new indexes)". Or set `auto_create_index` to False on the four models for the dry run.

### S31-3 (#61) Low: team labels print untrusted names raw, and the unsalted 8-hex hash of a legacy code can be reversed
`match_tracks/migrate_v3.py:52-54` (`team_label`), `main` `:247+`.

(a) PR #14's `patch_team` (`team_admin.py:59-80`) stores any owner-supplied `name` without validation, and PR #14 lets any device create or claim a team. A name containing `\n` can forge "team …:" or "move to captain approval" lines in the dry-run output that the operator is told to check. ANSI escapes reach the operator's terminal.

(b) Legacy codes are client-chosen and "may be guessable" (the runbook's own words). `sha256(code)[:8]` with no salt, printed next to the team's name, can be reversed by brute force for short codes. That defeats "never print codes" if the output is pasted anywhere (review packets, overseer messages). Device ids are UUIDs, so device hashes are fine. Collisions are not a concern: about 1e-4 at 1,000 teams, and the runbook's lookup prints every match.

Fix: print the name with `!r` (or strip control characters). For the label, key the hash with a server-side secret that is stable across runs, for example HMAC with a key from config, so dry run and real run still match. Or document that the output must not leave the operator's terminal.

### S31-4 (#62) Low: the backup proof can pass on an empty database when `MONGO_URL` has no database path (no-plugin route)
`docs/DEPLOY_RUNBOOK.md:49-55, 85-104, 127-137`.

The app connects with `mongoengine.connect(db='matchdb', host=MONGO_URL)` (`config.py` `MONGODB_DB = 'matchdb'`, `db.py:29-32`). mongoengine uses the URI's database only if the URI has one, else `matchdb`. The runbook's `mongosh … db = connect(<url>)` falls back to `test` when the URL has no path, so:
- COUNTS prints nothing, `<DB>` is `test`, and the docker check diffs two empty files and prints "backup restores".
- The section 3a and step 1/3/4 previews, the rollback drop list and the rollback COUNTS all run against the wrong database.

`mongodump`/`mongorestore` with a path-less URI handle all databases, so the dump and restore themselves are fine. URLs from the dokku Mongo plugin always carry the database, so this only affects the no-plugin route.

Fix: in the prod shell, use `connect(url)` only when the URL has a path, else `connect(url).getSiblingDB("matchdb")`, and say that `db.getName()` must equal the app's database. Make the backup proof also require that COUNTS lists `teams`, `players` and `matches` with non-zero counts.

### S31-5 (#62) Low: the no-plugin rollback leaves new-build data in PR #14 collections that the backup didn't contain
`docs/DEPLOY_RUNBOOK.md:115-137`.

`mongorestore --drop` drops only namespaces present in the archive, and step 2 drops only the 11 V3-only collections. The 11-name list is correct: current models minus `30c7e11` models gives `appstore_notifications, audit_log, content_reports, device_blocks, device_challenges, device_secrets, idempotency_records, join_declines, join_requests, team_lineups, team_next`. Index-only changes on shared collections (`teams`, `matches`, `device_teams` indexes; `entitlements` with its old unique `device_id_1_product_id_1` dropped by step 1 and the new `original_transaction_id` index) are reset by `--drop`, because those collections are in the dump and their index metadata comes back with them.

The gap: if any PR #14 collection didn't exist at backup time (mongoengine creates a collection only on first access; `entitlements`, `seed_requests` and `sport_profiles` are candidates), the new build's rows and indexes there survive the rollback. For `entitlements` that means `kind`/`status`/… rows that PR #14's strict model rejects. Rollback step 4's COUNTS diff would catch it, but the runbook gives no remedy, with web already at 0.

Fix: use the plugin route's "drop every non-system collection" before restoring on both routes. That also removes the need to keep the 11-name list in sync.

## Checked, no finding
- **#60 `claim_team`** (`team_admin.py:193-213`): a departed or soft-removed owner reads as unowned; the captain and legacy-original-member gates still apply. This matches `device_owns_team`. The #60-only `hand_departed_owners_teams_to_captains` runs after the election.
- **Plan/apply consistency**: one process, web at 0, nothing in between. Apply re-scopes each write (`join_policy=None`, `owner_device_id=departed`, `removed_at=None`).
- **Re-run is idempotent**: rows exist, the captain is set, the owner is a member and `join_policy` is set, so the plan comes back empty.
- **Partial failure then re-run**: per-team steps are each safe to repeat. A team moved to approval before its stale defaults were cleared gets them cleared on the re-run, because `join_policy` is set and there is no first match.
- **Dry-run totals equal real-run totals**: `member_ids_to_stamp` is counted before the new rows, which carry a `member_id`.
- **Election vs `ensure_team_roles`**: both order by `joined_at` with nulls first. The owner-first rule applies only to the migration's election, and later lazy elections run only after a captain leaves. Ties on identical timestamps are broken by match uuid in the migration and by natural order in Mongo; negligible.
- **V1 embedded `Device.sessions`**: not a gap. Embedded `Session` has no `team_code`, and `Player.team_code` never came from V1 data (see S31-1).
- **Codes in output**: none printed. `memberships_created_per_team` is popped; `legacy_teams_without_members` uses labels; the two other scripts print counts only.
- **Runbook commands**:
  - Database Tools 100.x `--config` accepts `uri`.
  - mongosh `db = connect(...)` with `--nodb --shell --eval` and `require("fs")` works.
  - `config:set --encoded` takes base64 values.
  - zsh/bash `read -rs` works, and so does `curl -H @file`.
  - Window order: config with `--no-restart`, then scale to 0, backup, proof, push, data steps, scale up. Rollback: scale to 0, drop, restore, counts, force-push to the dokku remote only.
  - PR #14 reads neither `API_TOKENS` nor any other section 1 key; it reads only `MONGO_URL`, `ENV` and `DEV_ACCEPT_ANY_API_KEY`.
