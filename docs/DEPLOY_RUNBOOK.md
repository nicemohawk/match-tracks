# Deploy runbook — backend launch stack

Covers the stacked local branches up to `feature/claude_cli_ugc-export-observability`.
The backend **fails closed**: under `ENV=prod` it refuses to boot unless
`API_TOKENS` and `MONGO_URL` are set, and the built-in `hi-bob` admin default is
gone. Do the steps below **before** deploying, or the app will crash-loop on
boot. Nothing here has been applied to prod — these are for Ben.

## 0. Auth model and what breaks current installs
- **App routes** authenticate on `X-Device-ID` + `X-Device-Secret` (issued by
  App Attest registration). No `Authorization` header. Admin keys are rejected
  there. See `BACKEND_DEVICE_REGISTRATION.md`.
- **Operator routes** — `GET /reports`, `POST /reports/<id>/review`,
  `DELETE /devices/<id>/secret` and `PATCH /operator/teams/<code>` — take
  `Authorization: APIKey <API_TOKENS key>`. Owner rename/archive/claim and field
  seed requests are app routes for the owning/requesting device.
- **Abusive team name:** `PATCH /operator/teams/<code>` with
  `{"name": "Team 1", "reason": "..."}` (or `{"archived": true}`). The change is
  audit-logged and locks that field against owner/captain edits; lift with
  `{"unlock_name": true}` / `{"archived": false}`.

Prod today accepts only the built-in `hi-bob` admin key, so the shared key the
current iOS build fetches from CloudKit **is `hi-bob`**. After this deploy, an
install that has not registered a device secret gets `401` on every app route.

