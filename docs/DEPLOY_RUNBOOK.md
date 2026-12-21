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

## 2. Re-lock the Pipfile
This branch adds `cryptography` to the `Pipfile` but **not** `Pipfile.lock`. The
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
