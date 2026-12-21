# S31-2x review: migrate_v3 redesign + runbook step 5 / rollback

- Branches: `origin/fix/claude_cli_s31b-narrow-migrate-v3-backfill` @ f694d33aad9b57bbf516aa89bdb3a608e3e9f861 (diffed against f694d33~1 = 4395b49);
  `origin/docs/claude_cli_s31c-runbook-rollback-and-secrets` @ 9797a8a3b8b3b8d0caa86e8eb8c21d9fad0e58e1 (contains f694d33)
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent; did not write the change
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` on 9797a8a: 1189 passed, 28 deselected.

## Findings

### S31-2x-1 — HIGH — plan hash is not reproducible when a backfilled device has no tagged match
`match_tracks/migrate_v3.py:220` (`joined_at = ... or now`, with `now = datetime.utcnow()` at :164), hashed at :293 (`member.joined_at.isoformat()`).

Scenario: a default-team player whose `Player.team_code` points at a team but who has no match tagged to it (e.g. joined under PR #14 and left before uploading, or a shared-key client that set team_code and whose match was later re-tagged/deleted), or whose first tagged match has neither `recorded_at` nor `created_at`. Its planned row gets `joined_at = now` (microsecond precision), so every run computes a different `plan_hash`. The real run (`--confirm-plan <hash>`) always exits 2 "data or flags changed", whatever the operator does, unless they `--exclude-device` that device, which drops a legitimate member and clears its default team. Reproduced with a temporary test: one `Team('LONE')` + `Player(team_code='LONE')` with no matches → two consecutive `--dry-run`s print different hashes (f05d9e7a… vs 44b339b9…). The dry-run line even says `(no tagged match: now)`. No existing test covers a candidate without a tagged match.

Fix: make the planned value deterministic. Either use a stored timestamp (e.g. `Player.updated_at`, or a fixed sentinel such as the team's earliest row/match, falling back to a constant) for `joined_at`, or hash the *source* (`'now'`) instead of the value and resolve `now` only in `apply_v3_migration`. Add a regression test: dry-run twice with a match-less candidate → equal hashes, and `migrate_with_cli` applies.

### S31-2x-2 — LOW — owner hand-over target depends on Mongo's natural order when a team has several active captains
`match_tracks/migrate_v3.py:234,244` (`captains[0]`).

`captains` is built in `device_teams` iteration order, which is not guaranteed stable across queries (no sort). With two or more active captains and a departed owner, the planned new owner (hashed) could differ between dry run and real run (spurious refusal) and the choice is arbitrary. Fix: pick deterministically, e.g. `min` of active captains by `(joined_at, device_id)`.

### S31-2x-3 — LOW — member_id stamping is covered by a count, not by the rows, and apply re-queries
`match_tracks/migrate_v3.py:276` (`member_ids_to_stamp` = count) and :304-311/:326 (`_stamp_member_ids` re-queries `member_id=None` at apply time).

The hash proves only how many rows lack a `member_id`, not which; and apply stamps whatever lacks one at apply time rather than the planned set. With web at 0 the difference is benign (stamping is a random uuid per row), but it is the one write that does not "exactly implement the plan". Fix (optional): plan the list of `_id`s (sorted, as strings) into the hash and stamp exactly those.

### S31-2x-4 — NIT — module docstring says (b) stamps `role`; nothing stamps it
`match_tracks/migrate_v3.py:5-6`. Rows without `role` read as the field default `'player'`, and the only role query in the app filters `role='captain'` (entitlements.py:643), so there is no behavioural gap; fix the wording ("stamps member_id/current_code").

## Checked, no finding
- Hash coverage: every write in `apply_v3_migration` (current_code backfill, new rows, member_id stamping [count only, see -3], captain, owner handover, legacy approval + legacy_member_device_ids, stale default clears) and the flags/exclusions are serialized; `json.dumps(sort_keys=True)`; lists sorted; datetimes isoformat (deterministic except -1); no ObjectIds serialized.
- Refused run writes nothing: plan built under `_no_index_builds()`, mismatch exits before `apply_v3_migration`; no earlier write step (current_code backfill is inside apply). Unknown label → `parser.error` (exit 2) before any write. Tests cover both.
- Apply uses the in-process plan (no re-plan); updates are guarded by filters (`current_code=None`, `owner_device_id=departed`, `join_policy=None`).
- Output: team code never printed (labels are HMAC hashes, names via repr); `memberships_created_per_team` (code-keyed) is popped before printing; `--find-team` is the only code printer.
- Label collisions: device and team exclusions are checked in separate namespaces; a 32-bit collision within one namespace would show as two lines with the same decision in the dry run (acceptable).
- Argument parsing: `--find-team` short-circuits; real run without `--confirm-plan` errors; `--dry-run` + `--confirm-plan` is a dry run.
- Runbook step 5 sequence (dry run → review/exclude → re-dry-run → `--confirm-plan` with same flags) matches the CLI; `--find-team` command correct.
- `mongodump --config=… --db=<DB>`: mongo-tools copies the URI database into `--db` and errors only if they differ; `<DB>` is the name the prod shell prints, so consistent. `mongorestore --config=… --nsInclude="<DB>.*" --gzip --archive=FILE`: valid; a URI database becomes an implicit `--db` which mongorestore merges into the include list (deprecation warning only, no error).
