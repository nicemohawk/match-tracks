# Review: s09 — device auth without API key

**Scope: line-reviewed — `git diff feature/claude_cli_s08-idempotency-export-logging feature/claude_cli_s09-device-auth-no-api-key`**

Read every line of: `config.py`, `match_tracks/auth.py`, `match_tracks/rate_limit.py`,
`match_tracks/memberships.py`, `match_tracks/privacy.py`, `match_tracks/teams.py`,
`match_tracks/team_admin.py`, `match_tracks/routes.py`, `match_tracks/blocks.py`,
`match_tracks/comments.py`, `match_tracks/entitlements.py`, `match_tracks/events.py`,
`match_tracks/formation.py`, `match_tracks/live.py`, `match_tracks/reports.py`,
`match_tracks/seeding.py`, `docs/BACKEND_DEVICE_REGISTRATION.md`, `docs/DEPLOY_RUNBOOK.md`,
`tests/conftest.py`, `tests/helpers.py`, `tests/test_device_auth.py`.

**The test churn was sampled, not read line by line.** For the remaining ~20 test files I grepped
every 401/403/admin/legacy/dual-accept assertion and read each one in context, to check it against
the auto-credential test client (see S09-08). I also enumerated every route decorator at the s09 tip
to confirm coverage.

Line numbers are at the s09 branch tip. A probe test
(`/private/tmp/claude-501/s/673147587240/scratchpad/probe_s09.py`, run against an extracted s09
tree) confirmed S09-01 and S09-02.

Route coverage: every `/devices/...`, `/teams/...`, `/matches/...` and `/fields/...` app route
carries `@device_auth_required`. Operator routes (`GET /reports`, `POST /reports/<id>/review`,
`DELETE /devices/<id>/secret`) carry `@auth.login_required` and re-check `admin`. Only `/`,
`/index/`, `/health`, `/join/<code>`, the AASA file and the three bootstrap routes are
unauthenticated. With dual-accept off and the bootstrap routes set aside, no app route is reachable
without a valid secret, and none is reachable with an admin key alone.

---

### S09-01 — Any attested app instance can take over any device by rotating its secret
- **Severity:** high
- **Location:** `match_tracks/memberships.py:465-503` (`rotate_device_secret`, attestation branch
  `:486-492`); `bootstrap_device_denial` (`auth.py:217`)
- **What's wrong:** Rotation without the current secret is allowed on "a fresh attestation". But
  `_verified_attestation` only proves that *some* genuine app instance attested a challenge. That
  challenge is minted unauthenticated for whatever `X-Device-ID` the caller claims
  (`issue_device_challenge`). Nothing ties the attestation to the device's registered
  `attest_key_id` / `attest_public_key`. s08 still gated this route with `actor_denial(...,
  require_secret=False)`; s09 removed that gate, so attestation is now the only proof.
- **Failure scenario:** The attacker knows a victim's device UUID (from logs, Sentry, an old backup or
  a shared screen). On their own iPhone, running the App Store build behind a proxy, they
  `GET /devices/challenge` with `X-Device-ID: <victim>`, let the app attest it, then
  `POST /devices/<victim>/secret/rotate {key_id, attestation, challenge}`. They get `200 {secret}`.
  The victim's secret stops working (403 on every route), and the attacker now holds the victim's
  identity: captaincy, export (`GET /devices/<victim>/export`) and erasure (`DELETE /devices/<victim>`).
  I confirmed this in the test harness: `ATTEST_ALLOW_UNVERIFIED` stands in for a genuine
  attestation, and the victim's old secret then gets 403. In any non-prod deploy with
  `ATTEST_ALLOW_UNVERIFIED`, no attestation or challenge is needed at all (`memberships.py:398-406`).
- **Fix:** Lost-secret recovery must prove possession of the *registered* App Attest key. Verify an
  App Attest **assertion** over a fresh challenge against `record.attest_public_key` (with a
  sign-count check). Do not accept a fresh attestation from any key. Until assertions exist, drop the
  attestation branch: recovery is "reinstall with a new device id", which the docs already describe
  for revocation.
- **clearly-wrong:** yes

