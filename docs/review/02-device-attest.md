# Review: `feature/claude_cli_s02-device-attest`

**Scope: line-reviewed — `git diff fix/claude_cli_s01-launch-security feature/claude_cli_s02-device-attest`**

Files covered: `Pipfile`, `config.py`, `match_tracks/attest.py` (new), `match_tracks/auth.py`,
`match_tracks/events.py`, `match_tracks/memberships.py`, `match_tracks/models.py`,
`match_tracks/routes.py`, `tests/conftest.py`, `tests/test_device_credentials.py` (new),
`tests/test_v3_captain_teams.py`. Context read (unchanged code): `team_admin.py`,
`privacy.py` (`create_team`), `comments.py`, and the installed `mongoengine/document.py`
(`_save_create`).

## Checked against Apple's App Attest server validation steps

| Apple step | Implemented | Where |
|---|---|---|
| 1. Verify `x5c` chain (credCert, intermediate) to the App Attest root | yes | `attest.py:140-161`, `:259-262` |
| 2. `clientDataHash = SHA256(challenge)`; `nonce = SHA256(authData ‖ clientDataHash)` | yes | `attest.py:266-267` |
| 3. Compare with credCert extension `1.2.840.113635.100.8.2` | yes | `attest.py:182-203`, `:268` |
| 4. `SHA256(credCert public key)` == key id | yes | `attest.py:291-295` |
| 5. `SHA256(App ID)` == `rpIdHash` | yes | `attest.py:281` |
| 6. counter == 0 | yes | `attest.py:283` |
| 7. aaguid is `appattest`(+7 zero bytes) or `appattestdevelop` | yes, both always (see S02-7) | `attest.py:285` |
| 8. `credentialId` == key id | yes | `attest.py:287` |
| 9. Store public key and receipt; use receipt for risk metric | key only; receipt ignored (documented) | `memberships.py:449` |
| Server-issued, single-use challenge | yes (atomic `find_one_and_delete`, 5-minute TTL, bound to device id) | `memberships.py:374-379` |
| Assertions (per request, `sign_count`) | not implemented (documented); `sign_count` is stored but unused | — |

The cryptographic verifier is sound. Each pair in the chain is signature-checked, issuers
must have `BasicConstraints.ca`, every cert's validity window is enforced, and the top
cert must match or be signed by a pinned root. Every unexpected exception becomes an
`AttestationError` (fails closed). A missing root, app id or `cbor2` fails closed. The
nonce parser reads `SEQUENCE{[1]{OCTET STRING}}` strictly by tag; trailing bytes are
ignored, which is harmless because the leaf is signed by Apple. The weaknesses are in
**what the attestation is bound to** and in the routes around it.

---

### S02-1 — Rotating with a fresh attestation lets anyone take over another device's identity
- **Severity:** high
- **Location:** `match_tracks/memberships.py:459-490` (in particular `:472-482`); `:213-227` (`actor_denial(…, require_secret=False)` passes any admin)
- **What's wrong:** `POST /devices/<id>/secret/rotate` without `X-Device-Secret` accepts *any* valid attestation for a challenge issued to `<id>`. Nothing ties the new attestation to the key already stored for that device (`attest_key_id`/`attest_public_key`), and `<id>` (the IDFV) is only claimed by the client. App Attest proves "a genuine instance of our app made this key". It doesn't prove "this is device `<id>`". The shared app key is still admin (see S01-1), so `actor_denial` passes for any `<id>`, and `GET /devices/challenge` with `X-Device-ID: <victim>` returns a challenge bound to the victim.
- **Failure scenario:** The attacker holds the shared key and has one real iPhone running the genuine app. They proxy their own traffic, request a challenge for the victim id, and feed it to their app's `attestKey` call. A jailbroken device can hook `DCAppAttestService` directly; App Attest still attests there. They then post the attestation to `/devices/<victim>/secret/rotate`. The server issues a new secret for the victim. The victim's secret is invalidated (locked out), and the attacker now acts as the victim on every secret-gated route: captain actions, lineup, receipts, deletion.
- **Suggested fix:** Allow rotation only with the current secret. To recover a lost Keychain entry, use the revoke-then-reattest flow (S02-3) under operator control, or require an App Attest *assertion* signed by the stored `attest_public_key`. Better: derive the device identity from the attested key, or bind the device id into `clientData` (`clientDataHash = SHA256(challenge ‖ device_id)`) and make one attested key map to one device id.
- **clearly-wrong:** yes (the binding gap is unambiguous; the exact recovery flow is a product choice).

