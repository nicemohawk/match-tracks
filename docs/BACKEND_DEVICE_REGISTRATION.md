# Client contract: device auth, subscriptions, team joins

Status: built on `feature/claude_cli_ugc-export-observability` (not deployed).
Only the iOS app registers and calls the server; the watch app and widgets
never do.

## Credentials
| Caller | Sends | Notes |
|---|---|---|
| iOS app (normal) | `X-Device-ID: <UUID>` + `X-Device-Secret: <secret>` | **No `Authorization` header.** |
| iOS app, legacy build (dev/staging only) | `X-Device-ID: <UUID>` + `Authorization: APIKey <legacy shared key>` | Accepted only while `DEVICE_SECRET_DUAL_ACCEPT=1`, which production refuses to boot with; scoped to that device id, never admin. |
| Operator | `Authorization: APIKey <API_TOKENS key>` | Only `GET /reports`, `POST /reports/<id>/review`, `DELETE /devices/<id>/secret`, `PATCH /operator/teams/<code>`, `POST /operator/teams/<code>/captain`, `POST /operator/entitlements/<original_transaction_id>/payer`. Ignored on app routes. |

`X-Device-ID` must be a hyphenated UUID (any case; iOS `uuidString` is fine),
else `400 invalid_device_id`.

## Registration (fresh install, no credentials needed)
1. Generate an App Attest key: `DCAppAttestService.generateKey()` → `keyId`.
2. `GET /devices/challenge` with `X-Device-ID` → `{challenge, expires_at}` (5 min, single use, bound to that device id).
   At most 5 unexpired challenges per device id from one client IP: the 6th gets
   `429 {"message": "rate limit exceeded", "reason": "too_many_outstanding_challenges"}`
   with `Retry-After` (an existing challenge is never evicted).
3. `clientDataHash = SHA256(challenge string as UTF-8 bytes)`; `attestKey(keyId, clientDataHash)` → attestation.
4. `POST /devices/<device_id>/secret` with `X-Device-ID` and body
   `{key_id: base64(keyId), attestation: base64(attestation), challenge}` →
   `201 {secret}`. Store the secret in the Keychain; it is returned once.
5. Send `X-Device-ID` + `X-Device-Secret` on every later request.

**Updating from a build that had no secret.** Register once, the same way, with
the device id the install already uses. The answer is `201 {secret}`, and the
device keeps the memberships the deploy migration confirmed, any captaincy, and
its matches. The app must not mint a new id for such an install. An id registers
once: a second phone that has the same id (restored from the same backup) gets
`409 secret_already_issued`, and the app must start over with a new id. To the server it is a
new device with no teams. Matches the first phone already uploaded are listed in
its `rejected_sessions` as `uuid_taken`; matches only it has are stored under its
new id.

Errors: `400 attestation_required`, `403 attestation_invalid` (body is just
`{"reason": "attestation_invalid"}`; the verifier's reason is logged server-side
only, so there is no `detail` key any more),
`409 challenge_invalid_or_used` (expired/replayed/other device),
`409 secret_already_issued`, `503 attestation_unconfigured` (server missing
`ATTEST_APP_ID`). Development-signed (Xcode) builds attest in Apple's sandbox
and are rejected unless the server sets `ATTEST_ALLOW_DEVELOPMENT=1`;
TestFlight/App Store builds always work. Both bootstrap routes are rate-limited
per IP and per device id.

## Errors on app routes
| Status | `reason` | Meaning |
|---|---|---|
| 401 | `device_auth_required` | No secret (and no accepted legacy key) |
| 403 | `device_secret_invalid` | Wrong secret |
| 403 | `device_secret_revoked` | Operator revoked it; the device is locked out (no self-recovery) |
| 403 | `not_your_device` | Path device id ≠ authenticated device |

A list, object or number where a route expects a string is refused with 400:
`invalid_team_code` (`POST /devices/<id>/live` `team_code`; a live POST with no
`team_code` at all is `403 not_a_member`, as it always was), `invalid_id`
(`POST /matches/<uuid>/comments` `id`), `invalid_member_id`
(`POST /teams/<code>/captain`), `invalid_name` (`PATCH /teams/<code>`).

A JSON body that is not an object (a list, string, number or boolean) sent to a
route that reads named fields from its body is refused with
`400 {"reason": "invalid_json_body"}` (it used to be a 500 on most of them). A
missing or `null` body is still answered as an empty object, with the route's
own missing-field 400. In `new_events` on `POST /devices/<id>/live`, an item that
is not an event object is skipped (the rest are stored), and a `new_events` that
is not a list is ignored.

`POST /fields/seed-request` `radius_m` must be a positive number (a numeric
string is still accepted) no larger than the server cap (5000 m by default):
otherwise `400 {"reason": "invalid_radius"}`, or
`400 {"reason": "radius_too_large", "max_radius_m": 5000}`. Omitted or `0` still
means the 1500 m default.

## Rotation and revocation
- `POST /devices/<id>/secret/rotate` with the current, valid secret →
  `200 {secret}`; the old one stops working immediately. An attestation is not
  accepted in place of the secret (App Attest proves a genuine app instance, not
  ownership of this device id).
- Operators revoke with `DELETE /devices/<id>/secret` (admin key) → the device
  gets `403 device_secret_revoked` on every route and on rotate; re-issue
  returns `409 secret_already_issued`. Revocation is meant for abuse, so there is no self-recovery and no
  un-revoke route yet; a reinstall with a new device id registers fresh.
