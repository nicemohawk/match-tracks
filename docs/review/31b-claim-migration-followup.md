# Review S31 follow-up: fixes for S31-1..5 (migrate_v3 per-team rule, runbook)

- Branches: `fix/claude_cli_s31b-narrow-migrate-v3-backfill` (top commit d57d634, S31-1/2/3), `docs/claude_cli_s31c-runbook-rollback-and-secrets` (top commit 6041b20, S31-4/5; stacked on d57d634)
- Head SHAs: d57d634fc7b5b30954c47bdd2ae81d0eb8ea4af4 / 6041b20d8994529ceab55056b774c62e8eac3839
- Compared against PR #14 as deployed: `30c7e11`
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent (did not write the change)
- Date: 2026-12-21
- Tests at 6041b20: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` → 1179 passed, 28 deselected.

## Findings

### S31-1x-1 Medium: rows that `scripts/migrate_v2.py` created count as "joined through the API", so every upload-only member who arrived after V2 is cleared
`match_tracks/migrate_v3.py:94-113` (`_backfill_rule`), `:136-141` (`rows_per_team` counts every row); runbook `docs/DEPLOY_RUNBOOK.md` step 5, "Default-team rule"; `docs/CAPTAIN_APPROVED_JOINS.md:14-18`.

The rule rests on the premise that a team with any `device_teams` row was joined through the API. On PR #14 a row has three sources, not one:
1. `join_team` (`30c7e11:match_tracks/memberships.py:99`).
2. The device-key auto-join (`routes.py:355`). Prod has no `DEVICE_API_KEYS`, so this one is inert there.
3. `scripts/migrate_v2.py:26-37`. Its doc says to run it before deploying V2. It gives a row to every player that had a `Player.team_code` at that moment.

If migrate_v2 ran in prod, every team that had players at V2 deploy has rows. After that, a device joining such a team with a shipped client got no row. The shared admin key bypasses `_validate_session_team_memberships` (`routes.py:332-334`), and a tagged upload sets only `Player.team_code`. Older builds never call `POST /devices/<id>/teams`: `30c7e11`'s in-repo `BackendClient` doesn't, and only MatchTracker's later `build-18-baseline` branch has `joinTeam`/`leaveTeam`.

Scenario: A is on team T at V2 deploy, so migrate_v2 gives A a row. B joins T later with a shipped build and uploads tagged T, so B has `Player.team_code=T` and no row. The migration reads "team has 1 membership row(s) … a device that left". It clears B's default team (step (d), which only the backup undoes) and leaves B out of `legacy_member_device_ids`. On these teams the cleared set is mostly real members. API leavers are rare, because the same builds never call leave.

The stated blind spot ("a member who only tagged uploads on a team someone else joined") doesn't cover this. Here nobody joined: the rows are the V2 migration's own, and the dry-run reason line asserts the opposite ("so it was joined through the API").

The commit gives no evidence on whether migrate_v2 ran. `25b-legacy-teams-followup.md:73` already showed that `sport_profiles` can't settle it.

Fix:
1. Check read-only in a prod shell before the window whether migrate_v2 ran. Its rows share `joined_at` within the seconds of one run (`db.device_teams.aggregate([{$group: {_id: {$dateTrunc: {date: "$joined_at", unit: "minute"}}, n: {$sum: 1}}}, {$sort: {n: -1}}, {$limit: 5}])`, compared against the V2 deploy date).
2. If it ran, don't count rows from that burst as join evidence: pass the burst window, or count only rows with `joined_at` after it.
3. Either way, change the reason text so it doesn't claim an API join. Add a test that seeds a migrate_v2-style row plus a later upload-only player and asserts the outcome you choose.

### S31-1x-2 Low: the runbook's hash lookup can't run as written through `ssh dokku@…`
`docs/DEPLOY_RUNBOOK.md` step 5, "To find a team from its hash":
`dokku run match-tracks python -c 'import sys, match_tracks; …; [print(t.code, repr(t.name)) for t in Team.objects if …]' <hash>`.

The runbook defines `dokku <command>` as `ssh dokku@service.nicemohawk.com <command>`.
- The local shell strips the single quotes.
- ssh joins the arguments with spaces.
- dokku's forced command re-splits `$SSH_ORIGINAL_COMMAND` on whitespace.

So `python -c` receives `import` as its program, followed by stray arguments. Any later shell evaluation also trips on `;`, `(` and `[`. The failure is loud, not silent, but the documented way to map a dry-run hash back to a team doesn't work.

Separately, run between the dry run and the real run, that lookup opens `Team`'s collection with `auto_create_index` on. It builds the new `teams` indexes, which S31-2 just kept out of the preview. The harm is small.

Fix: add a flag with no shell-sensitive characters, for example `python -m match_tracks.migrate_v3 --find-team <hash>`, run under `_no_index_builds()`. Alternatively, document running the command on the dokku host itself (`dokku run …` locally there, not over ssh).

### S31-1x-3 Low: on the no-plugin route with a path-less `MONGO_URL`, the rollback restore writes every database in the archive, not just the app's
`docs/DEPLOY_RUNBOOK.md` rollback step 3, no plugin: `mongorestore --config=… --gzip --archive=FILE` (`--drop` removed in 6041b20). Backup: `mongodump --config=…` with the same URI.

With no database in the URI, `mongodump` dumps every database on the server except `local`, `admin` included. Step 2 now empties only `db.getName()`, which is correct and leaves `admin`/`config` alone, and the restore no longer has `--drop`. So for any other database on that server, the restore re-inserts documents deleted since the backup and reports duplicate-key failures for the rest. The operator then has to judge whether "N document(s) failed to restore" is fine. Before 6041b20, `--drop` would have rolled those databases back to backup state, which was worse. The `admin.system.users` merge behaviour also differs between the two.

This only bites when the no-plugin URL has no path and the server hosts more than this app. With the plugin, the URL always names the database.

Fix: on the no-plugin route, scope both the dump and the restore to the app's database: `mongodump … --db=<DB>`, and `mongorestore … --nsInclude="<DB>.*"`. `<DB>` is the `db.getName()` the runbook already records. The restore should then report no failures.

## Checked, no finding
- **Rule vs PR #14 code.**
  - `join_team` adds a row and auto-creates the team.
  - `leave_team` hard-deletes only the row and keeps `Player.team_code`.
  - An admin-key upload skips the membership check (`routes.py:332-334`) and sets `Player.team_code` via `_upsert_player` with no row.
  - The device-key auto-join only fires for a device with no membership anywhere.
  - Erase deletes rows and the Player together (`privacy.py:158-160`), so it leaves no orphan rows to skew `rows_per_team`.
  - PR #14's `Team` has no `join_policy`, so the "already migrated" branch can't fire on PR #14 data.
  - Both stated blind spots (a row-less team whose every joiner left; an upload-only member on a team that has a joiner) are real and correctly described. The second is likely on mixed-build teams, because MatchTracker build-18 calls `joinTeam` and older builds don't.
- **Tests.** They replay PR #14 join → tagged upload → leave faithfully: a departed owner loses the team to the stayer, who is elected captain. The row-less team backfills with first-match ordering.
- **`_no_index_builds()`** (`migrate_v3.py:254-274`):
  - mongoengine 0.29.3 `_get_collection` (`document.py:219-236`) checks `cls._meta.get("auto_create_index", True)` only when it first opens the collection. Setting it to False on the four classes prevents `ensure_indexes`.
  - `finally` restores the flag and resets `_collection` to None only for classes that had none before. A collection opened during the dry run is re-opened later and builds its indexes then; one already open keeps its handle and its indexes were already ensured. The per-class cache stays consistent on exception too.
  - None of the four models has a reference field, inheritance or abstract base, so no other class's collection is opened during planning, and `_meta` is per class.
  - `import match_tracks` opens no collection (connection is lazy).
  - The test monkeypatches `ensure_indexes` and checks both "none during dry run" and "all four on a later real run".
- **HMAC key.**
  - `label_key()` reads `os.environ['MONGO_URL']`, the same variable `config.py:128` uses. `dokku run` injects the app env into every one-off container, so the key is identical for the dry run and the real run unless `MONGO_URL` changes in between, and the runbook doesn't change it.
  - The key is never printed or logged. The only output is the stderr warning when the URL has no password.
  - The password detection (userinfo containing `:`) handles `mongodb://` and `mongodb+srv://`.
  - `!r` on names stops newline and ANSI forging; the test covers it.
- **S31-4.**
  - The mongosh regex `^mongodb(\+srv)?:\/\/[^\/?]+\/[^\/?]+` matches exactly the URLs where mongoengine takes the database from the URI (`connection.py:131-133`: `uri_dict["database"]` if non-empty, else `MONGODB_DB='matchdb'`).
  - `db = connect(url)` then `db.getSiblingDB("matchdb")` is valid mongosh, and `print("database: " + db.getName())` confirms the database.
  - `grep -cE '^(teams|players|matches) [1-9]'` prints 3 exactly when all three COUNTS lines are non-zero, because COUNTS prints `name count` with no leading text.
- **S31-5.** `db.getCollectionNames().filter(c => !c.startsWith("system.")).forEach(c => db[c].drop())` acts on the app database only, never `admin`/`config`, and skips `system.*` (`system.views`, `system.profile`). Restoring into an emptied database removes the old 11-name list and the "PR #14 collection absent at backup time" gap. For the cross-database side effect on the no-plugin path-less route, see S31-1x-3.
