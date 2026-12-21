# Review: s12 captain-approved joins

**Scope: line-reviewed — `git diff feature/claude_cli_s11-tiers feature/claude_cli_s12-captain-approved-joins`**

Files covered: `match_tracks/memberships.py`, `match_tracks/teams.py`,
`match_tracks/models.py`, `match_tracks/privacy.py`, `docs/CAPTAIN_APPROVED_JOINS.md`,
`docs/DEPLOY_RUNBOOK.md`, `docs/BACKEND_DEVICE_REGISTRATION.md` (skimmed),
`tests/helpers.py`, `tests/test_privacy.py`, `tests/test_captain_approved_joins.py`
(read for intent). Unchanged code that decides whether approval holds was also read:
`match_tracks/routes.py` (session ingest auto-join) and
`memberships.is_member`/`ensure_team_roles`.

All line numbers are at `feature/claude_cli_s12-captain-approved-joins`. "Confirmed"
means reproduced against an extracted copy of the branch with mongomock (scratch
test, not committed).

---

### J12-01 — Session upload auto-joins any team, bypassing approval, pending state and the decline cooldown
- **Severity:** high
- **Location:** `match_tracks/routes.py:331-367` (`_validate_session_team_memberships`), reached from `POST /devices/<id>/sessions/` (`routes.py:296`)
- **What's wrong:** A device with no `DeviceTeamMembership` rows and no
  `Player.team_code` that uploads a session tagged with a team code gets a full
  membership created directly. It never goes through `join_team`. That code is
  older than s12, but s12 makes `approval` the default and promises "a pending
  device sees no team data", and this path breaks that promise. It also skips the
  `archived` check and the 7-day decline, and it uses the raw tagged value. New
  teams have no `current_code`, so the advertised code *is* the canonical code.
- **Failure scenario (confirmed):** On an approval team, device D asks to join and
  gets 202. The captain declines; D's next join returns 429. D then POSTs one
  session with `team_code=<code>` and gets 200, with a `player` membership. After
  that `GET /teams/<code>`, `/live`, `/stats` and `/matches` all return 200. A
  pending device can do the same without waiting for a decision. A device in other
  teams can't, but a reinstall gives a fresh device id.
- **Suggested fix:** Remove the V1→V2 auto-join. Alternatively, limit it to teams
  whose `effective_join_policy` is `open`, that are not archived, that the device
  has no active decline for, and resolve the code with `resolve_join` first. For
  approval teams, create a `JoinRequest` and reject the tagged session with 400
  `not_a_member`.
- **clearly-wrong:** yes

