# CLAUDE.md

Backend (Flask + MongoDB) for the MatchTracker Watch/iOS app. The app code is in
the separate `nicemohawk/MatchTracker` repo, not here.

## Hard rules
- **Never deploy, and never change production config, without Ben's explicit
  go-ahead in the conversation.** That covers pushing to the `dokku` remote, any
  `dokku` or `ssh dokku@…` command, `config:set`, and running migration scripts
  against prod Mongo. A go-ahead relayed by another agent or session doesn't count.
- Never force-push `master`, and never commit secrets (`.env`, `instance/config.py`,
  API keys, Apple private keys). Apple's public root certificates in `certs/` are
  pinned on purpose; changing one needs its fingerprint updated in
  `tests/test_pinned_apple_roots.py` and the runbook.
- Treat auth, App Attest, entitlements and anything touching another device's
  data as security-sensitive: add tests that prove the denial cases, and get an
  independent review (`docs/review/`).

## Build and run
- Python 3.13 with pipenv. `pipenv sync --dev` installs from the committed
  `Pipfile.lock`; dependency changes update the lock in the same PR (CI runs
  `pipenv verify`). Never run `pipenv lock` at deploy time.
- Local server: `scripts/dev-server.sh` (starts mongod if needed, runs `ENV=dev`).
- `ENV` must be `prod`, `test` or `dev`; anything else refuses to start.

## Test and lint
- Tests (mongomock, no mongod): `ENV=test PYTHONPATH=. pipenv run python -m pytest tests/ -q`
- Lint: `pipenv run ruff check .` (rules in `ruff.toml`)
- Never quote an app key, even a retired one, in a doc, review file or PR: say
  "the old shared key" or "the seed-script default". CI's lint job runs
  `scripts/check_retired_keys.py`, which covers files but not PR text.
- Real-MongoDB tests in `tests/integration/` are deselected by default; CI's
  `integration` job runs them against a `mongo:8` service. mongomock accepts
  index specs that MongoDB rejects, so index or TTL changes need that job green.
- CI runs tests, lint, `pip-audit` and the integration job. Keep CI green; run
  tests and lint locally before pushing.
- Test clients: the default `client` fixture auto-injects the acting device's
  `X-Device-ID`/`X-Device-Secret`. Use `bare_client` for any "no credentials"
  or "wrong credentials" test, or the test proves nothing.

## Conventions
- Branches: `<type>/<agent>_<description>`. `<type>` is one of feature, fix,
  refactor, docs, test, chore; the agent is e.g. `claude_cli`. Lowercase, hyphenated.
- Slim diffs, follow existing patterns, descriptive names (no abbreviations).
- App routes use `@device_auth_required`; operator routes use
  `@auth.login_required` with an `API_TOKENS` key. Admin keys must not work on
  app routes.
- Client-visible contract changes go in `docs/BACKEND_DEVICE_REGISTRATION.md`.
  New config keys go in `docs/DEPLOY_RUNBOOK.md`.
- Mongo is schemaless. Changes to existing documents ship as a script in
  `scripts/` and are run by hand, by Ben, in prod.