### S02-2 — `DEVICE_SECRET_DUAL_ACCEPT` skips the secret even for devices that already have one
- **Severity:** high
- **Location:** `match_tracks/auth.py:134-144`
- **What's wrong:** With dual-accept on, a request that presents *no* secret is allowed when `record is None or record.revoked_at is None`. That includes every device that has registered a secret. The secret only stops a caller who presents a *wrong* one. During the migration window, the shared admin key plus `X-Device-ID: <victim>` and no `X-Device-Secret` gets through every `actor_denial` route for migrated devices too. In the `if not device_id` branch (`:134-136`), an admin with no device context passes `require_device_secret`. `events.annotate_event` then reaches `require_member(None)`, which allows "membership unknown" (not confirmed end to end; it depends on `require_team_entitlement`).
- **Failure scenario:** Ops turns on `DEVICE_SECRET_DUAL_ACCEPT=1` for the rollout, as the runbook says to. Every device stays impersonable exactly as before this branch for the whole window, including devices running the new build.
- **Suggested fix:** Tolerate a missing secret only when `record is None`. Once a device has a secret, require it. That is the point of the per-device migration.
- **clearly-wrong:** yes.

### S02-3 — Revocation is a dead end: a revoked device can never re-register
- **Severity:** medium
- **Location:** `match_tracks/memberships.py:439-440` (issue returns 409 if any record exists), `:466-467` (rotate returns 403 if revoked), `:498-506` (revoke only sets `revoked_at`)
- **What's wrong:** After `DELETE /devices/<id>/secret`, issuance fails with `secret_already_issued` because the record still exists, and rotation fails with `device_secret_revoked`. The design doc says "device must re-attest", but no route lets it. The only way out is `DELETE /devices/<id>`, which wipes all the user's data and itself needs a valid secret (S02-5). A revoked user is locked out permanently.
- **Failure scenario:** An operator revokes a leaked secret. The legitimate user can't get a new secret, and every device route returns 403 for good.
- **Suggested fix:** Let `issue_device_secret` replace a *revoked* record after a fresh, verified attestation (clear `revoked_at`, store the new key). Keep the 409 only for non-revoked records.
- **clearly-wrong:** yes.

### S02-4 — Issuing a first secret has the same identity-binding gap, so ids without a secret can be pre-claimed
- **Severity:** medium
- **Location:** `match_tracks/memberships.py:430-455`, `:415-426`
- **What's wrong:** This is the same root cause as S02-1, applied to first issuance. Every existing install has no secret yet. With the shared admin key, an attacker can request a challenge for any victim id, attest it on their own genuine install, and register the victim's secret first. The doc's stated goal for this branch ("an attacker can pre-claim or grief real device ids") isn't met. The "actor check as second factor" adds nothing while the app key is admin. Requires knowing the victim's IDFV.
- **Failure scenario:** The attacker pre-claims a known device id. The real device gets 409 on issuance forever (and see S02-3: no recovery path), while the attacker holds that device's identity.
- **Suggested fix:** Same as S02-1: bind the device id into the attested client data, or make the attested key id the identity. Demote the shared key so `actor_denial` isn't satisfied by an admin key on bootstrap routes.
- **clearly-wrong:** yes.

### S02-5 — Several device-acting writes still skip the secret check
- **Severity:** medium
- **Location:** `match_tracks/team_admin.py:51-123` (`PATCH`/`DELETE /teams/<code>`, `POST /teams/<code>/claim`), `match_tracks/privacy.py:78-121` (`POST /teams`: adopts unowned teams, toggles `requires_consent` as owner), `match_tracks/comments.py:111` (`POST /matches/<id>/comments`), `seeding.py:35` (`POST /fields/seed-request`)
- **What's wrong:** This branch's stated aim is that "a device id alone is not a credential" on app routes. These routes act as `effective_device_id()` (owner, author or requester) but never call `require_device_secret`. With the shared key plus `X-Device-ID: <owner>`, a caller can rename or archive a team, or flip `requires_consent` (the minors roster gate) off, with no secret. `claim_team` lets any admin principal transfer any team to any device id. That last one predates this branch, but nothing here closes it.
- **Failure scenario:** The attacker sends `PATCH /teams/<code> {"requires_consent": false}` as the owner's IDFV, and the minors' roster becomes visible to anyone who joins.
- **Suggested fix:** Call `require_device_secret(effective_device_id())` on every route that acts as a device, as `teams.py` already does. Add these routes to the `test_every_device_route_rejects_admin_without_secret` list.
- **clearly-wrong:** yes.

