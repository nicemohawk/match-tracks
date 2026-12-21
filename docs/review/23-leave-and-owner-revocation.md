# S23 review: leave clears legacy team, owner powers need membership, consent only tightens

- Branch: `origin/fix/claude_cli_s23-leave-and-owner-revocation`
- Base: `origin/master` (e5a0b35fccf614913daca0e826e2f8efebe073eb)
- Head SHA: 4aa55a642246e5c43d3135ea0c63453fcaf2dc66
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent of the author
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` on head: **768 passed, 26 deselected**. Two throwaway probe tests (not committed) confirmed S23-1 and S23-2; worktree removed afterwards.

## Verdict

The diff is correct for what it claims. For a device that leaves after this deploys, the leave path and `device_owns_team` close every route I traced. I found two Low residual issues. Neither blocks merge.

## Findings

### S23-1 (Low): devices that left before this deploy keep access and owner powers, and re-running `migrate_v3` re-admits them
- `match_tracks/memberships.py:446` clears `Player.team_code` only on future leaves. `is_member` (`memberships.py:188-194`) still admits any device with no membership row and a matching `Player.team_code`. Before this branch, leaving deleted the row and kept `Player.team_code`, so every earlier leaver is still in exactly that state.
- Scenario (probe-verified): device D left team T before the deploy. It still passes `require_member` on every team route, keeps its upload tags (`routes.py:435`), and, if it created T, still passes `device_owns_team` (`memberships.py:314`). That covers PATCH/DELETE `/teams/<code>` and subscription attach. Separately, `migrate_v3.backfill_memberships_from_players` (`migrate_v3.py:31-48`, documented as safe to re-run) creates a fresh active membership row for D. Probe: backfill returned 1.
- Fix: ship a one-off data fix with this PR. For each `Player` with a `team_code` that has no `DeviceTeamMembership` row (any state) for that `(device_id, team_code)`, set `team_code=None`. Once the V3 backfill has run, a fallback-only member can only come from a leave, because uploads keep a tag only for current members. Better still, retire the legacy fallback in `is_member` after that cleanup, and make `backfill_memberships_from_players` refuse to run, or skip rows, once V3 is live.

### S23-2 (Low): a creator who left an open team can rejoin, regain owner powers and archive it, and the sitting captain cannot undo the archive
- `memberships.py:306-314` (owner = `owner_device_id` + membership), `team_admin.py:159-172` (DELETE archives), `team_admin.py:72-89` (unarchive needs owner).
- Scenario (probe-verified): the creator hands captaincy to M and leaves. Because the creator no longer has a row, M cannot remove them pre-emptively. The creator rejoins through the unrotated code on an `open` team (201) and calls `DELETE /teams/<code>` (200, archived). M's `PATCH {"archived": false}` returns 403 `not_team_owner`, so only an operator can restore the team. This is the author's second open item. It does not newly worsen anything, since before this branch the creator could do it without rejoining. But it means owner powers still outlive a voluntary hand-off.
- Fix (also settles the author's first open item, an ownerless team answering `already_owned` forever): when the owner leaves or is removed, move `owner_device_id` to the team's captain after `reassign_captain`, or clear it. Do **not** simply clear it without also tightening `claim_team`. Claim needs only `require_member` (`team_admin.py:183`), so clearing would let any member claim and archive. If you clear it, make claim `require_captain`.

## Questions checked, no defect

- **Other access paths for a departed device.** Every team route gates through `require_member` → `is_member`: GET/PUT `/teams/<code>`, join-policy, lineup, next, matches, stats, live (POST with team and GET), events, annotation, comments, formation. Role gates (captain, coach, lineup/next PUT, member removal, requests) use `active_membership`. `blocks.py:38` and the export at `privacy.py:353` use `active_membership`. `principal_may_read_team` (`auth.py:265`) uses `is_member`. Device principals always carry a device id (`auth.py:172-215`), and admin principals never reach these routes, so the "device-less caller is allowed" branch in `require_member` (`memberships.py:272`) cannot be reached by a device. Only S23-1 remains.
- **Re-acquiring `Player.team_code` by upload.** No. `_drop_unauthorized_team_tags` (`routes.py:413-441`) keeps a tag only if `is_member` holds, which is false once the row and the legacy code are gone. `_upsert_player` (`routes.py:58`) only writes the tag that survived. `PUT /devices/<id>/player` writes the name only. Nothing else writes `Player.team_code`. The upload answers `untagged_sessions`, as documented.
- **Effect of clearing `Player.team_code` on others.** No effect. The update is filtered by the leaver's own `device_id` and the left team's code (`memberships.py:446`). Teammates' rows and the leaver's default team for a *different* team are untouched. A device that is a member of T through a row has that row deleted by the same leave, so clearing the matching legacy code is intended. The captain removal path (`teams.py:243`) already did the same.
- **Cost of `device_owns_team`.** Negligible. It checks `owner_device_id == device_id` first, so `is_member` (at most 3 indexed lookups) runs only for the owner. It runs on PATCH/DELETE `/teams`, on attach, and once per team the device owns inside `_manageable_teams` (receipt and auto-attach). No read hot path calls it.
- **Consent bypass.** Nothing else writes `requires_consent`. It is set only at team creation (`privacy.py:113`, where the creator is captain and owner by construction) and in owner PATCH. `PUT /teams/<code>` sets the name only. Join-policy and operator PATCH do not touch it. `effective_join_policy` still forces approval whenever consent is on. The lowering refusal returns before any field is applied, so the rest of the request is not half-applied.
- **Open item 1 (departed owner keeps `owner_device_id`).** On its own this is not a security defect: owner powers already lapse, and claim refusing is fail-closed. The cost is governance. Nobody can archive or unarchive the team, or raise its consent gate, unless an operator steps in. The S23-2 fix covers it.

## Notes (outside this diff, not findings)
- A departed (not removed) member's last `LiveStatus` stays in `GET /teams/<code>/live` (`live.py:169-172` skips only removed devices). This is the leaver's own data still shown to the team, not access by the leaver. Consider deleting or untagging the leaver's `LiveStatus` for that team on leave.
- `bool(json_data.get('requires_consent'))` treats the string `"false"` as true. An owner who is not captain and sends `"false"` gets `not_captain`, which fails closed.
