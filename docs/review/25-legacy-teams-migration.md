# Review: S25 legacy teams migration (PR #55)

- Branch: `origin/fix/claude_cli_s25-legacy-teams-migration`
- Base: `origin/master` (d850721)
- Head: ca54e209dc1418782960da49ee9044452db3d7b5
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent (did not write the change)
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. pytest tests/ -q` on head: 766 passed, 28 deselected.

## Findings

### S25-1 (Medium): members can no longer claim a modern team that became unowned; its rename/archive is locked for good
`match_tracks/team_admin.py:191` (`if not is_original_member(actor, team)`)

The comment says "Unowned teams are legacy ones", but that's not true. `delete_device_data` (`privacy.py:209`) unsets `owner_device_id` on every team the erased device owned, including teams made by `POST /teams`. Those teams have `legacy_member_device_ids = None`, so `is_original_member` is False for every device.

Reproduced on head: the owner creates a team with `POST /teams`, a second device joins, and the owner calls `DELETE /devices/<owner>` (202). The surviving member is now captain, but `POST /teams/<code>/claim` returns `403 not_original_member`. On master any member could claim the team. Now no device can ever own it, so `PATCH`/`DELETE /teams/<code>` (rename, archive, `owner_denial`) are operator-only forever. The `privacy.py:207` comment ("admin/operator-only until re-claimed") and the contract no longer hold for these teams.

Fix: apply the restriction only to legacy teams: `if is_legacy_team(team) and not is_original_member(actor, team)`. Add a regression test: a modern team whose owner erases can be claimed by its remaining member, and a legacy team still returns `not_original_member`. Reword the comment and the contract line ("owner None on a legacy team and the caller is not in `legacy_member_device_ids`").

### S25-2 (Medium): the runbook doesn't say where or how to run steps 1, 2 and 5 while the app is stopped, and there is no obvious place they can run
`docs/DEPLOY_RUNBOOK.md:27-33, 44-48, 75`

The window stops the PR #14 app, then runs `ENV=prod PYTHONPATH=. python scripts/migrate_entitlements_v4.py`, `scripts/grant_legacy_team_complimentary.py` and `python -m match_tracks.migrate_v3` before `git push`.

- `dokku run match-tracks ...` uses the deployed PR #14 image, which doesn't contain these scripts or the new `migrate_v3` step.
- Running from a local checkout of the new code means importing `match_tracks` under `ENV=prod`. `match_tracks/__init__.py` then refuses to start unless `MONGO_URL`, `API_TOKENS` (keys of 32+ characters), the Apple settings, both cert paths (loading locally), `TRUSTED_PROXY_COUNT>=1` and dual-accept off are all set in the local shell. It also needs network access to prod Mongo, which is not normally exposed outside the dokku host.

The runbook states none of this, so the window can stall with the app down.

Fix: name one way and give the commands. For example:

1. Set the section 1 config with `--no-restart`.
2. Run `dokku ps:scale match-tracks web=0`.
3. `git push dokku ...` to build the new image without serving.
4. Run `dokku run match-tracks python scripts/...` and `dokku run match-tracks python -m match_tracks.migrate_v3`. The new image has dokku's env, and its config satisfies the boot checks.
5. Run `ps:scale web=1`.

Alternatively, document running from a checkout with `dokku config:export` values and a reachable Mongo URL. Either way, say where `mongodump` runs and that it needs to reach `MONGO_URL`.

### S25-3 (Low): section 1 `config:set` restarts the app by default, and its order relative to the window is unstated
`docs/DEPLOY_RUNBOOK.md:118-133, 213-226` versus `:16-33`

`dokku config:set` and `config:unset` restart the app unless `--no-restart` is passed. If Ben applies the section 1 config after `ps:stop` and the data steps, the restart can bring the PR #14 build back against migrated rows. That is the exact failure the window exists to prevent.

Fix: in the window's bullet list, say to apply the section 1 config before stopping the app, or with `--no-restart`.

### S25-4 (Low): the rollback "deploy `30c7e11`" is a non-fast-forward push
`docs/DEPLOY_RUNBOOK.md:35-40`

After the new build is pushed, dokku's `main` is ahead of `30c7e11`. `git push dokku 30c7e11:refs/heads/main` is rejected unless forced, and the runbook gives no command.

Fix: give `git push -f dokku 30c7e11:refs/heads/main`, after `ps:stop` and `mongorestore`.

### S25-5 (Low): "re-run it ... or right after the push" lets strangers become original members
`docs/DEPLOY_RUNBOOK.md:84-88`

Between the push and the re-run, a legacy team with members has `join_policy None`, which `effective_join_policy` reads as `open`. `join_team` admits anyone with the code with `201` (`memberships.py:418-420`), and the later `migrate_v3` run records them in `legacy_member_device_ids`.

A captain who does `PUT /join-policy` in that gap also sets `join_policy`. `move_legacy_teams_to_approval` then skips that team (it filters on `join_policy=None`), so the team never gets a legacy list.

Fix: require the re-run before the push only. Drop "or right after".

## Checked, no finding
- **"Legacy" rule.** `join_policy is None or legacy_member_device_ids is not None` is correct before and after the migration. It survives a later `PUT join-policy` (the list stays set), and it survives erasure: a `$pull` leaves `[]`, not None.
- **Idempotency and race safety.** `Team.objects(join_policy=None)` matches missing and null fields. `update_one` is guarded by `join_policy=None`, so it is idempotent and won't overwrite a concurrent policy change. The member snapshot is taken after the player backfill, so it includes V1 default-team players.
- **Membership creation paths.** Only `join_team` (guarded), `decide_join_request` (captain only), `POST /teams` (new team, creator) and `migrate_v3` create memberships. Operator principals get `effective_device_id() = None` and can't act as captain or claim. Joining never creates a team.
- **Session upload tagging.** Tags are limited to `is_member` teams, so `Player.team_code` can't be pointed at a guessed team.
- **Lazy captain election.** `ensure_team_roles` and `reassign_captain` only promote existing active members, who entered through approval or as original members.
- **Erasure.** `privacy.py:210` pulls the device from `legacy_member_device_ids`.
- **Export.** It doesn't list `legacy_member_device_ids`, but it already omits `owner_device_id`. Memberships are exported, so this is consistent with existing behaviour and not raised.
- **Backup and restore commands.** `mongodump`/`mongorestore` with `--uri --gzip --archive=<file>` (`--drop` on restore) are correct. Dumping after `ps:stop` is the right order.
- **Section 3a and 1d.** Both are consistent with the window (3a is step 3; 1d points at step 2 and step 5).
- **Contract docs** match the code, apart from the S25-1 wording.
