# Review 00 — master baseline (`origin/master` @ 03d2972)

**Scope: baseline read (not line-reviewed).** Line refs are `path:line` at 03d2972. Prod reportedly runs the older 30c7e11, which I did not review. Anything below may or may not apply there.

- **Read in full:** `match_tracks/__init__.py`, `match_tracks/auth.py`, `match_tracks/routes.py`, `match_tracks/memberships.py`, `match_tracks/teams.py`, `match_tracks/entitlements.py`, `match_tracks/privacy.py`, `config.py`, `match_tracks/rate_limit.py`, `match_tracks/db.py`, `Procfile`, `run.py`.
- **Skimmed:** `match_tracks/models.py` (class and field list only, plus the Device/Session schemas), `match_tracks/join_rate.py` (first 60 lines), `README.md` auth and setup sections, `MatchTracks/iOS/MatchTracksApp.swift` (how the API key is configured), `tests/conftest.py`.
- **Not read:** `live.py`, `comments.py`, `events.py`, `formation.py`, `seeding.py`, `team_admin.py`, `field_service.py`, `imagery.py`, `geometry.py`, `migrate_v3.py`, `sports_config.py`, and the rest of the Swift tree. Authorization in those modules is **not covered** here, though they use the same `actor_denial`/`require_member` gates, so findings M-1, M-2 and M-6 probably carry over.
- **Checked by running:** the findings marked *(reproduced)* were run against a `git archive` export of 03d2972 using the Flask test client with mongomock, with device keys configured and `DEV_ACCEPT_ANY_API_KEY=False`.

---

## Critical