- A lost secret cannot be recovered by the device: rotate needs the current
  secret, and re-issue returns `409 secret_already_issued`. The app starts over
  with a new device id (see "New device id" below for moving a subscription).

## Not built yet (post-launch)
- Per-request App Attest assertions and `sign_count` tracking (field exists).
- Apple receipt (`attStmt.receipt`) validation / fraud metric.

## Migration from the shared key
Hard cut for 1.0 (only Ben's installs exist): deploy with
`DEVICE_SECRET_DUAL_ACCEPT=0` and `LEGACY_SHARED_API_KEYS` unset, and ship the
registering iOS build. Production refuses to boot with dual-accept on, so there
is no rollout window; old builds stop authenticating at the deploy. The old key
must not be in `API_TOKENS`, where it would be an operator (admin) key.

## Subscriptions (Plus and Team)
| Product | Kind | Owner |
|---|---|---|
| `com.nicemohawk.MatchTracker.plus.yearly` (7-day intro trial), `.plus.monthly` | plus | the device; recorded only, nothing server-side is gated |
| `com.nicemohawk.MatchTracker.team.yearly` | team | one team, chosen by the payer |
| `com.nicemohawk.MatchTracker.team.monthly` | team | legacy: still verified, no longer offered |

- After purchase or restore, `POST /devices/<id>/receipt` with the signed
  transaction (must carry `originalTransactionId`). The response and
  `GET /devices/<id>/entitlements` return:
  `{plus: {product_id, status, expires_at}|null, team_subscriptions: [{original_transaction_id, product_id, status, expires_at, team_code|null}], team: {active, expires_at}}`
  (`team` is the old shape, kept for older builds). `status` ∈
  active|grace|billing_retry|expired|refunded|revoked.
  Sandbox purchases (TestFlight, App Review) are accepted, but their
  `expires_at` is at most `ENTITLEMENT_SANDBOX_MAX_DAYS` (default 7) days after
  the server applied them, whatever Apple's `expiresDate`; a Production
  subscription takes precedence. With the cap set to 0 they get
  `400 environment_not_allowed`.
- **Purchase binding.** Pass `Product.PurchaseOption.appAccountToken(UUID(uuidString: deviceID))`
  on every purchase, so Apple's signed transaction carries `appAccountToken` =
  the purchasing device id. The device id and secret MUST live in the Keychain
  so a normal reinstall keeps them. A receipt only links when the token equals
  the submitting device (compared case-insensitively). Errors on
  `POST /devices/<id>/receipt`:
  `403 account_token_mismatch` (token is another device's, nothing is linked, any
  team attachment is untouched), `403 subscription_claimed` (legacy token-less
  purchase already claimed by another device; first submitter wins),
  `409 account_token_conflict` (token differs from the one first recorded for
  that `originalTransactionId`), `403 family_shared_not_supported` (the
  transaction's `inAppOwnershipType` is `FAMILY_SHARED`; Family Sharing is off
  for 1.0, nothing is stored, and the app should keep showing the paywall).
  Notifications never change the payer, and family-shared ones are ignored.
- **New device id** (Keychain lost, new phone): the new device calls
  `POST /devices/<new>/entitlements/<original_transaction_id>/transfer`
  `{from_device_id, from_device_secret}` (the old device's secret). Errors:
  `403 transfer_proof_invalid`, `403 device_secret_revoked`, `403 not_payer`
  (also for an unknown `original_transaction_id`; the proof is checked first),
  `400 transfer_proof_required|invalid_device_id|same_device`.
  After a transfer the old device can no longer reclaim the subscription with a
  receipt (`403 account_token_mismatch`); only an operator move undoes it.
  The team is detached if the new device cannot manage it. Receipts from the new
  device then succeed (keep sending the original purchase's `appAccountToken`
  untouched; the server accepts it for the new payer).
- **No old secret, or a token-less purchase claimed by the wrong device:** operator
  only, `POST /operator/entitlements/<original_transaction_id>/payer`
  `{device_id, reason, dry_run?}` with an admin `Authorization: APIKey`. Audited as
  `subscription_payer_reassigned`; the team is detached if the new payer cannot
  manage it. Device credentials get 401. As after a transfer, the previous device can
  no longer reclaim the subscription with a receipt (`403 account_token_mismatch`);
  only another operator move undoes it. If the new payer then erases its data, no
  receipt can restore the subscription either; an operator sets the payer. Moving it
  back to the device that bought it lifts both. Returns `{dry_run,
  original_transaction_id, previous_device_id, device_id, team_code, detaches_team, refused_receipts: [{reason, refused_at}]}`;
  with `dry_run: true` nothing is written and `team_code` is what it would become.
- **Refused receipts are recorded.** When a receipt with a valid Apple signature gets
  `403 account_token_mismatch`, `403 subscription_claimed` or
  `409 account_token_conflict`, the server keeps the subscription's
  `originalTransactionId`, the device, the reason and the latest time. Support needs
  that record from the new phone before moving a payer, so on a new phone the app
  should send the receipt when the user restores purchases, even though it is refused.
  The answers are unchanged. The device's export lists them as `refused_receipts`:
  `[{original_transaction_id, reason, refused_at}]`.
- Export rows include `app_account_token`.
- A Team subscription auto-attaches when the payer captains or owns exactly one
  team. Otherwise the app attaches it with
  `PUT /devices/<id>/entitlements/<original_transaction_id>/team {team_code}`;
  the payer must captain or own that team. Errors: `403 not_payer`,
  `403 not_team_captain`, `409 entitlement_inactive`, `409 team_already_covered`.
  `DELETE` on the same path detaches it.
- Every member of a covered team gets Team features. `GET /teams/<code>` returns
  `team_features` (bool) and `team_features_until`.
  Teams that existed at launch have complimentary Team features (no
  subscription row is listed for them): `team_features` is true and
  `team_features_until` is the end of the complimentary period (default
  `2028-01-01T00:00:00Z`) unless a paid Team subscription is attached, whose
  dates then apply. The paywall should key off `team_features`, not the
  subscriptions list.
- **Team-gated routes** answer `402 {"reason":"team_subscription_required","paywall":"team"}`
  (after auth and membership checks): `GET /teams/<code>/live`,
  `POST /devices/<id>/live` with a `team_code`, `GET /teams/<code>/formation`,
  event annotation, match comments (GET/POST), and `GET /teams/<code>/matches`.
  Free: create/join/leave, `GET /teams/<code>`, `GET /teams/<code>/events`,
  `/stats` leaderboard, lineup/next, uploads, reports, blocks, export.
- **`GET /teams/<code>/events` is free for every active member, details gated.**
  Without Team features each event omits `note` and `coach_label`; with them
  both are included as before. Hidden and blocked authors are filtered either way.
  Writing an annotation stays `402`.
- Renewals, grace periods, refunds and revocations arrive server-to-server
  (App Store Server Notifications V2); the app just re-reads entitlements.
  A refund, refund reversal or revocation of an earlier period (a different
  `transactionId` that ended before the current expiry) is logged and leaves
  the current period active. A receipt the app posts for such an earlier
  transaction likewise never moves the status or expiry back.

## Joining teams (captain approval)
Full rules: `docs/CAPTAIN_APPROVED_JOINS.md`.
- New teams default to `join_policy: "approval"`. `POST /teams` accepts
  `"join_policy": "open"`, and captains switch with
  `PUT /teams/<code>/join-policy`. Legacy teams (from before server-generated
  codes) are moved to `approval` by the deploy migration.
- `POST /teams` makes the creating device the team's captain member
  immediately; its own later join is a no-op `200 {joined: false}`.
- Joining an approval team returns `202 {pending: true, team_code, join_code, member_id}`
  (`member_id` is the request's own id, kept as the membership's id if it is
  accepted; in a rare race it is `null`, and the pending row then has it). The first
  member of a memberless team still gets `201` and becomes captain, except on a
  legacy team: there only a device that was a member when it was migrated (an
  "original member") does; anyone else gets `202 pending`.
- `POST /teams/<code>/claim` on an unowned **legacy** team also needs the captain
  to be an original member, else `403 not_original_member`. Teams created by
  `POST /teams` need only the captain (see below).
  A pending device stays pending after the team switches to `open`; an active
  decline cooldown (`429`) applies on open teams too.
- `accept` in the decision body must be a JSON boolean, else `400 accept_required`. Pending devices get
  `403 not_a_member` on every team read.
- **No team-existence oracle.** A code that names no team now gets exactly what a
  non-member of an existing team gets, instead of `404 unknown_team`:
  `403 not_a_member` on member routes (`GET`/`PUT /teams/<code>`, join-policy,
  member role, `GET` lineup/next, `GET /teams/<code>/matches`, `/stats`,
  `POST /teams/<code>/claim`; events,
  live and formation already did this), `403 not_captain` on captain routes
  (remove/restore member, captain handover, new code, requests list/decision),
  `403 not_allowed` on `PUT` lineup/next, `403 not_team_owner` on
  `PATCH`/`DELETE /teams/<code>`, and `403 not_team_captain` on
  `PUT /devices/<id>/entitlements/<otid>/team`. Joining is unchanged: an unknown
  code still gets `404 team_not_found` from `POST /devices/<id>/teams`.
- **One code pair everywhere.** Every team row and join response carries
  `team_code` (canonical, immutable id; use it as the key) and `join_code` (the
  code currently advertised for sharing; omitted on `declined`/`expired` rows). `team_code` resolves for members on
  every route and in session tags however often the code is rotated; only an
  old `join_code` stops working, 30 days after rotation. This covers `GET /devices/<id>/teams`
  rows, every `POST /devices/<id>/teams` response (`201`/`200`/`202`),
  `POST /teams` (`team.code`, `team.team_code`, `team.join_code`),
  `GET /teams/<code>`, `PUT /teams/<code>`, `PUT /teams/<code>/join-policy` and
  `POST /teams/<code>/code`. `code` stays for compatibility (the advertised code).
  Join responses used to echo the presented code in `team_code`; it is now canonical.
- **Only the current `join_code` joins a team.** After a rotation, every earlier
  code, including the canonical `team_code`, gets `404 team_not_found` from
  `POST /devices/<id>/teams`, exactly like a code that never existed (it used to be
  `409 code_rotated`). Until the first rotation the two codes are the same.
  Invites must carry `join_code`.
- **Codes are case-insensitive.** Every route that takes a team or join code (path
  `<code>` or a `team_code` body/query field) trims it and, if the code as typed is
  unknown, retries it upper-cased. Server-minted codes are upper-case letters and
  digits without `0 O 1 I L`, so the app may upper-case input but need not. A
  legacy mixed-case code from before server-generated codes resolves only as
  stored (exact case).
- **A code the server issues never contains a dot.** That covers every `join_code`
  and `team_code` made by `POST /teams` and every `join_code` made by a rotation. A
  legacy team's code was chosen by a client and never checked, so its `team_code`,
  and its `join_code` until the first rotation, may contain any character, a dot
  included. Percent-encode codes in paths.
- `GET /devices/<id>/teams` row `status`: `active` (with `team_name`, `archived`,
  `joined_at`), `pending` (live request, `requested_at`, `member_id`,
  `earliest_action_at`, `objected`; see "Captain recovery"), `declined` (cooldown
  active; `retry_after` seconds, no `requested_at`) and `expired` (request older
  than 14 days, `requested_at`; kept visible until its row is swept at 30 days).
  `declined` and `expired` rows carry `team_code` but no `join_code`, so a
  refused device never learns a rotated code. A declined row disappears when the 7-day cooldown ends; joining again replaces
  an expired request with a fresh `pending` one. Removed memberships are not listed.
- Session uploads (`POST /devices/<id>/sessions/`) answer
  `{added_sessions, untagged_sessions, rejected_sessions, rejected_events}` and never create teams or
  memberships. A session's `team_code` is kept (stored as the team's canonical
  code) only when the device is an active member; otherwise the match is stored
  untagged and its uuid is listed in the response's `untagged_sessions`. A
  session whose uuid already belongs to another device is skipped and listed in
  `rejected_sessions` as `{uuid, reason: "uuid_taken"}`; the rest still get `200`.
  This also holds when another device stores the same uuid while the upload is
  in flight: the upload no longer replaces that match, and the session is listed
  as `uuid_taken` (and left out of `added_sessions`).
- **Session shapes are checked.** A session upload is refused whole, nothing
  stored, when any session's `stats` is not an object, or its `time_on_pitch_s`,
  `total_distance_m`, `sprint_count`, `mean_x` or `mean_y` is neither a number
  nor null (`400 {"reason": "invalid_stats"}`); when `events` is not a list of
  objects (`invalid_events`); or when `track` is not an object whose `coordinates`
  is a list of `[lat, lon]` number pairs (`invalid_track`). Keys starting with `$`
  or containing `.` are refused the same way. Each of the three may be omitted or
  `null`; other `stats` keys are not stored (see below). These used to be a 500 on first
  upload or, on a re-upload, stored and then broke the team's stats. Team stats,
  matches and formation skip any match already stored in such a shape.
  A session or field sent without a `uuid` (pre-V2 clients) is stored under a
  server-minted uuid, returned in `added_sessions` / `added_fields`.
- **Match uploads don't create or change fields.** A session's `track` is stored
  with the match and is never used as field evidence, so the field-sharing
  setting only has to gate `POST /devices/<id>/fields/`. `field_uuid` only links
  the match: a known uuid (or an alias of a merged field) is stored as the
  canonical field's uuid, an unknown one is stored as `null`, and a re-upload
  without a known one keeps the link the match already has. Send it whenever the
  app knows the field; without it the match is unlinked, even when it was played
  on a known field. The deploy migration removes fields that were derived only
  from matches; a match linked to one then has `field_uuid: null`, and a cached
  uuid of one is unknown. With its `--restore-walked` flag it also gives most
  fields that one device walked and others only played on back to the walker, so
  the others no longer get them from `/fields/nearby`. A clipped or empty track is
  fine (`"coordinates": []`).
- **Accepted `stats` keys.** A session's `stats` keeps exactly `total_distance_m`,
  `time_on_pitch_s`, `sprint_count`, `mean_x` and `mean_y`, the ones the team
  views read. Any other key is dropped: the match is stored without it and the
  request still succeeds. That covers `avg_hr`, `workrate_score`,
  `effort_source`, `position_role`, `position_side`, `run_count`, `speed_zones`
  and `reported_positions`. Don't send them.
- **Live updates carry no position or speed.** `POST /devices/<id>/live` keeps
  `team_code`, `match_uuid`, `sequence`, `timestamp`, `elapsed_s`, `distance_m`,
  `on_pitch`, `us_goals`, `them_goals` and, from each of `new_events`, `id`,
  `kind`, `date`, `note` and `source`. Any other key (`x`, `y`, `current_speed`,
  `heart_rate`, an event's location) is dropped. `GET /teams/<code>/live` rows no
  longer have `x`, `y` or `current_speed`.
- **Upload caps.** One `POST /devices/<id>/sessions/` carries at most 200 sessions
  and one `POST /devices/<id>/fields/` at most 200 fields; a larger request is
  refused whole with `400 {"reason": "too_many_sessions"}` / `too_many_fields`
  and nothing is stored, so the app should split its backlog into batches of 200
  or fewer. Today's app sends one match per session upload, but posts its whole
  field list (`UploadService.uploadFields`) in one request: past 200 saved fields
  it must batch. This is a 400, like the other payload caps (`too_many_events`,
  `too_many_track_points`), not a 413: 413 stays reserved for the byte-size cap
  Flask enforces before the route runs.
- **Per-device match ceiling.** A device stores at most 20,000 matches. Once it is
  full, a session that would add a new match is skipped and listed in
  `rejected_sessions` as `{uuid, reason: "device_match_limit"}`, like `uuid_taken`:
  the request still gets `200`, and re-uploads of already-stored matches still
  update. Do not retry a `device_match_limit` session; it will be refused again.
  The ceiling is soft: uploads racing at the limit may store a few more.
- **Event ids belong to the device that first sent them.** An event in a
  session's `events[]` or in `new_events` on `POST /devices/<id>/live` whose id
  another device already owns is skipped (that event is left unchanged) and
  listed as `{id, reason: "uuid_taken"}`: in the session response's
  `rejected_events` (always present, usually `[]`), and on the live POST as
  `200 {"rejected_events": [...]}` instead of `204`. The rest are stored as
  before. Annotations and operator moderation still act on any team event.
- **Only a coach or the captain may annotate.**
  `POST /matches/<uuid>/events/<id>/annotation` now answers
  `403 {"reason": "not_allowed"}` to a plain member (after the membership check,
  before the Team-subscription `402`). Previously any member could set
  `coach_label` on any team event. The route only sets `coach_label`; the
  player's own `note` still comes only from their upload or live post.
- Field uploads (`POST /devices/<id>/fields/`) answer `{added_fields, rejected_fields}`.
  An outline no rectangle can be fitted to is not stored and is listed in
  `rejected_fields` as `{uuid, reason: "outline_not_fittable"}`. A field whose `uuid`
  is not a canonical UUID (any case) is not stored either and is listed as
  `{uuid, reason: "invalid_uuid"}`; a field sent without a `uuid` still gets a
  server-minted one. Two simultaneous posts of the same new `uuid` store one
  field and both list it as added. `{uuid, reason: "uuid_taken"}` means the
  `uuid` is held by a merged field that no longer exists: use a new `uuid`.
- **Detected fields carry `"detected": true`.** Each field may say that the app
  worked its outline out rather than the player walking it. Absent, `null` or
  `false` means walked, as every older build sends. Any other value rejects that
  field alone: `{uuid, reason: "invalid_detected"}` in `rejected_fields`. Upload
  a detected field only when the user shares fields, with the fitted rectangle's
  four corners, in order around it, as `track.coordinates`:
  ```
  {"uuid": "<uuid>", "recorded_at": "2026-07-13T09:00:00Z", "detected": true,
   "track": {"coordinates": [[lat, lon], [lat, lon], [lat, lon], [lat, lon]]}}
  ```
  - The corners are stored and returned as the field's `outline`.
  - Alone, a detected field has `source: "inferred"` and confidence 0.3 (walked:
    `"trained"`, 0.7); as for walked fields, `source` becomes `"community"` once
    a second device uploads the field.
  - A detected upload that matches a walked field counts as an observation of it
    but never moves its rectangle, replaces its outline or reduces the weight of
    a later walk.
  - Walking a detected field upgrades it to a walked one and replaces its
    rectangle and outline. The app may reuse the detected field's `uuid` while
    no other device has contributed to that field; after that, use a new `uuid`
    (a known one is treated as a retry and changes nothing). The walk must be at
    the same place: with the same `uuid`, its centre must be within 40 m of the
    detected one (size and heading may differ, since correcting them is the
    point), and for a pitch found in satellite imagery its size and heading must
    match too (within 15 m and 10°). Otherwise nothing changes and the field is
    listed as `{uuid, reason: "different_field"}`: upload it with a new `uuid`.
  - Who sees it, `GET /devices/<id>/fields/` and erasure work as for walked fields.
- **`GET /fields/nearby` hides single-contributor fields from other devices.**
  A field's `outline` is the raw `[[lat, lon], ...]` perimeter one device walked
  (or traced), at GPS precision, and `rectangle`/`created_at` say where and when
  it was first trained, so a field only one device has observed could expose a
  private place (a back garden) and the person who trains there. A field is now
  listed to a device only when it came from satellite imagery (it stays public
  after a device confirms it), when at
  least two distinct devices have uploaded it as a field (a match played there
  does not count), or when the caller is one of its contributors. Previously every device saw
  every field. The response shape is unchanged; such fields are simply absent
  until a second device uploads the same field. A contributor who erases their
  data (`DELETE /devices/<id>`) stops counting, so a field can drop back out.
- `POST /devices/` and `PUT /devices/<id>/` with a `vendor_identifier` other than
  the authenticated device answer `403 not_your_device`.
- Leaving a team (`DELETE /devices/<id>/teams/<code>`) never clears a captain's
  removal: a removed device that leaves and rejoins still gets `403 removed`.
  Leaving also ends access that came from the device's legacy default team (the
  team its tagged uploads named): every team route then answers
  `403 {"reason": "not_a_member"}`, and later uploads tagged with that team are
  stored untagged and listed in `untagged_sessions`. Previously such a device
  kept reading and writing the team after leaving. To regain access it must join
  again.
- **Team views show active members only.** Once a member leaves or is removed,
  their data leaves every team view at once: `GET /teams/<code>/formation`,
  `/stats`, `/matches`, `/live` and `/events`, and their `member_id` slots in
  `GET` lineup (`slots`) and next (`in`); slots naming an off-app person stay.
  `GET`/`POST /matches/<uuid>/comments` on one of their team matches answer
  `403 {"reason": "not_a_member"}`, as for a non-member. `GET` lineup answers
  `updated_by: null` while its last writer is gone.
  Previously a leaver kept appearing everywhere with `member_id: null`, and a
  removed member stayed in the formation and events. Leaving or being removed
  also deletes the device's live snapshot for that team. Their uploads stay
  theirs and stay tagged with the team, so a restored member (or one who
  rejoins) reappears with their history; live data returns with their next
  live update. Timeline events with no author device are no longer listed.
- **Team access is the membership alone.** A legacy default team (the team a
  device's old uploads named) no longer grants access by itself. The deploy
  migration gives every current default-team member a membership and clears
  the default team of devices that had already left, which now get
  `403 not_a_member` on that team and must join again.
- **Owner powers end when the owner leaves, is removed or erases its device**
  (`DELETE /devices/<id>`; erasure hands ownership over the same way). `PATCH /teams/<code>`
  (rename, archive, consent) and `DELETE /teams/<code>` answer
  `403 {"reason": "not_team_owner"}` to a team's creator once it is no longer a
  member; attaching a Team subscription
  (`PUT /devices/<id>/entitlements/<otid>/team`) answers
  `403 {"reason": "not_team_captain"}`, and a new Team receipt is no longer
  auto-attached to that team. Ownership passes to the team's captain at once
  (after a new captain is chosen, if the owner was captain), so the captain gets
  `is_owner: true` and may rename, archive and unarchive. A creator that leaves
  and joins again does not get ownership back. A team whose last member leaves
  becomes unowned; its next member becomes captain and may claim it.
  `POST /teams/<code>/claim` on an unowned team now needs the captain; any other
  member gets `403 {"reason": "not_captain"}` (it used to be any member).
- **`requires_consent` only tightens.** In `PATCH /teams/<code>`, raising it
  (`false` → `true`) needs the owner to also be the team's captain, otherwise
  `403 {"reason": "not_captain"}`. Lowering it (`true` → `false`) is always
  refused with `403 {"reason": "consent_cannot_be_lowered"}`, and nothing else in
  that request is applied. Sending the current value is accepted as before.
  Previously the owner could turn it on or off.
- `PUT /teams/<code>/members/<member_id>/role`: only the captain grants `coach`;
  members may only step themselves down to `player`.
- Captain: `GET /teams/<code>/requests`, then
  `POST /teams/<code>/requests/<member_id> {accept}`. Captains only.
- A declined device gets `429 {reason: join_declined_recently, retry_after}` for 7 days.
- Requests expire after 14 days (shown as `expired`). Rotating the join code drops pending requests.
- Legacy `GET /devices/<id>/sessions/` and `/fields/` still work, but new uploads
  are stored only as matches/community fields (no longer in the embedded
  `Device.sessions`/`fields`, which hit Mongo's 16 MB cap); the GETs return old
  embedded entries plus the device's matches/fields in the same
  `{uuid, track, recorded_at}` shape. `recorded_at` there, in `added_sessions`
  / `added_fields`, and in the old embedded entries of the device responses and
  the export, is UTC and ends in `Z`, with fractional seconds when the
  stored time has them (`2026-07-14T12:09:58.558000Z`). It used to carry no zone.
  An uploaded time with no zone is read as UTC.
- **A trailing slash is optional on every route.** `POST /devices/<id>/sessions`
  and `/sessions/` are the same route and neither redirects. A doubled slash
  inside the path (`/devices//<id>/sessions`) does get a `308` to the clean path,
  so avoid it: some clients drop the body or headers on a redirect.
- **Blocks outlive the team.** `GET /devices/<id>/blocks` rows (and the `POST`
  response) are `{member_id, current_member_id, player_name, team_code, created_at}`.
  `member_id` is the block's stable id, one row per caller and member.
  `current_member_id` is the blocked person's id in that team now: the same id, a
  new one if they left and joined again, or `null` when they or the caller aren't
  on the team. `player_name` is the
  display name the caller saw when blocking, so it doesn't follow later renames;
  it is `null` when the player had no name, either wasn't on the team then, or the
  name was held back for consent. `team_code` is canonical, or `null` once the
  caller is no longer an active member. `DELETE /devices/<id>/blocks/<member_id>`
  works whether or not either player is still on the team, and takes either id.
- **What a block hides.** The server leaves a blocked person's comments and events
  out, by device, so also after they leave and join again. The roster, stats, team
  matches, live view, formation, lineup (`slots`) and next (`in`) still list them:
  the app hides those rows, and must match `current_member_id` as well as
  `member_id`. A lineup's `updated_by` is a name without an id. The captain also
  sees a blocked person's request to join, under that request's own id.
- **A block ends when the blocked player erases their data.** Nothing is kept to
  match them later: the row is deleted, posting their old `member_id` again gets
  `404 member_not_found` and stores nothing, and if they join again they get a new
  `member_id`. What stands against erasing to dodge a block is the captain's
  approval of joins (on teams with `join_policy: "approval"`; an open team admits
  anyone with the code) and reporting.
- Posting a block the server already holds gets `200` with the row, even after the
  blocked player has left. `404 member_not_found` means the server holds neither
  the block nor a membership with that id, and doesn't say why: the player erased
  their data, had left before this block first reached the server (sent late, or
  lost by the server), or is only asking to join.
- Every join creates a new `member_id`, also for someone who left and comes back.
  Only a captain's restore of a removed member keeps the old one.
- `team_subscriptions[].team_code` (entitlements, receipt and attach responses)
  and the `team_code`s in the data export are canonical too, whatever the current
  join code. Match them against the `team_code` that `GET /devices/<id>/teams` and
  the join response return, not against the code the player typed. In the export a
  removed membership's `team_code` is `null`, and so is a report's or a block's
  unless the caller is an active member of that team.
- `POST /devices/` (registration) no longer stores nested `sessions`/`fields`
  either: they are ignored, and the response gains an additive
  `"ignored_keys": ["sessions", "fields"]` naming the non-empty lists it dropped
  (absent when nothing was dropped). Upload them to
  `POST /devices/<id>/sessions/` and `/fields/` instead.
- **The legacy GETs are paginated.** `GET /devices/<id>/sessions/` and `/fields/`
  return at most 200 matches/fields per call, plus an additive `next_cursor` key:
  `{"sessions": [...], "next_cursor": "<opaque>" | null}` (`"fields"` for fields).
  The body was already an object, so the key is additive and a client that ignores
  it keeps working, but sees only the first 200. To read everything, repeat the
  GET with `?cursor=<next_cursor>` until `next_cursor` is `null`. `?limit=N`
  asks for smaller pages (1 to 200; larger values are clamped). A cursor the
  server did not issue gets `400 {"reason": "invalid_cursor"}`. Order is
  deterministic: matches by `recorded_at` (matches without one first), fields by
  upload time, ties broken by uuid; legacy embedded entries lead the first page
  only. Matches without a `recorded_at` used to be placed by upload time; they
  now come first. No app build calls either GET today (the 2019 app and
  MatchTrackerKit only POST to these routes), so no client change is needed; any
  new reader must follow `next_cursor`.
- `GET /devices/<id>/matches?limit=N` returns 1 to 100 matches: `limit=0` or a
  negative limit now means 1 (it used to return every match unpaged), larger
  values are clamped to 100, and a non-numeric limit means the default 20. The
  response's `limit` is the value applied.
- Export includes `captain_recoveries`, rows of `{team_code, member_id, confirmed_at,
  objected_at}`: the recoveries the device took part in, with only its own
  confirmation and objection times. A recovery of its own also has `requested_at`,
  `first_confirmed_at`, `closed_at` and `closed_reason`. `team_code` is `null` unless
  the device is an active member.
- Export includes `join_requests` and `join_declines`, and `last_seen`: the time of
  the device's last authenticated request (or `null`), recorded at most once an hour
  (for a captain, also the first request after a recovery of the team opens).
- **Erasure reports shared-timeline deletions.** `DELETE /devices/<id>` still answers
  `202` and still deletes every event the device authored, including those on team
  timelines. The body is now `{"deletion_id": "<uuid>", "deleted_team_events": <int>}`;
  `deleted_team_events` counts the deleted events that carried a team (shown on a
  team timeline), so the app can state it in the delete confirmation. The field is
  additive; clients that read only `deletion_id` are unaffected.
- **Erasure unlinks subscriptions instead of deleting them.** Apple keeps sending
  notifications for a subscription after the device that paid for it is erased, and
  every signed transaction still carries the device id as `appAccountToken`. Deleting
  the row let the next notification recreate it with the erased id as its token. Now
  erasure keeps the row with only Apple's state (product, status, expiry, transaction
  ids), sets its payer and team to null and marks it erased; a row whose token is the
  erased id loses the token and is marked too. An erased row never stores a token
  again, from a notification or a receipt. Notifications still update its status. A
  later receipt is judged by whether the transaction carries an `appAccountToken`:
  - **With a token** (every purchase made by the app, which sets it to the device
    id), only the erased device id (reinstalled) can restore it; any other device
    id is refused `403 account_token_mismatch`. **This re-link is intended:** a
    receipt is sent only when the app restores or buys, so the same device id
    submitting one after erasure is the user asking for the purchase back. The row
    is linked to that device again (its payer is set; it is listed again by
    `GET /devices/<id>/entitlements` and the export), but it stays marked erased,
    so the erased id is still never stored as its token; a Team subscription's
    team is then decided as for any other receipt.
  - **Without a token** (a purchase made outside the app's purchase flow), nothing
    ties the erased row to a device, so no receipt can claim it, not even one from
    the erased device id: every device gets `403 subscription_claimed`. Before
    erasure the first device to submit it claimed it, as for legacy purchases. To
    restore such a purchase, an operator sets its payer with
    `POST /operator/entitlements/<otid>/payer`; receipts from that device are then
    accepted again.

  Rows from before v4 (no `originalTransactionId`) are deleted as before. Until a
  restore, `GET /devices/<id>/entitlements` and the export no longer list the rows,
  as before.
- **Erasure deletes field outlines only the erased device observed.** A community
  field whose recorded contributors are only the erased device (or, for an old row
  with no contributors recorded, whose uploader it was) is deleted, with the alias
  stubs that point at it: an outline nobody else observed may be a private place such
  as a back garden. A field another device also observed is a shared pitch: it stays,
  with the erased device removed from its contributors, its observation count and
  confidence lowered, and its uploader set to null. Satellite-seeded fields nobody
  observed are untouched, and a seeded field only the erased device confirmed is not
  deleted: it reverts to an unconfirmed seed (no contributors, outline or trained
  flag; observation count 0, confidence 0.25) and keeps its current rectangle.
  Seeding marks its fields `seeded_origin`, which confirmation does not clear; fields
  seeded before this change carry no mark and are treated as uploads. A match of
  another device that names a deleted field keeps its `field_uuid`, which no longer
  resolves. The cached satellite image of a deleted
  field is removed, and `GET /fields/<uuid>/imagery` answers
  `404 {"reason": "unknown_field"}` for any field that no longer exists (or an alias
  whose target is gone), even if an image is still cached.
- **Content reports are capped per device.** `POST /devices/<id>/reports` accepts
  20 reports per device in any rolling 24 hours; the 21st gets
  `429 {"message": "rate limit exceeded", "reason": "report_limit_reached"}` with a
  `Retry-After` header (seconds until the oldest report in the window ages out).
  The cap holds under concurrent submissions: when racing reports cross it, only
  those ranked past the 20th (by time, then report id) are refused.

## Captain recovery (the captain has a new phone)
A new phone is a new device, so it joins like anyone else.

**The old phone still opens.** The new phone joins, the old one accepts it and hands
over (`POST /teams/<code>/captain`), then the old one leaves the team. Leaving keeps
the Team plan attached. **Don't use `DELETE /devices/<id>` (Delete My Data) on the old
phone until the subscription has moved to the new one:** erasure detaches a plan that
phone pays for.

**The old phone is gone.** Support makes the new phone captain, 72 hours or more after
a teammate has confirmed it (`SUPPORT_RECOVERY.md`). Times are UTC with a `Z`.

1. **The waiting phone** shows its own `member_id`, from the `202` or from its `pending`
   row in `GET /devices/<id>/teams`. That row's `earliest_action_at` is the first
   confirmation plus 72 hours, and `null` until someone has confirmed. Once the
   captain has objected, `objected` is `true` (otherwise `false`) and
   `earliest_action_at` is `null`. Only the requester's own rows carry these.
2. **A teammate confirms** with `POST /devices/<id>/reports`
   `{"target_type": "captain_recovery", "target_id": "<waiting member_id>", "team_code": "<code>"}`.
   `reason` is optional for this type, and neither it nor `note` is stored. It isn't a
   content report and doesn't count toward the report cap.

   | Answer | When |
   |---|---|
   | `201 {member_id, first_confirmed_at, earliest_action_at}` | Confirmed. `200` with the same body when this device already had |
   | `400 invalid_field` (`field`) | `target_id` or `team_code` missing or not a string |
   | `400 cannot_confirm_self` | `target_id` is the sender's own |
   | `403 not_a_member` | The sender isn't an active member of that team, or there is no such team |
   | `403 joined_after_request` | The sender joined after the phone asked to join. If `target_id` is already an active member: the sender has been a member for less than 72 hours |
   | `404 unknown_request` | `target_id` is neither a live pending request nor an active member of that team |
   | `409 captain_objected` | The captain has objected |
   | `409 recovery_already_open` | A recovery for another phone is open on that team |
   | `429 recovery_limit` (`retry_after` seconds, in the body) | That phone already had a recovery in the last 30 days |

3. **The captain is told.** `GET /teams/<code>` has `captain_recovery` for the captain
   only (the key is absent for others): `null`, or `{member_id, player_name,
   requested_at, first_confirmed_at, earliest_action_at, objected_at}`. `requested_at`
   is `null` when the phone was already a member. The captain objects with
   `POST /teams/<code>/captain-recovery/objection {"member_id": "<member_id>"}` → `204`,
   also when repeated. `403 not_captain`, `400 invalid_member_id`, `404 unknown_recovery`
   (none is live for that id).

A recovery ends when the captain changes to the new phone, when the request is gone
(declined, expired, join code rotated, or left), or after 14 days; `captain_recovery`
and `earliest_action_at` are then `null`. Accepting the request doesn't end it. An
objection stands until the recovery ends, and until then no other recovery can open on
that team: the captain declines the request to clear it at once.

**Operator:** `POST /operator/teams/<code>/captain {member_id, reason, dry_run?, force?}`
makes that member, or pending phone, the only captain and the owner. The old captain
stays as a player and no subscription changes. `200` returns `{dry_run, force,
team_code, team_name, new_captain: {member_id, device_id, status: active|pending},
old_captain: {member_id, last_seen, possibly_seen_since_request}|null, old_owner_member_id, team_subscriptions:
[{original_transaction_id, status, expires_at, payer_is_new_captain}], recovery:
{requested_at, first_confirmed_at, earliest_action_at, objected_at, confirmations:
[{member_id, role, joined_at, confirmed_at}]}|null, refusals: [{reason, message?}]}`, as
things were before the change. `last_seen` is a time or `"unknown"`;
`possibly_seen_since_request` is `true` when that time is in the hour before the
request, and refuses nothing. Without `force`
it answers `409 {reason, message?, refusals}` for `no_confirmation`,
`confirmation_too_recent`, `captain_objected` or `captain_seen_since_request`. Never
overridden: `404 unknown_team|unknown_member`, `409
team_archived|member_removed|request_expired`, `400
invalid_member_id|reason_required|invalid_dry_run|invalid_force`.

## How long the server keeps things
| Record | What it holds | How long | In the export | Removed by erasure |
|---|---|---|---|---|
| `last_seen` | the time of the device's last authenticated request, written at most once an hour; for a captain also from when a recovery made the server record the next one | as long as the device exists | yes, `last_seen` | yes |
| Captain recoveries | team, the waiting phone's device and `member_id`, when it asked to join, who confirmed and when, the captain's objection, when and why it closed | 90 days after the first confirmation | yes, `captain_recoveries` (the device's own part) | yes: its own recoveries, its confirmations, its objection |
| Refused receipts | the subscription's `originalTransactionId`, the device that sent the receipt, the reason and the latest time | 90 days after the latest refusal | yes, `refused_receipts` | yes |