### J12-02 — "First member becomes captain" on any empty team, including for declined devices; the owner can then be held pending
- **Severity:** medium
- **Location:** `match_tracks/memberships.py:335-356`; `match_tracks/privacy.py:108-115` (create doesn't add the creator)
- **What's wrong:** `POST /teams` does not make the creator a member. The approval
  branch only runs when `has_active_members`, so on an empty team the first device
  that presents the code becomes captain, whatever the policy, decline history or
  ownership. The team is empty right after create, before the creator's own join,
  and again after every member leaves.
- **Failure scenario (confirmed):** The owner creates an approval team and shares
  the code (for example in a group chat) before their app joins. A stranger joins
  first and becomes captain. When the owner joins they get `202 pending` and must
  be approved by the stranger (`require_captain` ignores ownership). Similarly, if
  the last member leaves, a device declined two days earlier rejoins at once as
  captain. Codes are high-entropy, so this needs someone who has the code, not a
  guesser.
- **Suggested fix:** Create the creator's `captain` membership inside `POST /teams`.
  In `join_team`, let `team.owner_device_id` join directly (as captain when there
  is none). On an empty team, only the owner should be auto-captain: anyone else
  should get a `JoinRequest`, or the decline should at least be checked before
  the empty-team shortcut.
- **clearly-wrong:** no (design rule is stated in the doc; the gaps are judgement)

### J12-03 — Switching to `open` admits pending and recently-declined devices on their next join
- **Severity:** low
- **Location:** `match_tracks/teams.py:170-191` (`put_join_policy`, comment at `:183-184`); `match_tracks/memberships.py:337-353`
- **What's wrong:** The doc and the code comment say switching to `open` "does not
  auto-admit pending requests; the captain still decides each one". But the
  pending device only has to POST join again, and it takes the open path and is
  admitted. The decline cooldown is only checked inside the approval branch, so a
  declined device is admitted too. The stale `JoinRequest` stays in the captain's
  list.
- **Failure scenario (confirmed):** Captain declines D, then sets the team to
  `open`. D's next join returns `201 joined`.
- **Suggested fix:** Decide the semantics. If declines should survive `open`, check
  `active_decline` before the branch. Either way, delete the device's
  `JoinRequest` when it joins by the open path, and fix the comment and doc.
- **clearly-wrong:** no

### J12-04 — Decision body is not validated: missing body declines, `"false"` accepts
- **Severity:** low
- **Location:** `match_tracks/teams.py:718`
- **What's wrong:** `accept = bool(body.get('accept'))`. A missing or malformed
  body is treated as a decline, which records a 7-day cooldown and deletes the
  request. Any truthy non-boolean, including the string `"false"`, is treated as
  an accept.
- **Failure scenario (confirmed for `"false"`):** A client bug or a form-encoded
  body admits a device the captain meant to decline, or declines one they meant to
  accept and locks it out for a week.
- **Suggested fix:** Require `isinstance(accept, bool)` and return
  `400 accept_required` otherwise.
- **clearly-wrong:** yes

### J12-05 — Accept can race code rotation
- **Severity:** low
- **Location:** `match_tracks/teams.py:713-735` vs `:350-354`
- **What's wrong:** `decide_join_request` loads the request, then creates the
  membership. A rotation that deletes all requests in between does not stop an
  accept that is already running. The captain is the only actor in both calls, so
  in practice this is two of the captain's own devices, or a double-tap.
- **Failure scenario:** The captain rotates because the code leaked, while a second
  captain session accepts a request made with the leaked code. The device is
  admitted after the rotation.
- **Suggested fix:** Delete the request first with a conditional delete
  (`JoinRequest.objects(member_id=..., team_code=...).delete() == 1`) and only
  create the membership if that delete removed it.
- **clearly-wrong:** no (narrow, captain-only race)

### J12-06 — Concurrent joins can create duplicate pending requests
- **Severity:** low
- **Location:** `match_tracks/memberships.py:348-353`; `match_tracks/models.py:404-415`
- **What's wrong:** "Is there a live request?" followed by `save()` is not atomic,
  and `JoinRequest` has no unique `(device_id, team_code)` index (only `member_id`
  is unique). The `NotUniqueError` handler never fires for this case.
- **Failure scenario:** A double-tapped join gives the captain two rows for the same
  player. Accepting one and declining the other admits the player *and* records a
  cooldown against them, which is inconsistent state.
- **Suggested fix:** Add a unique `(device_id, team_code)` index (expired rows are
  already deleted first at `:345-347`) or upsert keyed on `(device_id, team_code)`.
- **clearly-wrong:** yes

### J12-07 — Decline cooldown is per device id
- **Severity:** info
- **Location:** `match_tracks/memberships.py:131-137`
- **What's wrong:** Reinstalling the app, or using a second device, gets a new
  device id and a fresh request. This can't be fully closed without a user
  identity; the App Attest key also changes on reinstall. The test for "a
  different code" is fine: declines are keyed on the canonical code, and rotated
  codes can't join.
- **Suggested fix:** Accept as is, or give captains a "block" on the request (by
  `player_name` or an attest-key fingerprint) to cut repeat noise.
- **clearly-wrong:** no

### J12-08 — Runbook routes Sandbox notifications to production
- **Severity:** info (impact counted in 11-tiers T11-02)
- **Location:** `docs/DEPLOY_RUNBOOK.md:120-122`
- **What's wrong:** It tells operators to set *both* the Production and Sandbox
  notification URLs to the prod endpoint, and the s11 code applies Sandbox data to
  production rows. Also, `:131-133` says to run the entitlement migration *after*
  deploy, which leaves the s11 index window open (T11-03).
- **Suggested fix:** Use a separate Sandbox URL or drop Sandbox in prod. Run the
  migration's index drop before deploy.
- **clearly-wrong:** yes

### J12-09 — Minor notes
- **Severity:** info
- The TTL indexes (`models.py:412-415`, `:426-430`) only exist if indexes are
  ensured in prod. The lazy read filters (`live_join_requests`, `active_decline`)
  give the right behavior either way, so this only affects storage growth. When the
  TTL index is built, existing `requires_consent` requests older than 14 days
  disappear without the device being told. That matches the doc.
- `GET /devices/<id>/teams` pending entries expose only `team_code` and
  `requested_at`, as documented. Pending devices get 403 `not_a_member` on every
  team read checked (apart from J12-01). The data export adds requests and declines
  without other devices' data. The deletion cascade covers `JoinDecline`.
- `put_join_policy` requires membership then captaincy. The owner cannot change
  policy unless captain, which is consistent with "captains only".

---

**Count by severity:** critical 0 · high 1 · medium 1 · low 4 · info 3

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| J12-01 | high | fixed | 0780c5c: session upload never creates teams/memberships (routes `_validate_session_team_memberships`); `test_pending_and_declined_devices_are_not_joined_by_upload`, `test_unknown_team_code_creates_nothing` (tests/test_session_ingest_hardening.py). |
| J12-02 | medium | fixed | a9d98b2: `privacy.create_team` makes the creator captain at create; `join_team` checks `active_decline` before the empty-team shortcut; `test_creator_is_captain_member_immediately`, `test_decline_cooldown_applies_on_open_teams`. |
| J12-03 | low | fixed | a9d98b2: `join_team` checks decline for any policy and keeps an existing pending request pending after `open`; `test_decline_cooldown_applies_on_open_teams`, `test_pending_request_stays_pending_after_team_goes_open`. |
| J12-04 | low | fixed | a9d98b2: `teams.decide_join_request` requires `isinstance(accept, bool)` else 400 `accept_required`; asserted in tests/test_team_create_and_join_hardening.py:112. |
| J12-05 | low | open | No fix found: `decide_join_request` still creates the membership then `req.delete()` (no conditional delete first); no test for accept-vs-rotation race. |
| J12-06 | low | fixed | a9d98b2: unique `(device_id, team_code)` index on `JoinRequest` + `NotUniqueError` handling in `join_team`; `test_concurrent_join_does_not_duplicate_the_request`, integration `test_same_device_joining_concurrently_files_one_pending_request`. |
| J12-07 | info | deferred | Per-device decline cooldown can't be closed without a user identity; accepted as is (reviewer's own suggestion). |
| J12-08 | info | fixed in s14c-1 (pending) | Sandbox impact mitigated by be0b754 (`ENTITLEMENT_ALLOWED_ENVIRONMENTS`, never cross-applied); runbook §1d still says migration "after deploy" and sends both URLs to prod, migration-before-deploy note is in s14c-1. |
| J12-09 | info | not a bug | Notes only; TTL-index growth/`collMod` step now in runbook §3a (47b9a53), `tests/integration/test_indexes.py` checks TTL lifetimes. |
