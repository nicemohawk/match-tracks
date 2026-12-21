# Captain-approved joins

Status: decided (product owner, 2026-12-21); built on
`feature/claude_cli_entitlements-joins`. Extends the V3 §7 `requires_consent`
request queue (`JoinRequest`) rather than adding a second one.

## Policy
- `Team.join_policy` ∈ `approval | open`.
- **New teams default to `approval`.** `POST /teams` may pass
  `"join_policy": "open"`.
- **Existing teams stay `open`** (no field / null reads as `open`; no migration
  rewrites them).
- `requires_consent = true` always behaves as `approval`, whatever `join_policy` says.
- The captain switches policy with `PUT /teams/<code>/join-policy`
  `{"join_policy": "approval" | "open"}`. Switching to `open` does **not**
  auto-admit pending requests; the captain still decides each one.

## Join flow
- The first device to join a team with no active members becomes captain
  immediately (someone must be able to approve the rest). With server-generated
  codes, the creator normally creates via `POST /teams` and joins first.
- Joining an `approval` team returns `202 {"pending": true, "team_code": …}` and
  creates or keeps one `JoinRequest`.
- **A pending device sees no team data.** It has no membership, so every team
  read returns `403 not_a_member`. It can see its own pending state through
  `GET /devices/<id>/teams`, which lists `{team_code, status: "pending", requested_at}`.
- **Pending devices are invisible to members.** They are not in the roster,
  stats, live or events. Only the captain sees them, via
  `GET /teams/<code>/requests`.

## Captain decision
- `POST /teams/<code>/requests/<member_id>` `{"accept": true|false}`, captain only.
- Accepting creates the membership as `player`. Declining deletes the request
  and records a decline: **that device can't re-request the same team for 7 days**
  (`429 {"reason": "join_declined_recently", "retry_after": …}`).
- Both write `AuditLog` (`join_request_accepted` / `join_request_declined`).

## Expiry
- Requests older than **14 days** expire: dropped by a TTL index and ignored by
  reads even before the TTL sweep. The device may simply re-request.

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
