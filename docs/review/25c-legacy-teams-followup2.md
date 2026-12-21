# Follow-up review 2: S25 legacy teams migration (PR #55)

- Branch: `origin/fix/claude_cli_s25-legacy-teams-migration`
- Range: a28e294..cdb1bc5cd0b3fcc95d0ed1f9e8a2d20b58f97f0a
- Head: cdb1bc5cd0b3fcc95d0ed1f9e8a2d20b58f97f0a
- Reviewer: Claude Sonnet 5.5 (claude-sonnet-5-5), independent
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. pytest tests/ -q` on head: 821 passed, 28 deselected.

## Findings

### S25-2x-1 (Low): `--skip-first-run-backfill` can leave a team with no captain, so nobody can ever rejoin it
`match_tracks/migrate_v3.py:~76-96 (move_legacy_teams_to_approval)`, `match_tracks/memberships.py:433`, `docs/DEPLOY_RUNBOOK.md` step 5

Scenario: a legacy team whose only members are V1 `Player.team_code` links (no `device_teams` row). With the flag, no rows are created, so `legacy_member_device_ids == []`, no captain is elected, and step (d) clears every player's default team. The runbook says those players "must join again through captain approval", but the team has no captain. `join_team` holds every non-original joiner of a legacy team (`is_legacy_team and not is_original_member`), and `legacy_member_device_ids` is empty, so every join request waits for a captain who cannot exist. The team is dead until an operator edits it. The default path doesn't do this. Opt-in only.

Fix: say in the runbook that the flag strands teams with no row-backed member (and print or list such teams, e.g. teams with zero active rows after the run), or let the first joiner of a memberless team become captain under the flag. If it stays as is, say so in the flag's help and in the runbook.

### S25-2x-2 (Info): pre-window check prints the Mongo credentials
`docs/DEPLOY_RUNBOOK.md` (new "Read-only checks" bullet 2)

`dokku config:get match-tracks MONGO_URL` prints the full connection string, password included, to the terminal and shell history/scrollback. It is read-only, but it is a secret. Suggest `dokku mongo:list` / `dokku mongo:info <service>` (also shows a DSN) or `dokku config:get ... MONGO_URL | sed 's#//[^@]*@#//***@#'`.

## Checked, no finding

- **S25-1x-1 closed** (option a). `delete_device_data` no longer unsets the owner up front. For each team it had a membership row on (the loop runs after the device's rows are deleted, so the erased device can't be elected), it calls `reassign_captain` then `hand_ownership_to_captain(team_code, device_id)`. This only replaces an owner equal to the erased device. A team left with no active member gets `owner=None`.
- **No link left to the erased device.** After the loop, `Team.objects(owner_device_id=device).update(unset...)` clears ownership on teams it owned without a membership row. The captain role goes with the deleted row and is re-elected. Soft-removed rows are covered by the `affected_teams` set, which is built before the delete, and their owner field was already handed on. `legacy_member_device_ids` is pulled as before. The new test and the changed cascade test assert owner == next captain. The memberless case is covered by `hand_ownership_to_captain` setting None.
- **S25-1x-2 closed.** The docstring now says the migration is required before serving and that step (d) is destructive and only the backup restores it. Runbook step 5 names the `403 not_a_member` lockout and the permanent untagging. The docs match the code.
- **Flag works, default unchanged.** `main(arguments=None)` parses `--skip-first-run-backfill`. Default calls `backfill_memberships_from_players()`. The flag uses `{}`. `memberships_created_from_players` stays an int (sum). The per-team dict is popped before printing so the existing `key: value` lines are unchanged, and the per-team lines follow, sorted. `if __name__ == '__main__'` still imports `match_tracks` and calls `main()`, so `python -m match_tracks.migrate_v3` works. Tests cover the default (`'WRENS': 1`) and the flag (0 created, 1 cleared, original members kept).
- **Runbook commands** are syntactically right (`dokku nginx:show-config`, `dig +short`, `dokku plugin:list | grep`, `config:get`). The `X-Forwarded-For` / `TRUSTED_PROXY_COUNT=1` reasoning is fine, apart from S25-2x-2.