### S02-6 — `actor_denial` now blocks operators from compliance deletion
- **Severity:** medium
- **Location:** `match_tracks/memberships.py:213-227`, used by `match_tracks/privacy.py:136`
- **What's wrong:** Admin keys no longer satisfy `actor_denial` without the device's own secret (outside dual-accept). An operator can't carry out `DELETE /devices/<id>` for a user who emails a deletion request after losing their phone, or for a revoked device (S02-3). No admin-only alternative exists.
- **Failure scenario:** A GDPR/COPPA deletion request can't be fulfilled through the API.
- **Suggested fix:** Add an operator-only deletion path (`admin` principal plus audit log, no device secret), or let `delete_device_data` accept admin without the secret explicitly.
- **clearly-wrong:** no (policy), but there is currently *no* path.

### S02-7 — The development AAGUID is accepted in production
- **Severity:** medium
- **Location:** `match_tracks/attest.py:285`
- **What's wrong:** `appattestdevelop` attestations (Xcode development-signed builds: debuggable, `get-task-allow`) are accepted unconditionally. Anyone with access to the team's development signing (any team member, or a leaked dev profile or cert) can mint prod secrets from an instrumented build. Fixed in s07 (`ATTEST_ALLOW_DEVELOPMENT`).
- **Suggested fix:** Accept only `AAGUID_PRODUCTION` unless explicitly enabled (as s07 does).
- **clearly-wrong:** yes.

### S02-8 — Concurrent issuance silently overwrites: `NotUniqueError` never fires
- **Severity:** low
- **Location:** `match_tracks/memberships.py:438-452`
- **What's wrong:** `DeviceSecret(device_id=…).save()` on a document with an explicit primary key goes through mongoengine `_save_create`, which runs `find_one_and_replace` when `force_insert` is false. I confirmed this in the installed `mongoengine/document.py:497-517`. So the `except NotUniqueError` branch is dead code. Two issuances racing past the existence check at `:439` both return 201, and the later save replaces the earlier hash. Attestation verification between check and save widens the window.
- **Failure scenario:** Two concurrent first-launch registrations (or an attacker racing the real device) both get 201. One secret is immediately invalid.
- **Suggested fix:** Use `.save(force_insert=True)`, or an atomic `insert_one`.
- **clearly-wrong:** yes.

### S02-9 — The `clientDataHash` contract is UTF-8 of the challenge *string*
- **Severity:** low (interop)
- **Location:** `match_tracks/attest.py:266`
- **What's wrong:** The server hashes `challenge.encode('utf-8')`. The challenge is `token_urlsafe` text. If the iOS client base64url-decodes the challenge before hashing (a common pattern), every attestation fails with `nonce_mismatch`. The contract isn't written down in the diff.
- **Suggested fix:** Document that the client must compute `SHA256(Data(challenge.utf8))`, or decode on both sides consistently.
- **clearly-wrong:** no.

### S02-10 — Tests miss key-id hashing, the production AAGUID and chain-shape attacks
- **Severity:** low
- **Location:** `tests/test_device_credentials.py:307-311`, `:218`, `tests/conftest.py:103-106`
- **What's wrong:**
  - `test_verify_attestation_rejects_key_id_mismatch` passes a bogus `key_id`, which fails at `credential_id_mismatch` (step 8) before step 5. It doesn't assert the reason. The `SHA256(pubkey) == key_id` check (`attest.py:294`) is never reached by any negative test.
  - Every synthetic attestation used `AAGUID_DEVELOPMENT`, so the production AAGUID was untested on this branch.
  - No tests cover a non-CA intermediate, a leaf signed directly by the root, or x5c of length 1.
  - The issuance and rotation tests run with `ATTEST_ALLOW_UNVERIFIED=True` (conftest default), so rotation by attestation is tested only through the bypass. In that mode, `rotate` accepts `{"attestation": "x"}` with no challenge at all (`memberships.py:396-400`, non-prod only).
  - `ATTEST_APP_ID` and `ATTEST_APPLE_ROOT_CERTS_PATH` set by `pinned_app` aren't reset by the `app` fixture, so they leak between tests.
