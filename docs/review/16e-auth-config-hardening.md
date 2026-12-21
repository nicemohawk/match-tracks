# Review: fix/claude_cli_s16e-auth-config-hardening

- Branch: `fix/claude_cli_s16e-auth-config-hardening`
- Base: `fix/claude_cli_s16d-app-attest-parsing` (5765f62)
- Head SHA: 5ee1b933d86bf291db8168520dcf5c72f14e54ba
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent reviewer, not the author
- Date: 2026-12-21

Tests: `ENV=test pytest tests/ -q` at this head: 673 passed, 26 deselected.

## Findings

### S16E-1: Medium. The boot guard skips `TRUSTED_PROXY_COUNT`, which the new failed-auth bucket needs to avoid locking out every user at once
- File: match_tracks/__init__.py:40-53 (guard), 55-61 (ProxyFix); match_tracks/rate_limit.py `_auth_failure_key`; match_tracks/auth.py:236-241
- Scenario: prod runs behind dokku's nginx. If `TRUSTED_PROXY_COUNT` is left at its default of 0, `request.remote_addr` is nginx's address for every client, so all users share one `auth_failure` bucket. Thirty failed requests a minute from anyone empty it: an attacker with no credentials, or a few old-build installs still sending `hi-bob` after the hard cut, each request a 401. From then on, every authenticated app and operator route returns 429 for every user, for as long as the failures continue. The runbook says this setting is "essential", but boot refusal does not enforce it. The cost of forgetting it went up with this branch: before, the shared bucket only throttled; now it denies every route.
- Fix: under ENV=prod, refuse to boot when `TRUSTED_PROXY_COUNT < 1`, or allow an explicit `TRUSTED_PROXY_COUNT=0` override for a direct-exposure deploy. A value set too high is also dangerous. If it exceeds the real hop count, a client can choose its own `remote_addr` through `X-Forwarded-For`, which lets it skip the limiter and empty a chosen victim IP's bucket. The runbook should say "exactly the number of proxies".

### S16E-2: Medium. Failures that are not attacks spend the shared per-IP budget, so clients on the same NAT lock each other out
- File: match_tracks/auth.py:239-241 (any 401/403 from `_authenticate_device` is recorded), 57-62 (operator error handler)
- Scenario: the recorded statuses include `device_auth_required` (no credentials at all: old app builds after `DEVICE_SECRET_DUAL_ACCEPT=0`), `device_secret_invalid` (the row is gone after a privacy erasure, or the app was reinstalled with a stale keychain secret), and `device_secret_revoked`. Clients in these states retry on every launch, refresh and background fetch. Mobile carriers' CGNAT, and venue or club Wi-Fi at a match, put many users behind one IPv4 address. A few stuck clients, or one deliberately noisy client on the same NAT, push that IP past 30/min. Every valid device behind it then gets 429 on every authenticated route, and the 429 is returned before the valid secret is checked. The runbook names the trade-off, but the recorded set is broader than "wrong secret". An unauthenticated request with no credentials costs the same as a guessed secret. Device secrets and operator keys are 256-bit random, so the limiter does nothing against guessing anyway.
- Fix (any of these): (a) record only presented-but-wrong credentials (`device_secret_invalid` and a wrong operator key), and leave out `device_auth_required` for a missing credential and `device_secret_revoked`; (b) do not apply the 429 short-circuit to a request whose `X-Device-Secret` verifies, i.e. check credentials first and refuse only failing requests, which costs a DB lookup but cannot lock out a valid device; (c) key the bucket on (IP, claimed device id) plus a much higher IP-wide ceiling.

### S16E-3: Low. The boot check accepts a certificate path that exists but contains no usable certificate
- File: match_tracks/__init__.py:47-53; match_tracks/attest.py:118-142 (`_load_pinned_roots` skips unreadable files and non-`.pem/.crt/.cer` names)
- Scenario: `ATTEST_APPLE_ROOT_CERTS_PATH` points to an empty directory, a mount that has not been populated, or a file with a different extension or a corrupt PEM. Boot passes `os.path.exists`, and then every `POST /devices/<id>/secret` fails with `no_pinned_roots_configured` (403). Under the runbook's hard cut, no new install can register, so the whole app is down, and nothing surfaces it at deploy time. The same applies to `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` if its loader behaves the same way.
- Fix: in the prod guard, load the roots with the same loaders and refuse to boot when either list is empty.

## Checked, no finding
- `ENTITLEMENT_ALLOW_UNVERIFIED` is now read only through `entitlement_unverified_allowed()`, which is hard-off under ENV=prod. In dev, both unverified modes default to off, and `dev-server.sh` opts in explicitly. Test config is unchanged.
- Prod boot refusal only runs when `env == "prod"`, so it does not affect test or dev. `ATTEST_APP_ID`, `APPLE_APP_ID_PREFIX`, `APP_STORE_URL` and the cert paths come from env or the instance config, and the guard runs after `from_pyfile`.
- `bundleId` required on transactions and `data.bundleId` required on notifications, including TEST: this matches Apple's `data` object, which carries `bundleId` and is present for all in-app-purchase notification types. The exceptions are RENEWAL_EXTENSION/SUMMARY (uses `summary`), EXTERNAL_PURCHASE_TOKEN, and RESCIND_CONSENT (uses `appData`). Those three were already answered with 400 `wrong_bundle` before this branch, since `data` is empty and the type is not TEST, so nothing new is broken. The envelope and the renewal info correctly pass `require_bundle_id=False`.
- `FailureLimitedTokenAuth.login_required` handles both the `@auth.login_required` and `@auth.login_required(...)` forms. The 429 check runs before the key check, and successful requests spend nothing.
- Multi-worker: buckets are per process, so with `--workers=4` the effective budget is about 4× and a 429 is inconsistent between workers. The runbook documents this, and it does not make the S16E-1 and S16E-2 lockouts any easier (each worker locks out independently).
- `environment` in the entitlement JSON only adds fields.