### M-1 — Authorization is advisory: the shipped app's shared key has to be an admin key, and admin keys skip every gate
- **severity:** critical (if my reading of the deployment model is right; see "needs confirmation")
- **location:** `match_tracks/auth.py:68-74, 106-107`; every gate uses an admin bypass: `memberships.py:179,194,204,214,228`, `auth.py:131-132` (device secret), `entitlements.py:275`, `routes.py:333`
- **what's wrong:** Master has exactly two kinds of credential: admin keys (`API_TOKENS`) and device keys (`DEVICE_API_KEYS`, a static config map of key → single device uuid). Device keys have to be provisioned by an operator, one per device, so they can't work for an App Store app. `join_rate.py:5-7` says it directly: "the shipped app sends one shared API key". A shared key can't be a device key because it maps to one uuid, so it has to be an admin key. For admin principals, `effective_device_id()` returns whatever `X-Device-ID` the caller sends (`auth.py:106-107`), and every check returns None early: `actor_denial`, `require_member`, `require_captain`, `require_coach_or_captain`, `principal_owns_team`, `require_device_secret`, `require_team_entitlement`, and the session team-membership check.
- **failure scenario:** Anyone who pulls the key from the app (it's typed into Settings or shipped in config, and any proxy shows it on the wire) can read any device's matches, delete any device's data (`DELETE /devices/<id>`, `privacy.py:133`), act as captain of any team (rename, rotate code, remove members), skip the paid entitlement, and skip the V3 device-secret check entirely. The V3 "a device id alone is not a credential" design has no effect while clients authenticate as admin.
- **suggested fix:** Clients need a credential that isn't admin. Admin keys should be for operators only and should not take `X-Device-ID` impersonation from untrusted callers. The later branch commit 4b3043a ("Device auth without API key: X-Device-ID + X-Device-Secret") seems to go this way. Until it ships, rotate the shared key and treat everything gated on master as public.
- **clearly-wrong:** no (it's an architecture and deployment decision, but it needs one urgently)

### M-2 — Unauthenticated `GET /devices/` dumps every device's GPS tracks
- **severity:** critical
- **location:** `match_tracks/routes.py:162-171` (no `@auth.login_required`); also `routes.py:208-214` (`GET /devices/<uuid>/`), `routes.py:253-260` (`GET /devices/<id>/sessions/`) and `routes.py:425-432` (`GET /devices/<id>/fields/`), all unauthenticated
- **what's wrong:** `DeviceSchema` (`models.py:79-89`) nests `sessions` and `fields`, so each device comes back with every embedded session's `track.coordinates` and `uuid`. There's no paging either.
- **failure scenario:** *(reproduced)* `GET /devices/` with no `Authorization` header returns 200 with `{'devices': [{'sessions': [{'track': {'coordinates': [[51.5, -0.1], ...]}, 'uuid': ...}]}]}`. Anyone on the internet can download every user's location history, including where minors play and how often. The response also gives out the device ids and session uuids that M-4 and M-1 need. A single request that serializes the whole collection is also a DoS risk.
- **suggested fix:** Delete `GET /devices/` or put it behind an operator key. Require auth plus `actor_denial` on the per-device GET routes. Don't return embedded `sessions`/`fields` from the device schema.
- **clearly-wrong:** yes

### M-3 — Hard-coded admin key `hi-bob` is active unless `API_TOKENS` is configured, and no Config class sets it
- **severity:** critical (high if prod's instance config is confirmed to set `API_TOKENS`)
- **location:** `match_tracks/auth.py:28` (`DEFAULT_API_TOKENS = {'hi-bob': 'bob'}`), `auth.py:68` (`config.get('API_TOKENS', DEFAULT_API_TOKENS)`); `config.py:4-27` never defines `API_TOKENS`
- **what's wrong:** The fallback admin key is in source, the README ("defaults to the legacy built-in key") and the tests. `ProductionConfig` doesn't override it, so it's live unless an instance `config.py` sets `API_TOKENS`.
- **failure scenario:** *(reproduced)* with `API_TOKENS` unset, `Authorization: APIKey hi-bob` gets 200 on admin-gated reads. Anyone who has seen the repo has full admin access (see M-1 for what admin can do).
- **suggested fix:** Remove the default. If `API_TOKENS` is empty when `ENV=prod`, fail closed: refuse to start, or accept no admin keys. Rotate any deployed key that equals `hi-bob`.
- **clearly-wrong:** yes

## High

### M-4 — Any authenticated device can take over another device's match by uploading its session uuid
- **severity:** high
- **location:** `match_tracks/routes.py:369` (`Match.objects(uuid=match_uuid).first()`, not scoped to device), `routes.py:401-411` (overwrites `device_id`, `track`, `team_code` and so on), `routes.py:99-113`
- **what's wrong:** Matches are upserted by uuid alone. If the uuid already belongs to another device, the uploader's values replace it, including `device_id`.
- **failure scenario:** *(reproduced)* the victim uploads session U. The attacker, using its own device key, POSTs a session with uuid U to `/devices/<attacker>/sessions/` and gets 200. After that, the victim's `GET /devices/<victim>/matches` shows `total: 0`: the match now belongs to the attacker, with the attacker's track. Session uuids are public through M-2. The same overwrite also moves the match's `team_code`, which corrupts team stats.
- **suggested fix:** When an existing Match has a different `device_id`, return 409 (or ignore it). Also scope the embedded-session idempotency check at `routes.py:306` to the device.
- **clearly-wrong:** yes

### M-5 — `PUT /devices/<uuid>/` has no ownership check
- **severity:** high
- **location:** `match_tracks/routes.py:218-244` (has `@auth.login_required` but no `actor_denial`)
- **what's wrong:** Any authenticated principal can rename any device, or change its `vendor_identifier` (line 239-240).
- **failure scenario:** *(reproduced)* the attacker's device key PUTs `{'name':'pwned'}` to the victim's device and gets 200. The response body also echoes the victim's full embedded sessions with GPS. Changing `vendor_identifier` re-keys the victim's embedded sessions and fields to an id the attacker picks, which can hijack them or detach them from the victim.
- **suggested fix:** Add `actor_denial(identifier)`. Don't allow `vendor_identifier` to be changed. Don't echo sessions in the response.
- **clearly-wrong:** yes

### M-6 — Read-membership bypass: a device key that sends a mismatched `X-Device-ID` is let in
- **severity:** high
- **location:** `match_tracks/auth.py:110-111` (mismatch → `None`) together with `match_tracks/memberships.py:181-183` (`device_id is None` → allow)
- **what's wrong:** `effective_device_id()` returns None to signal "header disagrees with key", but `require_member` reads None as "old build, membership unknown → allow".
- **failure scenario:** *(reproduced)* a device key that isn't on team LIONS gets 403 on `GET /teams/LIONS/stats`. The same key with `X-Device-ID: zzz` gets 200 and the roster stats. The same applies to every `require_member` read: `GET /teams/<code>`, `/lineup`, `/next`, `/matches`, `/stats`, and probably the live, comments and events reads I didn't read.
- **suggested fix:** Separate "no header" from "header mismatch". Have `effective_device_id` raise or return a sentinel on mismatch and deny on that, or reject mismatches with 403 in `verify_token`/a `before_request` hook. Also reconsider the V3 §0 "no device id → allow" rule for device-key principals: a device key always has a device id.
- **clearly-wrong:** yes

### M-7 — A removed member can rejoin by leaving first
- **severity:** high
- **location:** `match_tracks/memberships.py:325` (`leave_team` deletes the membership row whatever its `removed_at`), then `memberships.py:281` (the `removed` check finds nothing)
- **what's wrong:** Soft removal is the captain's main moderation tool, and the removed device can erase it itself.
- **failure scenario:** *(reproduced)* a removed device POSTs a join and gets 403 `removed`. It then sends `DELETE /devices/<me>/teams/LIONS` (204) and POSTs the join again: 201 `joined: True`, as a fresh player with a new `member_id`, so the captain can't even tell it's the same device.
- **suggested fix:** On leave, keep removed rows: delete only rows where `removed_at=None`, or turn a leave into a tombstone that keeps `removed_at`.
- **clearly-wrong:** yes

### M-8 — Uploading a session auto-joins a team, skipping join rate limits, consent queues, archive and rotation checks
- **severity:** high (with device keys; under M-1 admin keys skip it anyway)
- **location:** `match_tracks/routes.py:320-359` (`_validate_session_team_memberships`), `routes.py:57-67` (`_ensure_team`)
- **what's wrong:** A device with no memberships that tags any `team_code` in a session upload gets a `DeviceTeamMembership` with no role and no `member_id`, which `ensure_team_roles` fills in later. None of `join_team`'s checks run: no `join_rate`, no `requires_consent` pending request (`memberships.py:293-302`), no `archived` check, no `code_rotated` check. If the tag doesn't match an existing `code`, a stub team is created.
- **failure scenario:** A fresh device guesses or learns a minors team's canonical code and uploads one session tagged with it. It becomes a member straight away, skipping the guardian and captain queue, and can read the roster, lineup and matches. If the team has no active members it becomes captain (`memberships.py:155`).
- **suggested fix:** Remove the auto-join, or send it through the same function `join_team` uses (rate limit, consent → pending, archived/rotated → refuse).
- **clearly-wrong:** no (the V1→V2 migration convenience was deliberate, but it now undermines V3)

### M-9 — StoreKit receipts aren't bound to a device or transaction: one purchase unlocks unlimited devices
- **severity:** high
- **location:** `match_tracks/entitlements.py:298-330` (stores by `(device_id, product_id)` only, and ignores `originalTransactionId`, `appAccountToken` and `revocationDate`)
- **what's wrong:** A valid signed transaction can be submitted for any number of device ids.
- **failure scenario:** One subscriber posts their JWS (readable on device, or shared) to `/devices/<X>/receipt` for as many X as they like, so everyone gets the team tier. A refunded or revoked transaction keeps granting access until `expiresDate`.
- **suggested fix:** Store `originalTransactionId` and allow it on a capped number of devices or one account. Reject when `revocationDate` is set. Better still, validate through the App Store Server API and listen to Server Notifications v2. The later branch commit 59ede00 ("entitlements by originalTransactionId … ASSN v2") seems to cover this.
- **clearly-wrong:** yes (the missing binding); the device-cap policy is a product decision

## Medium

### M-10 — JWS chain validation doesn't check Apple's StoreKit certificate OIDs
- **severity:** medium (latent: master reportedly has no pinned roots deployed, so the verifier returns 503 today. It becomes high once Apple Root CA G3 is pinned.)
- **location:** `match_tracks/entitlements.py:173-206`
- **what's wrong:** Any chain that ends at a pinned root is accepted, as long as issuers have `CA:TRUE` and the leaf has an EC key. Apple's guidance is to also require the leaf marker OID `1.2.840.113635.100.6.11.1` and the intermediate OID `1.2.840.113635.100.6.2.1`. Apple Root CA G3 signs many intermediates (WWDR and others) whose leaf certificates belong to third-party developers. There's no `pathLen` or chain-length check either.
- **failure scenario:** If an attacker holds an EC private key for any leaf that chains to Apple Root CA G3 (for example an Apple Pay payment-processing certificate, which is ECC P-256 under WWDR), they can sign a fake StoreKit payload and get the entitlement. I haven't checked this end to end; it's the standard reason Apple publishes those OIDs.
- **suggested fix:** Require the two OIDs and a chain length of exactly 3 (leaf, intermediate, root). Better, use Apple's `app-store-server-library` `SignedDataVerifier`, which also checks OCSP and the environment.
- **clearly-wrong:** yes (the missing OID check); not exploited here

### M-11 — Sandbox and Xcode receipts accepted as production entitlements
- **severity:** medium
- **location:** `match_tracks/entitlements.py:74, 104-109, 324-328` (`environment` is stored, never checked)
- **what's wrong:** TestFlight and Sandbox purchases are free and signed by the same Apple chain.
- **failure scenario:** A TestFlight tester buys the team tier for free in Sandbox and posts the receipt to the production API, which grants the paid feature.
- **suggested fix:** In prod, accept only `environment == 'Production'`, behind a config allow-list.
- **clearly-wrong:** no (product decision on beta testers)

### M-12 — Team-code shadowing: creating a team whose `code` equals another team's live join code hijacks lookups
- **severity:** medium
- **location:** `match_tracks/privacy.py:88-100` (`POST /teams` checks only `Team.objects(code=code)`), `routes.py:57-67` (`_ensure_team`, same check), `memberships.py:40-47` (`canonical_team_code` tries `code=` before `current_code=`)
- **failure scenario:** *(reproduced)* the captain rotates LIONS to `54EH5A`, and `GET /teams/54EH5A` returns 200 for the members. An attacker POSTs `/teams {'code':'54EH5A'}` and gets 201, owning a new team. After that, `GET /teams/54EH5A` resolves to the attacker's stub and the real members get 403 `not_a_member`. The app breaks for the whole team. Joins through `resolve_join` still reach the real team because it checks `current_code` first, so the two lookup orders disagree, which makes the result more confusing.
- **suggested fix:** In both create paths, refuse any code that collides with an existing `code`, `current_code` or in-grace `previous_code`. Make `canonical_team_code` and `resolve_join` use the same precedence. Better still, enforce one namespace with a unique index across all three fields, or a separate codes collection.
- **clearly-wrong:** yes

### M-13 — Device deletion leaves the device's data in several collections
- **severity:** medium (privacy and compliance)
- **location:** `match_tracks/privacy.py:133-205`
- **what's wrong:** The deletion doesn't touch `MatchEvent` (`match_events`, which has `device_id` and player notes; `models.py:184-199`), `SeedRequest` (`device_id`), `CommunityField.device_id` (the original uploader; only `contributing_device_ids` is cleaned), `Team.owner_device_id`, or `AuditLog.actor_device`. It tombstones `MatchComment` authors but keeps the comment bodies. Embedded `Device.sessions` are removed along with the `Device` document, which is fine.
- **failure scenario:** A guardian deletes a minor's data. The match events (goals, notes) and the device id stay in team timelines, and the user is told everything was deleted. The endpoint is also reachable by any admin-key holder for any device (M-1).
- **suggested fix:** Add the missing collections to the cascade. Decide on comment bodies and the audit log (keeping actor ids for 90 days may be fine, but write that down). Add a test that compares every `device_id`-bearing field in `models.py` with the cascade.
- **clearly-wrong:** yes (`MatchEvent` and `SeedRequest`); no (`AuditLog` and comments retention policy)

### M-14 — Unsafe defaults: a missing `ENV` means dev config and "any key is admin"
- **severity:** medium
- **location:** `match_tracks/__init__.py:11-22` (else-branch → `DevelopmentConfig`), `config.py:18-23` (`DEV_ACCEPT_ANY_API_KEY` defaults to on), `auth.py:44-46` (switched off only when `ENV == 'prod'`, exactly)
- **what's wrong:** This fails open. `Procfile` doesn't set `ENV`. Deploying with no `ENV`, or `ENV=production`, `ENV=Prod`, or `ENV=staging`, accepts every `Authorization: APIKey x` as admin. `ProductionConfig` is also chosen only on an exact match.
- **failure scenario:** A new environment or a renamed config var leaves a deployed instance fully open, and the only sign is one warning log line.
- **suggested fix:** Make "accept any key" opt-in (`DEV_ACCEPT_ANY_API_KEY=1`, off by default), and refuse to start with it on when `MONGO_URL` points anywhere other than localhost. Default an unknown `ENV` to production config.
- **clearly-wrong:** no (it's documented, but the default is risky)

### M-15 — A player can make themselves coach, which makes coach-only writes open to every member
- **severity:** medium
- **location:** `match_tracks/teams.py:304-311` ("anyone may set their own role")
- **failure scenario:** Any member PUTs `{'role':'coach'}` on their own `member_id`, then overwrites the lineup and next match (`teams.py:444, 525`). `require_coach_or_captain` doesn't protect anything.
- **suggested fix:** Only the captain grants coach. Members may only step down (coach → player).
- **clearly-wrong:** no (the comment says it's intended, but it cancels out the gate)

### M-16 — Rate limiter: unbounded memory, and the bucket key is the presented token even when it's invalid
- **severity:** medium (DoS)
- **location:** `match_tracks/rate_limit.py:46-51, 85-89`; `join_rate.py` (per-IP key)
- **what's wrong:** `_bucket_key` uses the raw token from the header whether or not it's valid, and `_buckets` is never evicted. Every route that puts `@rate_limited` after `@auth.login_required` rejects invalid tokens before the limiter runs, so normally the dict grows only by the number of valid keys. Under dev mode (M-14) every random token is valid, so an attacker who rotates tokens gets a fresh bucket each time and grows memory without bound. Separately, `request.remote_addr` isn't proxy-aware (no `ProxyFix`). Behind Heroku's router, every client probably shares one IP, so `join_rate`'s 60/hour per-IP cap becomes a global cap per worker, and one abuser can block joins for everyone. With `--workers=4`, all limits are also multiplied by 4.
- **suggested fix:** Add an LRU or TTL eviction. Set `ProxyFix(x_for=1)` to match the real proxy depth. Move the limiter to a shared store before relying on it.
- **clearly-wrong:** no (proxy setup depends on the deployment)

## Low

### M-17 — Bad input causes 500s
- **severity:** low
- **location:** `routes.py:268` and `routes.py:440` (`request.get_json()['sessions']`/`['fields']`: a non-JSON body or a missing key raises TypeError or KeyError → 500); `routes.py:599` and `routes.py:404` (`_parse_timestamp` → `fromisoformat` ValueError → 500 for `?since=garbage` or a bad `recorded_at`); `routes.py:649-651` (a negative `limit` slices from the end)
- **suggested fix:** Use `get_json(silent=True) or {}` with `.get`, and catch ValueError in `_parse_timestamp` the way `teams.py:35-44` already does.
- **clearly-wrong:** yes

### M-18 — Device secret issuance is first-come with no recovery
- **severity:** low
- **location:** `match_tracks/memberships.py:355-371`
- **what's wrong:** Any principal that can act as a device can claim its secret first; under M-1 that's anyone. After that, the real device gets `secret_already_issued` forever, which locks it out of all §2–§6 writes. Reinstalling the app has the same effect on a legitimate user.
- **suggested fix:** Bind issuance to a proof the device holds (for example App Attest or DeviceCheck), and provide a reset path.
- **clearly-wrong:** no

### M-19 — Unscoped `/teams/<code>/stats` and `/teams/<code>/matches` iterate every match with a Player lookup per row
- **severity:** low (DoS or cost)
- **location:** `routes.py:601-644`, `teams.py:602-624`, `teams.py:72-79` (two queries per member per `GET /teams/<code>`)
- **suggested fix:** Use aggregation pipelines or cached aggregates. Apply `limit` before grouping where possible.
- **clearly-wrong:** no

## Info
- **I-1** `auth.py:69,73`: key lookup is a plain dict membership test rather than a constant-time comparison. Not practically exploitable through hash lookup timing. Noting it only.
- **I-2** `teams.py:644-662`: `/join/<code>?team=` reflects attacker-chosen text into a page on the app's domain. It's HTML-escaped, so no XSS, but it allows content spoofing such as "Join *Official Club — enter your password at…*".
- **I-3** `auth.py:115-117`: device secrets are hashed with unsalted SHA-256. That's fine because they're 256-bit `token_urlsafe(32)` values, not passwords.

## Needs confirmation
- **M-1** depends on prod's shared app key being in `API_TOKENS`, which is what `join_rate.py:5-7` and the device-key design imply. Check prod config. If prod instead uses per-device `DEVICE_API_KEYS`, M-1 drops out, and M-6, M-7 and M-8 become the main exposure.
- **M-3:** whether prod's instance `config.py` sets `API_TOKENS`. If it doesn't, `hi-bob` is live.
- **M-10:** whether Apple root certificates are deployed.
- **M-16:** proxy depth and how many dynos run.
- Prod runs 30c7e11, not 03d2972. Any finding in code added after 30c7e11 (V3 teams, device secrets) doesn't apply to prod yet. M-2, M-3, M-5 and M-14 look older and probably do.

---

**Summary:** 3 critical, 6 high, 7 medium, 3 low, 3 info (22 items).


## Resolution (as of 47b9a53)
Baseline read of master at the time, not a line review.

| ID | Severity | Status | Where / why |
|---|---|---|---|
| M-1 | critical | fixed | e5eb9cf: app routes need `X-Device-ID` + `X-Device-Secret`, admin keys are 401 there and `effective_device_id()` is None for operators; `test_device_auth.py::test_admin_key_alone_is_401_on_app_routes`. |
| M-2 | critical | fixed | a2be353 removed `GET /devices/` (now 405, probed) and device reads need the device's own secret; `test_device_auth.py::test_admin_key_alone_is_401_on_app_routes`, `test_device_credentials.py::test_every_device_route_rejects_admin_without_secret`; no test names the removed list route. |
| M-3 | critical | fixed | a2be353: `DEFAULT_API_TOKENS` gone, `ProductionConfig.API_TOKENS` reads env, boot refuses when empty (`__init__.py:30-37`); the import-time boot guard has no unit test. |
| M-4 | high | fixed | 0780c5c: a session uuid owned by another device is not overwritten; `test_session_ingest_hardening.py::test_session_uuid_owned_by_another_device_is_not_overwritten`. |
| M-5 | high | fixed | 0780c5c: `update_device` has `actor_denial` and refuses changing `vendor_identifier` (`routes.py:205-241`); `test_session_ingest_hardening.py::test_device_registration_is_bound_to_the_authenticated_device`. |
| M-6 | high | fixed | e5eb9cf: `X-Device-ID` is now the authenticated identity, so the mismatch-returns-None path is gone; `test_device_auth.py::test_authenticated_device_cannot_act_for_another_path_device` (`require_member`'s None-allows branch remains, see S09-09). |
| M-7 | high | fixed | f3347a0: `leave_team` keeps removed rows; `test_team_create_and_join_hardening.py::test_removed_member_cannot_leave_and_rejoin`. |
| M-8 | high | fixed | 0780c5c: session upload never creates teams or memberships; `test_session_ingest_hardening.py::test_unknown_team_code_creates_nothing`, `::test_pending_and_declined_devices_are_not_joined_by_upload`. |
| M-9 | high | fixed | 93e90e4 + 6a38065: entitlements keyed by `originalTransactionId`, revocation honoured, `appAccountToken` = device id; `test_purchase_binding.py` (e.g. `test_replay_of_another_devices_transaction_keeps_payer_and_team`). |
| M-10 | medium | fixed | 6d6e34d: leaf + intermediate marker OIDs and leaf/intermediate/root shape required; `test_entitlements_chain.py::test_non_app_store_chains_are_rejected`, `::test_receipt_endpoint_rejects_a_chain_lacking_the_leaf_oid`. |
| M-11 | medium | fixed | be0b754: `ENTITLEMENT_ALLOWED_ENVIRONMENTS` refuses other environments (never cross-applies); `test_entitlements_environments.py::test_receipt_from_a_disallowed_environment_is_400`. Default still allows Sandbox for App Review (see T11-02). |
| M-12 | medium | fixed | 8354da5 + a9d98b2: codes are server-generated and checked against `code`/`current_code`/`previous_code` (`memberships.py:generate_unique_team_code`), no client-chosen codes; `test_team_create_and_join_hardening.py::test_code_collision_never_replaces_an_existing_team`, `test_session_ingest_hardening.py::test_unknown_code_cannot_shadow_a_rotated_teams_code`. |
| M-13 | medium | fixed | 9867380 (plus a2be353): cascade covers `MatchEvent`, `SeedRequest`, `CommunityField.device_id`, `Team.owner_device_id`; comments are deleted outright, `AuditLog` kept on purpose (`privacy.py:270`); `tests/integration/test_deletion_cascade.py::test_deleting_a_device_clears_every_collection_but_keeps_the_audit_trail`. |
| M-14 | medium | fixed | a2be353: unset or unknown `ENV` refuses to boot (`__init__.py:21-22`), prod hard-disables accept-any (`test_dev_mode_hard_disabled_under_prod_env`); dev still defaults accept-any on, tracked as S01-4 (s14c-1 pending). |
| M-15 | medium | fixed | f3347a0: only the captain grants coach, members may only step down; `test_team_create_and_join_hardening.py::test_player_cannot_make_themselves_coach_but_can_step_down`. |
| M-16 | medium | fixed | bd06fd1 + 9e515bf: limiter eviction, ProxyFix via `TRUSTED_PROXY_COUNT` (runbook §1b), invalid tokens fall to the IP bucket; `test_request_limits.py`, `test_auth_rate_limit.py::test_random_authorization_values_share_the_ip_bucket`. Limiter is still per process (`Procfile` runs `--workers=4`). |
| M-17 | low | open | Probed on this tree: `POST /devices/<id>/sessions/` with `{}` still raises `KeyError` (`routes.py:312`, same at `:496`) and `_parse_timestamp` (`routes.py:105`) still raises on `?since=garbage`; only the negative `limit` part is fixed (`routes.py:580`). |
| M-18 | low | superseded | By App Attest-gated issuance (25f2350) and rotate-with-current-secret (33d7b50); pre-claim of known ids is the accepted S09-03 residual. |
| M-19 | low | open | Unchanged: `/teams/<code>/stats` and `/matches` still iterate every match with a `Player` lookup per device (`routes.py:648-690`, `teams.py:72`, `:603`). |
| I-1 | info | not a bug | Dict membership lookup, no practical timing leak (same as S01-6). |
| I-2 | info | open | `teams.py:652-653` still reflects the escaped `?team=` text on the join page; not XSS, content-spoofing only. |
| I-3 | info | not a bug | Unsalted SHA-256 over 256-bit random secrets is fine; unchanged (`auth.py:hash_device_secret`). |
