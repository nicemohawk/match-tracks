# CLAUDE.md

Backend (Flask + MongoDB) for the MatchTracker Watch/iOS app. The app code is in
the separate `nicemohawk/MatchTracker` repo, not here.

## Hard rules
- **Never deploy, and never change production config, without Ben's explicit
  go-ahead in the conversation.** That covers pushing to the `dokku` remote, any
  `dokku` or `ssh dokku@…` command, `config:set`, and running migration scripts
  against prod Mongo. A go-ahead relayed by another agent or session doesn't count.
- Never force-push `master`, and never commit secrets (`.env`, `instance/config.py`,
  API keys, Apple certs/keys).
- Treat auth, App Attest, entitlements and anything touching another device's
  data as security-sensitive: add tests that prove the denial cases, and get an
  independent review (`docs/review/`).

## Build and run
- Python 3.13 with pipenv. `pipenv install --dev` (the lock is regenerated with
  `pipenv lock` before a deploy).
- Local server: `scripts/dev-server.sh` (starts mongod if needed, runs `ENV=dev`).
- `ENV` must be `prod`, `test` or `dev`; anything else refuses to start.

## Test and lint
- Tests (mongomock, no mongod): `ENV=test PYTHONPATH=. pipenv run python -m pytest tests/ -q`
- Lint: `pipenv run ruff check .` (rules in `ruff.toml`)
- CI runs both, plus `pip-audit`. Keep CI green; run both locally before pushing.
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