### S09-02 — The legacy shared key impersonates devices that already have a secret
- **Severity:** high when `DEVICE_SECRET_DUAL_ACCEPT=1` (the documented rollout-window path); none under the recommended hard cut
- **Location:** `match_tracks/auth.py:176-194` (`_authenticate_device` dual-accept branch, esp. `:182` and `:192`)
- **What's wrong:** `api_key in legacy_keys and device_id` admits *any* `X-Device-ID`. The key is the
  CloudKit-distributed `hi-bob`, shipped to every install. The only device-specific check is "not
  revoked". A device that has registered a non-revoked secret is still accepted on the legacy key,
  so registering protects nothing during the window.
- **Failure scenario:** With dual-accept on, `Authorization: APIKey hi-bob` +
  `X-Device-ID: <victim>` exports, deletes, or acts as the captain of any device, including fully
  migrated ones (confirmed: export of an enrolled device returns 200). The same principal shares the
  victim's rate-limit bucket (`rate_limit.py:83`), so the attacker can also keep a migrated victim
  at 429. Cycling `X-Device-ID` gives the attacker a fresh bucket on every request.
- **Fix:** In the legacy branch, refuse when a `DeviceSecret` record exists for the device, revoked
  or not (`if record is not None: return 401 device_auth_required`). The legacy key should only
  cover devices that have never registered. Apply the same rule to the `DEVICE_API_KEYS` and
  dev-mode branches.
- **clearly-wrong:** yes

### S09-03 — Unauthenticated issuance lets anyone pre-claim legacy or erased device ids
- **Severity:** medium
- **Location:** `match_tracks/memberships.py:436-459` (`issue_device_secret`); interacts with
  `privacy.py:190` (erasure deletes `DeviceSecret` but leaves `Team.owner_device_id`)
- **What's wrong:** Issuance needs only an attestation (same proof as S09-01) for a device id with no
  `DeviceSecret` row. Before s09, the old design doc required the actor check "as a second factor".
  Two kinds of id have no row yet still own data: (a) every pre-existing install during the rollout
  window, whose matches, memberships and captaincies predate secrets; (b) any device after
  `DELETE /devices/<id>`, because the cascade removes the secret but does not clear
  `Team.owner_device_id` for teams it created.
- **Failure scenario:** (a) The attacker registers a secret for a known legacy device id first. They
  inherit its history and roles, and the real install gets `409 secret_already_issued` forever.
  (b) After a team owner erases their device, the attacker registers that id and becomes owner of
  the orphaned teams (rename, archive, consent toggle).
- **Fix:** (a) During dual-accept, require the legacy credential (or the device key) on issuance for
  ids that already have server-side data. (b) In the erasure cascade, null `owner_device_id` on
  teams the device owns, and keep a tombstone `DeviceSecret` (revoked) so the id cannot be
  re-registered.
- **clearly-wrong:** yes for (b); (a) is a design gap

### S09-04 — Bootstrap limiter keyed on a claimed id: victim lockout and cheap identity minting
- **Severity:** medium
- **Location:** `match_tracks/rate_limit.py:91-100` (`_unauthenticated_bucket_keys`), `:136-142`
- **What's wrong:** (1) The per-claimed-device bucket is keyed on an attacker-supplied id, and every
  key's bucket is consumed even after one denies. An attacker at the normal write rate
  (`RATE_LIMIT_WRITE_PER_MINUTE`, default 60/min) against `POST /devices/<victim>/secret[/rotate]`
  keeps the victim's bucket empty, so the real device cannot register or recover. (2) The per-IP
  budget uses the same generic 60 writes/min, which allows about 3,600 attested identities per hour
  per IP. The old design called for 10/hr per device and 60/hr per IP. That makes per-device limits
  (seed requests 1/day, join-rate, team create) easy to sidestep by minting device ids.
- **Fix:** Give bootstrap routes their own hourly limits (for example 10/hr per claimed id, 60/hr
  per IP). Count only successful issuance against the claimed-id bucket, so failed or forged
  attempts cannot drain a victim's budget.
- **clearly-wrong:** no

### S09-05 — Failed device authentication is not rate-limited and costs a DB round trip
- **Severity:** low
- **Location:** decorator order `@device_auth_required` then `@rate_limited` on every app route;
  `auth.py:153-172`
