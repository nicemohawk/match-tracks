# Captain-approved joins

Status: decided (product owner, 2026-12-21); built on
`feature/claude_cli_entitlements-joins`. Extends the V3 §7 `requires_consent`
request queue (`JoinRequest`) rather than adding a second one.

## Policy
- `Team.join_policy` ∈ `approval | open`.
- **New teams default to `approval`.** `POST /teams` may pass
  `"join_policy": "open"`.
- **Legacy teams move to `approval`.** A team with no `join_policy` predates
  server-minted codes, so its code may be guessable. `match_tracks/migrate_v3.py`
  sets it to `approval` and records its active members then in
  `Team.legacy_member_device_ids` (the "original members"): its
  `device_teams` rows plus, by default, every default-team player
  (`Player.team_code`) without a row, which is exactly who PR #14's fallback
  admits. PR #14 data can't tell a device that left from one that only
  uploaded, so the operator excludes leavers by the hashes the dry run prints
  (`--exclude-device`, `--exclude-team-backfill`); their default team is
  cleared. Until it runs, no
  field / null reads as `open`. (Product owner, 2026-12-21, audit finding D.)
- `requires_consent = true` always behaves as `approval`, whatever `join_policy` says.
- The captain switches policy with `PUT /teams/<code>/join-policy`
  `{"join_policy": "approval" | "open"}`. Switching to `open` does **not**
  auto-admit pending requests: a device with a pending request keeps getting
  `202 pending` when it joins again until the captain decides. Devices with no
  request join an `open` team at once.

## Join flow
- **`POST /teams` makes the creating device the team's captain member at
  once** (membership row, role `captain`; replays of the same `Idempotency-Key`
  don't add a second row). A stranger who gets the code can't join first and
  take captaincy. The creator's later `POST /devices/<id>/teams` for its own
  team is a no-op `200 {"joined": false}`.
- The first device to join a team with no active members (an abandoned team)
  still becomes captain immediately, since someone must be able to approve the
  rest. On a legacy team only an original member does; anyone else gets
  `202 pending` and waits for a captain.
- **A decline cooldown applies whatever the policy**: a declined device gets
  `429 join_declined_recently` for 7 days even if the team is, or later
  becomes, `open`.
- Joining an `approval` team returns `202 {"pending": true, "team_code": …, "join_code": …, "member_id": …}` and
  creates or keeps one `JoinRequest`.
- **A pending device sees no team data.** It has no membership, so every team
  read returns `403 not_a_member`. It can see its own pending state through
  `GET /devices/<id>/teams`, which lists `{team_code, join_code, status: "pending", requested_at, member_id, earliest_action_at, objected}`
  (plus `status: "declined"` with `retry_after` during a decline cooldown, and
  `status: "expired"` for requests older than 14 days; these two carry
  `team_code` only, never the `join_code`, so a rotated code is not leaked).
- **Pending devices are invisible to members.** They are not in the roster,
  stats, live or events. Only the captain sees them, via
  `GET /teams/<code>/requests`.

## Captain decision
- `POST /teams/<code>/requests/<member_id>` `{"accept": true|false}`, captain only.
  `accept` must be a JSON boolean; anything else (missing, `"false"`, `1`, …) is
  `400 {"reason": "accept_required"}` and the request stays pending.
- A device has at most one request per team (unique `(device_id, team_code)`).
- Accepting creates the membership as `player`. Declining deletes the request
  and records a decline: **that device can't re-request the same team for 7 days**
  (`429 {"reason": "join_declined_recently", "retry_after": …}`).
- Both write `AuditLog` (`join_request_accepted` / `join_request_declined`).

## Expiry
- Requests older than **14 days** expire: ignored as live by every read, listed
  to the device as `status: "expired"`, and deleted by a TTL index at 30 days.
  The device may simply re-request (a new join replaces the expired row).

## Answers to the earlier open questions
1. **Default for new teams:** `approval` (decided).
2. **Can coaches approve?** Not decided by product, so the more private option
   applies: **captains only**. Coaches can't see or act on requests.
3. **Does rotating the join code clear pending requests?** Not decided, so the
   more private option applies: **yes**. A rotation usually means the old code
   leaked, so every pending request made with it is dropped (audited as
   `join_requests_cleared_on_rotation`). Requesters can re-request with the new code.

## App impact
- `202 pending` is now the normal result of joining a new team. The app needs a
  "waiting for captain approval" state, read back from `GET /devices/<id>/teams`.
- Captains need a requests list with accept and decline, and an
  open/approval toggle.
