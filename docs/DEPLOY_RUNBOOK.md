# Deploy runbook — launch security branch (`fix/claude_cli_launch-security-v3`)

This branch makes the backend **fail closed**: under `ENV=prod` it refuses to
boot unless `API_TOKENS` and `MONGO_URL` are set, and the built-in `hi-bob`
admin default is gone. Do the steps below **before** deploying, or the app will
crash-loop on boot. Nothing here has been applied to prod — these are for Ben.

## 0. The one thing that will break current installs
Prod today has no `API_TOKENS`, so it accepts only the built-in `hi-bob` admin
key. Under `ENV=prod` that is the *only* key that works — therefore the shared
key the iOS app fetches from CloudKit **is `hi-bob`**. The moment `API_TOKENS` is
set to anything that does not include `hi-bob`, every shipped install gets `401`.

Two ways through:
- **Zero-downtime transition (recommended):** include `hi-bob` in `API_TOKENS`
  for now, alongside a new strong operator key. Current installs keep working.
  Then migrate off the shared key (see `BACKEND_DEVICE_REGISTRATION.md`) and drop
  `hi-bob` on a dated sunset. Caveat: while `hi-bob` stays in `API_TOKENS` it is
  still an admin key — the hole is open until the device-credential migration
  lands and CloudKit is updated.
- **Hard cut:** set `API_TOKENS` without `hi-bob` and update the CloudKit shared
  key in the same window. Simpler, but every install that hasn't refreshed its
  CloudKit value 401s until it does.

## 1. Required dokku config (before deploy)
`API_TOKENS` and `DEVICE_API_KEYS` are now read from the env as JSON (added in
this branch, `config.py`), so set them with `dokku config:set`:

```
ssh dokku@service.nicemohawk.com config:set match-tracks \
  API_TOKENS='{"hi-bob":"legacy-shared","<NEW_STRONG_KEY>":"operator"}'
```

- `ENV=prod` and `MONGO_URL` are already set on the app (leave them).
- Generate `<NEW_STRONG_KEY>` with e.g. `python -c "import secrets;print(secrets.token_urlsafe(32))"`. Do not reuse `hi-bob` as the operator key.
- `DEVICE_API_KEYS` is optional (defaults to `{}`); per-device auth uses the V3
  `X-Device-Secret`, not this map.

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

**Rollout order:** deploy with `DEVICE_SECRET_DUAL_ACCEPT=1` → ship the iOS build
that registers (`GET /devices/challenge` → attested `POST /devices/<id>/secret`)
→ confirm installs have secrets → set `DEVICE_SECRET_DUAL_ACCEPT=0`. Hard cut =
skip the `=1` step; every un-registered install 401s immediately.

### 1b. Abuse limits (defaults are fine; set the proxy count)
| Key | Default | Prod |
|---|---|---|
| `TRUSTED_PROXY_COUNT` | `0` | **`1`** (behind dokku's nginx) — otherwise every client shares nginx's IP and the rate limiter throttles everyone together |
| `MAX_CONTENT_LENGTH` | `2097152` (2 MiB) | default |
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
  DEVICE_SECRET_DUAL_ACCEPT=1 \
  TRUSTED_PROXY_COUNT=1
```

### 1c. Behavior changes current installs will notice
- **Team codes are server-generated.** `POST /teams` ignores a client code and
  returns an 8-char code; joining an unknown code is `404 team_not_found` (no
  auto-create). The app must create teams via `POST /teams` and share the
  returned code. Existing teams keep their codes.
- **Device ids must be UUIDs** (path and `X-Device-ID`), else `400 invalid_device_id`.
- **Content reports:** operators triage with `GET /reports?status=open` and
  `POST /reports/<id>/review` using an `API_TOKENS` key.

## 2. Re-lock the Pipfile
This branch adds `cryptography` and `cbor2` to the `Pipfile` but **not** `Pipfile.lock`. The
dokku Python buildpack runs `pipenv install --deploy`, which fails if the lock is
out of sync. On a machine with pipenv + Python 3.13:

```
pipenv lock
```

Commit the updated `Pipfile.lock` before deploy. (It was not regenerated here —
no pipenv on the session host.)

## 3. Certs (so features stop 503ing)
- Entitlement receipts need `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` pointing at
  Apple's root PEM in the deploy env; `cryptography` is now available for it.
- Device registration (when built) needs Apple's **App Attest Root CA** PEM too.

## 4. Deploy + verify
```
git push dokku <this-branch-or-master>:refs/heads/main
```
Then verify:
- `curl -s http://match-tracks.service.nicemohawk.com/health` → `{"status":"ok"}`.
- `dokku logs match-tracks` shows no `RuntimeError: Refusing to start` (that
  means a required setting was missing — fix config, redeploy).
- A request with the new operator key is accepted; a request with no key is 401.

## 5. After deploy — shared-key demotion & sunset (tracked follow-up)
Keeping `hi-bob` in `API_TOKENS` keeps it an admin key. The durable fix:
1. Code: demote the shared key from admin to a limited device-scoped principal
   (not in `API_TOKENS`). *(Not in this branch.)*
2. Ship device registration + secrets; update the CloudKit value.
3. Drop `hi-bob` from `API_TOKENS` on a committed date; watch request logs by
   build to confirm shared-key traffic has aged out first.