- **Suggested fix:** Add a test where `credentialId` matches but the cert key differs, plus chain-shape negative tests. Reset the attest config keys in the `app` fixture.
- **clearly-wrong:** yes for the misleading key-id test; no for the rest.

### S02-11 — Challenge issuance is unbounded per device
- **Severity:** low
- **Location:** `match_tracks/memberships.py:415-426`
- **What's wrong:** It is only limited by the generic `read` limiter. Each call inserts a row that the TTL index removes after 15 minutes. The design doc asked for 10/hr per device and 60/hr per IP.
- **Suggested fix:** Reuse the join limiter keyed by device and IP, as the doc specified.
- **clearly-wrong:** no.

### S02-12 — The receipt is discarded and `sign_count` is unused
- **Severity:** info
- **Location:** `match_tracks/attest.py:21-23`, `models.py` (`sign_count`)
- **What's wrong:** Apple recommends storing `attStmt.receipt` to request fraud-metric data later. Without assertions, the secret is a plain bearer token after issuance. App Attest protects only the bootstrap. Both are documented as out of scope.
- **clearly-wrong:** no.

---

**Count by severity:** critical 0 · high 2 · medium 5 · low 4 · info 1


## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S02-1 | high | fixed | 33d7b50: `rotate_device_secret` (`memberships.py:573`) needs the current secret, no attestation branch; `test_device_credentials.py::test_rotate_by_fresh_attestation_is_refused`. `docs/BACKEND_DEVICE_REGISTRATION.md:43-44,50` still describe attestation recovery (stale doc, open). |
| S02-2 | high | fixed | d4d82c7: `_authenticate_device` (`auth.py`) refuses legacy/device keys when any `DeviceSecret` row exists and a missing secret never passes; `test_device_auth.py::test_legacy_key_denied_for_a_device_that_has_a_secret`. |
| S02-3 | medium | deferred | Design choice now documented: revocation is for abuse, no un-revoke or re-attest route, recovery is a new device id (`BACKEND_DEVICE_REGISTRATION.md:46-49`); issuance still 409s on a revoked row (`memberships.py:549`). |
| S02-4 | medium | deferred | Same as S09-03: pre-claim of known device ids is a known deferral (listing leak closed by `fix/claude_cli_no-default-admin-key`, residual risk accepted). |
| S02-5 | medium | fixed | e5eb9cf: every acting route (`PATCH/DELETE /teams/<code>`, `/claim`, `POST /teams`, comments, `/fields/seed-request`) carries `@device_auth_required`; `test_device_auth.py::test_admin_key_alone_is_401_on_app_routes` lists them. |
| S02-6 | medium | open | No operator-only deletion path exists: `DELETE /devices/<id>` is `@device_auth_required` (`privacy.py:174`) and operator routes are only reports, secret revoke and `PATCH /operator/teams/<code>`. |
| S02-7 | medium | fixed in s14c-1 (pending) | dc098aa: `ATTEST_ALLOW_DEVELOPMENT` defaults off (`test_development_attestation_rejected_by_default`); forcing it off under `ENV=prod` is the s14c-1 part (same as S07-1). |
| S02-8 | low | fixed | 9bd5357: `.save(force_insert=True)` + `NotUniqueError` at `memberships.py:563`; `test_issue_racing_a_concurrent_issuance_is_409_and_keeps_the_first_row`. |
| S02-9 | low | fixed | e5eb9cf: contract documented at `BACKEND_DEVICE_REGISTRATION.md:20` (`SHA256(challenge string as UTF-8 bytes)`), matches `attest.py:281`. |
| S02-10 | low | open | Partly done: production AAGUID is now the default in `_build_attestation` and tested (`test_production_attestation_accepted_with_development_flag_on`). Still open: `test_verify_attestation_rejects_key_id_mismatch` unchanged and asserts no reason, no non-CA/direct-root/short-chain tests, `app` fixture (`conftest.py:84`) does not reset `ATTEST_APP_ID`/root path. |
| S02-11 | low | fixed | 9e515bf: max 5 outstanding challenges per device (`memberships.py:528-531`) plus per-IP bootstrap limiter (20/min, not the doc's 10/hr); `test_outstanding_challenges_are_capped_per_device`, `test_challenge_is_rate_limited_per_ip_in_the_bootstrap_scope`. |
| S02-12 | info | deferred | Receipt and assertions are out of scope for 1.0, listed under "Not built yet" in `BACKEND_DEVICE_REGISTRATION.md:52-54`; `sign_count` still unused. |