- **What's wrong:** Auth runs before the limiter, so a 401/403 never consumes a bucket. Before s09
  the outer check was a dict lookup. Now every request with an `X-Device-Secret` does a
  `DeviceSecret` query plus SHA-256. Brute force is infeasible (32-byte token), but floods with
  random UUID/secret pairs hit Mongo with no throttle.
- **Fix:** Put a coarse per-IP limiter in front of `device_auth_required`, or count auth failures per IP.
- **clearly-wrong:** no

### S09-06 — `effective_device_id()` trusts `X-Device-ID` for admin principals
- **Severity:** low
- **Location:** `match_tracks/auth.py:118-133`
- **What's wrong:** On operator routes, the header is accepted without proof and feeds
  `log_audit(actor_device=...)` (revoke, report review, and s10 operator rename/archive) and the
  request-log `device_id`. No operator route uses it for authorisation today, so this is only an
  audit-integrity issue. But the rest of the codebase reads `effective_device_id()` as an
  authenticated identity (`require_member` treats None as "allow", `principal_owns_team`), so a
  future operator route that calls one of those helpers would be acting on a spoofable header.
- **Fix:** Return None for admin principals (operators are not devices). Log the header separately
  as `claimed_device_id` if it is needed for correlation.
- **clearly-wrong:** yes (the comment says "for audit attribution", and attribution from an unauthenticated header is wrong)