- **Hard cut (recommended for 1.0 — only Ben's installs exist):**
  `DEVICE_SECRET_DUAL_ACCEPT=0`, `LEGACY_SHARED_API_KEYS` unset. Ship the
  registering iOS build in the same window.
- **Rollout window:** `LEGACY_SHARED_API_KEYS=hi-bob` +
  `DEVICE_SECRET_DUAL_ACCEPT=1`. Old builds keep working, scoped to the
  `X-Device-ID` they send and never admin. Clear both once installs register.

**Never put `hi-bob` in `API_TOKENS`** — that makes it an operator key.

## 1. Required dokku config (before deploy)
`API_TOKENS`, `DEVICE_API_KEYS` and `LEGACY_SHARED_API_KEYS` are read from the
env, so set them with `dokku config:set`:

```
ssh dokku@service.nicemohawk.com config:set match-tracks \
  API_TOKENS='{"<NEW_STRONG_KEY>":"operator"}'
```

- `ENV=prod` and `MONGO_URL` are already set on the app (leave them).
- Generate `<NEW_STRONG_KEY>` with e.g. `python -c "import secrets;print(secrets.token_urlsafe(32))"`.
- `DEVICE_API_KEYS` is optional (defaults to `{}`); app auth uses `X-Device-Secret`.
- `LEGACY_SHARED_API_KEYS` only for the rollout-window path above.

### 1a. Device credentials (App Attest) — required for secret issuance in prod
| Key | Set to | If unset |
|---|---|---|
| `ATTEST_APP_ID` | `<10-char Apple Team ID>.com.nicemohawk.MatchTracker` | `POST /devices/<id>/secret` → 503 `attestation_unconfigured`; no new device can register |
| `ATTEST_APPLE_ROOT_CERTS_PATH` | Path in the container to Apple's App Attest Root CA PEM (file or directory) | Every attestation fails `no_pinned_roots_configured` |
| `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` | Path to Apple's root PEM for StoreKit JWS | Receipt verification 503s |
| `DEVICE_SECRET_DUAL_ACCEPT` | `1` during client rollout, `0` after | Default `0`: any install without a registered secret gets 401 on every device route |
| `ATTEST_ALLOW_DEVELOPMENT` | Leave unset (`0`) in prod | Default `0`: only production attestations (AAGUID `appattest`) register |

**Attestation environments.** TestFlight and App Store builds always attest in
Apple's production environment (AAGUID `appattest` + 7 zero bytes) and are always
accepted. Development-signed (Xcode) builds attest in the sandbox (AAGUID
`appattestdevelop`) and are rejected with `development_attestation_not_allowed`
unless `ATTEST_ALLOW_DEVELOPMENT=1`. Both are fully verified against Apple's
root either way; set the flag only on a dev/staging backend. Any other AAGUID is
rejected. Only the iOS app registers; the watch app and widgets never call the
server.

`ATTEST_ALLOW_UNVERIFIED` is test-only and is ignored under `ENV=prod`; never
set it. There is no unattested registration path in production for 1.0.
The root PEMs must be in the deployed image (commit them under e.g. `certs/`) or
mounted with `dokku storage:mount`; dokku does not persist files written at runtime.

**Rollout order:** hard cut (default) = deploy with `DEVICE_SECRET_DUAL_ACCEPT=0`
and ship the iOS build that registers (`GET /devices/challenge` → attested
`POST /devices/<id>/secret`, no API key) in the same window. Rollout window =
also set `LEGACY_SHARED_API_KEYS` + `DEVICE_SECRET_DUAL_ACCEPT=1`, confirm
installs have secrets, then unset both.

### 1b. Abuse limits (defaults are fine; set the proxy count)
| Key | Default | Prod |
|---|---|---|
| `TRUSTED_PROXY_COUNT` | `0` | **`1`** (behind dokku's nginx) — otherwise every client shares nginx's IP and the rate limiter throttles everyone together |
| `MAX_CONTENT_LENGTH` | `16777216` (16 MiB) | default (room for batched offline session uploads) |
| `MAX_TRACK_POINTS` | `50000` | default |
| `MAX_EVENTS_PER_REQUEST` | `2000` | default |
| `MAX_STRING_LENGTH` | `4000` | default |
| `RATE_LIMIT_MAX_BUCKETS` | `50000` | default |
| `TEAM_CODE_LENGTH` | `8` | default |

The rate limiter is in-process: with `--workers=4` each worker enforces its own
budget (effective limit ≈ 4× per client). A shared Redis limiter is deferred.

Full prod config in one command (fill the placeholders):
```
ssh dokku@service.nicemohawk.com config:set match-tracks \
  API_TOKENS='{"<NEW_STRONG_KEY>":"operator"}' \
  ATTEST_APP_ID='<TEAMID>.com.nicemohawk.MatchTracker' \
  ATTEST_APPLE_ROOT_CERTS_PATH='/app/certs/apple-app-attest-root.pem' \
  ENTITLEMENT_APPLE_ROOT_CERTS_PATH='/app/certs/apple-root.pem' \
  DEVICE_SECRET_DUAL_ACCEPT=0 \
  TRUSTED_PROXY_COUNT=1
```

### 1c. Behavior changes current installs will notice
- **Team codes are server-generated.** `POST /teams` ignores a client code and
  returns an 8-char code; joining an unknown code is `404 team_not_found` (no
  auto-create). The app must create teams via `POST /teams` and share the
  returned code. Existing teams keep their codes.
- **Device ids must be UUIDs** (path and `X-Device-ID`), else `400 invalid_device_id`.
- **App requests carry no API key.** `X-Device-ID` + `X-Device-Secret` only;
  admin keys get `401` on app routes. Export (`GET /devices/<id>/export`) is
  device-only.
- **`POST /teams` accepts `Idempotency-Key`** so a retried create returns the
  same team.
- **Moderation:** operators can hide reported content on review
  (`{"action":"hide"}`); devices can block teammates (`/devices/<id>/blocks`).
- **Content reports:** operators triage with `GET /reports?status=open` and
  `POST /reports/<id>/review` using an `API_TOKENS` key.

### 1d. Subscriptions and App Store Server Notifications
- **App Store Connect → App Information → App Store Server Notifications:** set
  the Production and Sandbox URLs to
  `https://<backend host>/appstore/notifications`, Version 2. This needs TLS
  on the backend host first.
- The notification JWS chains to the same Apple root as receipts
  (`ENTITLEMENT_APPLE_ROOT_CERTS_PATH`). Without it the endpoint answers 503 and
  Apple retries.
- `ENTITLEMENTS_ENFORCED` defaults to on. Team features (live, formation,
  events, comments and notes, per-match coach stats) need an attached Team
  subscription.
- `RATE_LIMIT_APPSTORE_PER_MINUTE` (default 600 per IP) for the notifications endpoint.
- **One-time migration:** run `scripts/migrate_entitlements_v4.py` against prod
  Mongo once after deploy. It drops the old (device_id, product_id) unique index
  and backfills `kind`/`status`. Until it runs, legacy rows still read as active.
- New teams require captain approval by default; existing teams stay open.

## 2. Dependencies
`Pipfile.lock` is committed and current; CI installs from it (`pipenv sync --dev`)
and audits it. The dokku buildpack installs from the same lock. After changing the
`Pipfile`, run `pipenv lock` and commit the lock in the same PR.

## 3. Certs (so features stop 503ing)
- Entitlement receipts need `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` pointing at
  Apple's root PEM in the deploy env; `cryptography` is now available for it.
- Device registration needs Apple's **App Attest Root CA** PEM
  (`ATTEST_APPLE_ROOT_CERTS_PATH`).
- Optional: `SENTRY_DSN` enables error reporting, but only if `sentry-sdk` is
  added to the Pipfile; unset = no-op.

## 3a. Index changes on an existing database
mongoengine creates missing indexes at boot but never changes an existing
one. If `join_requests` already has its TTL index from an earlier deploy
(14 days), raise it to 30 days before deploying:
```
db.runCommand({collMod: "join_requests",
  index: {keyPattern: {requested_at: 1}, expireAfterSeconds: 2592000}})
```

## 4. Deploy + verify
```
git push dokku <this-branch-or-master>:refs/heads/main
```
Then verify:
- `curl -s http://match-tracks.service.nicemohawk.com/health` → `{"status":"ok"}`.
- `dokku logs match-tracks` shows no `RuntimeError: Refusing to start` (that
  means a required setting was missing — fix config, redeploy).
- A request with the new operator key is accepted on an operator route
  (e.g. `GET /reports`); an app route with no credentials is
  `401 device_auth_required`; responses carry `X-Request-ID`.

## 5. After deploy — retire the shared key
1. If you used the rollout window: once request logs show no legacy-key
   traffic, `dokku config:unset match-tracks LEGACY_SHARED_API_KEYS` and set
   `DEVICE_SECRET_DUAL_ACCEPT=0`.
2. Remove the shared key from CloudKit so old builds stop fetching it.