### S09-07 — Legacy `/devices/` POST and PUT are not bound to the authenticated device
- **Severity:** low (existed before s09, but s09's "app routes are bound to the device" claim does not hold here)
- **Location:** `match_tracks/routes.py:165-191` (`create_device`, `existing.name = ...` at `:186`);
  `:241` (`update_device` writes `vendor_identifier` from the body)
- **What's wrong:** `POST /devices/` takes `vendor_identifier` from the body and creates or renames
  that Device row without comparing it to `effective_device_id()`. `PUT /devices/<self>/` lets a
  device rewrite its row's `vendor_identifier` to another id.
- **Failure scenario:** Device A renames device B's legacy `Device.name`. Or A re-keys its own row
  to B's id, which makes `get_device` / export for B return A's sessions and fields (and collides
  on the unique index).
- **Fix:** In `create_device`, require `vendor_identifier == effective_device_id()` (or default it
  to that). Reject `vendor_identifier` in the PUT body.
- **clearly-wrong:** yes

### S09-08 — Test client auto-injects credentials; enforcement relies on `bare_client` discipline
- **Severity:** low (test quality; no vacuous security test found)
- **Location:** `tests/conftest.py:50-80` (`DeviceSecretClient.open`)
- **What's wrong:** On any request without `X-Device-Secret`, the default `client` picks a device
  (`X-Device-ID`, else a `DEVICE_API_KEYS` hit, else the `/devices/<id>` path segment), **creates a
  `DeviceSecret` row for it** and adds both headers. Consequences:
  - Any test that uses `client` to show "admin key only" or "no credentials" on a
    `/devices/<id>/...` path is silently authenticated as the path device. I checked every 401/admin
    assertion: they use `bare_client` (`test_device_auth.py`, `test_device_credentials.py`,
    `test_privacy.py:266`, `test_v2_integration.py:343/525`, `test_memberships.py:165`,
    `test_team_admin.py:159`, `test_idempotency_export.py:87/185`). The `client` + admin cases hit
    non-device paths (`/teams/red/stats`, `/matches/.../comments`, `/reports`), where nothing is
    injected. So none are vacuous today.
  - Misleading names remain: `test_legacy_compat.py:23-58` ("legacy … upload", `headers=admin_headers`)
    pass only because the client authenticates as the path device. The admin header has no effect,
    which contradicts the s09 rule that admin keys get 401 on app routes.
  - The side-effect `DeviceSecret` row means a `client` call can never exercise the "no secret
    record yet" state. That state is exactly what S09-02 and S09-03 depend on, and it has no tests.
- **Fix:** Have `DeviceSecretClient` inject only when the test passes an explicit
  `X-Device-ID` (never infer from the path or an admin key), and assert it never runs alongside an
  `Authorization` header. Rename or rewrite the `test_legacy_compat` cases. Add tests: legacy key
  refused for an enrolled device; attestation-rotate refused for another device's id; issuance for
  an erased device id.
- **clearly-wrong:** no

### S09-09 — Dead "device-less caller is allowed" branches stay in authorization helpers
- **Severity:** info
- **Location:** `match_tracks/memberships.py:201` (`require_member`: `device_id is None → allow`)
- **What's wrong:** No device principal can have a None id any more, so the branch is unreachable
  from app routes. It fails open if a helper is ever called from an operator route, where
  `effective_device_id()` can be None (and see S09-06).
- **Fix:** Make it fail closed (`return 401 device_auth_required`).
- **clearly-wrong:** no

---

Checked with no issues found: `device_auth_required` sets only `g.device_principal` and never the
flask_httpauth user. `current_principal()` prefers the device principal, which is safe because the
two decorators are never stacked. A presented but wrong secret never falls back to the legacy key.
Admin keys cannot reach app routes (`verify_token` is consulted only by `login_required`). Legacy
and device-key principals are never `admin` and get 401 on operator routes. A per-device key
cannot claim another `X-Device-ID`. `bootstrap_device_denial` binds header to path, and the
challenge is bound to the device id and consumed atomically. The idempotency scope is now always
`device:<id>`. All admin-bypass removals (`require_member/captain/coach`, `principal_owns_team`,
`claim_team`, entitlements, comments, session-team validation, seeding identity) are consistent.

**Count by severity:** critical 0 · high 2 · medium 2 · low 4 · info 1

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S09-01 | high | fixed | 33d7b50: `rotate_device_secret` (`memberships.py:573`) needs the current secret, no attestation branch; `test_rotate_by_fresh_attestation_is_refused`. |
| S09-02 | high | fixed | d4d82c7: `_authenticate_device` (`auth.py`, legacy/device-key branch) returns 401 `device_secret_required` when any `DeviceSecret` row exists; `test_legacy_key_denied_for_a_device_that_has_a_secret`, `test_per_device_key_denied_for_a_device_that_has_a_secret`. |
| S09-03 | medium | deferred | (a) pre-claim of known device ids: known deferral, id-listing leak closed by `fix/claude_cli_no-default-admin-key`, residual risk accepted. (b) 9867380 clears `Team.owner_device_id` on erasure (`privacy.py:209`, `test_deletion_cascade.py:23`) but no revoked tombstone `DeviceSecret` is kept (`privacy.py:232` deletes it). |
| S09-04 | medium | fixed | 9e515bf: `_unauthenticated_bucket_keys` (`rate_limit.py`) keys bootstrap on IP only, so no victim lockout; `test_bootstrap_has_no_per_claimed_device_bucket`. Limit is 20/min/IP (`test_bootstrap_default_limit_is_twenty_per_minute_per_ip`), not the hourly 10/60 suggested. |
| S09-05 | low | fixed in s14c-1 (pending) | Per-IP failed-auth rate limit is not yet on this branch (`device_auth_required` still runs before any limiter). |
| S09-06 | low | fixed | 8b5192c: `effective_device_id()` returns None for admin principals (`auth.py`); `test_operator_audit_row_ignores_a_spoofed_device_header`, `test_operator_secret_revocation_audit_has_no_claimed_device`. |
| S09-07 | low | fixed | 0780c5c: `create_device` 403 `not_your_device` unless id == `effective_device_id()`, `update_device` refuses changing `vendor_identifier` (`routes.py`); `test_device_registration_is_bound_to_the_authenticated_device`. |
| S09-08 | low | deferred | Test-quality, partly open: `DeviceSecretClient` (`tests/conftest.py:50`) still infers the device from path/admin key and `test_legacy_compat.py` is unchanged. Added: legacy-key-refused-for-enrolled (d4d82c7) and attestation-rotate-refused (33d7b50) tests; no erased-id issuance test found. |
| S09-09 | info | deferred | `require_member` (`memberships.py:245`) still allows `device_id is None`; unreachable from app routes (device principals always carry an id) and no operator route calls it. |
