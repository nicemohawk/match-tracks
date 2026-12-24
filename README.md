# match-tracks

Flask + MongoDB backend for **MatchTracker**, an Apple Watch soccer tracker with
an iOS companion app. The apps live in the separate
[`nicemohawk/MatchTracker`](https://github.com/nicemohawk/MatchTracker) repo;
this repo is the backend only.

The backend stores uploaded match tracks, runs a crowd-sourced **community field
database**, and serves team features: rosters with captain/coach roles and
approved joins, leaderboards, a live view, formation, the moment timeline with
notes, content reporting and blocking, and Plus/Team subscriptions.

## Docs

| Doc | What it covers |
|---|---|
| [`docs/BACKEND_DEVICE_REGISTRATION.md`](docs/BACKEND_DEVICE_REGISTRATION.md) | **Client contract:** device registration (App Attest), auth headers, error codes, subscriptions and Team gating, joins |
| [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md) | Prod config keys, rollout order, deploy and verify steps |
| [`docs/CAPTAIN_APPROVED_JOINS.md`](docs/CAPTAIN_APPROVED_JOINS.md) | Join policy rules |
| [`docs/review/`](docs/review/) | Independent security/correctness reviews, one file per change |
| `docs/backend-v2-architecture.md`, `docs/BACKEND_UPGRADE_PROMPT_V3.md`, `docs/team-management-contract.md` | Historical design contracts (V2/V3); the client contract above supersedes them where they differ |

## Layout

- `match_tracks/__init__.py` — app setup: config by `ENV`, boot guard, request
  hooks, blueprint registration
- `match_tracks/auth.py` — `@device_auth_required` (app routes) and
  `@auth.login_required` (operator routes)
- `match_tracks/attest.py` — Apple App Attest verification
- `match_tracks/entitlements.py` — StoreKit receipts, Team gating, App Store
  Server Notifications
- One module per feature area: `routes.py` (legacy + matches + fields),
  `memberships.py`, `teams.py`, `team_admin.py`, `live.py`, `events.py`,
  `comments.py`, `formation.py`, `privacy.py`, `reports.py`, `blocks.py`,
  `seeding.py`
- `config.py` — all settings, most of them overridable from the environment
- `scripts/` — `dev-server.sh`, one-off migrations (`migrate_*.py`), seed jobs
- `tests/` — pytest suite against mongomock (no mongod needed); `tests/integration/` runs against a real MongoDB

## Auth in one paragraph

App requests authenticate with `X-Device-ID` (a UUID) plus `X-Device-Secret`.
The secret is issued once per device after Apple App Attest registration and is
sent with **no `Authorization` header**. Operator routes (`/reports`,
`/operator/teams/<code>`, secret revoke) take `Authorization: APIKey <key>` with a
key from `API_TOKENS`. Admin keys are rejected on app routes. The full contract
is in `docs/BACKEND_DEVICE_REGISTRATION.md`.

## Develop

Requirements: Python 3.13, `pipenv`, MongoDB (`brew install mongodb-community`).

```
scripts/dev-server.sh
```

The script creates `.venv` from `Pipfile.lock` on first run (`pipenv sync --dev`), starts `mongod` if
needed, prints the URL to put in the app's settings, and runs Flask with
`ENV=dev` on `127.0.0.1:8080`. `ENV=dev` on its own is strict (both unverified
modes below default **off**); the script opts in explicitly by exporting them,
so local testing works. For a physical device on the LAN, start it with
`FLASK_HOST=0.0.0.0`; the dev-mode bypasses below are then open to that network.
Through the script:

- skips Apple's attestation checks, so a simulator or Xcode build can register
  (`ATTEST_ALLOW_UNVERIFIED=1`, ignored under `ENV=prod`)
- turns on `DEVICE_SECRET_DUAL_ACCEPT`, so a build that sends `X-Device-ID` plus
  any `Authorization: APIKey …` still works before it registers
- accepts any `APIKey` as an operator key (`DEV_ACCEPT_ANY_API_KEY=1`,
  hard-disabled under `ENV=prod`)

Override any of the three by exporting it (e.g. `ATTEST_ALLOW_UNVERIFIED=0
scripts/dev-server.sh` to exercise real attestation).

`ENV` must be `prod`, `test` or `dev`; anything else is fatal at startup.

## Test and lint

```
ENV=test PYTHONPATH=. pipenv run python -m pytest tests/ -q
pipenv run ruff check .
```

The default run uses mongomock, which ignores unique/TTL indexes and cannot race.
`tests/integration/` covers those against a real MongoDB (index enforcement,
concurrent create/join, the deletion cascade, the entitlement migration). It is
skipped unless `MATCH_TRACKS_TEST_MONGO_URL` is set, and excluded from the default
run. Locally, with Docker:

```
docker run --rm -d --name match-tracks-mongo -p 27017:27017 mongo:8
ENV=test PYTHONPATH=. MATCH_TRACKS_TEST_MONGO_URL=mongodb://localhost:27017 \
  pipenv run python -m pytest tests/integration -q -m integration
docker stop match-tracks-mongo
```

Each session creates and drops its own `match_tracks_it_*` database, so the server
may be shared, but don't point it at one holding data you care about.

CI (`.github/workflows/ci.yml`) runs on every push and PR in four jobs: the
mongomock test suite, the real-MongoDB integration tests (a `mongo:8` service
container), `ruff check .` (rules in `ruff.toml`), and `pip-audit` over the resolved
dependencies. Dependabot opens weekly grouped update PRs.

## Branches and PRs

- Branch names follow `<type>/<agent>_<description>`. `<type>` is one of
  `feature`, `fix`, `refactor`, `docs`, `test`, `chore`. `<agent>` is e.g.
  `claude_cli`; use your own handle for human branches. Example:
  `fix/claude_cli_limiter-eviction`.
- Keep PRs reviewable (a few hundred changed lines where the change allows) and
  stack them bottom-up when one depends on another.
- Every PR needs green CI. Security-sensitive changes get an independent review
  recorded in `docs/review/`.
- `master` is the integration branch. Don't force-push it.

## Deploy

Production runs on [dokku](https://dokku.com/) (app `match-tracks`, deploy
branch `main`). **Deploys and any change to production config are made by Ben
only.** Follow `docs/DEPLOY_RUNBOOK.md`. In short: set the env config it lists
(`API_TOKENS`, `ATTEST_APP_ID`, Apple root cert paths, `TRUSTED_PROXY_COUNT=1`,
`LEGACY_REGISTRATION_CLOSES_AT`,
…), push to the dokku remote's `main`, verify `/health`, then run any one-off
migration the runbook names. The committed `Pipfile.lock`, as tested and audited
by CI, is what ships: never run `pipenv lock` at deploy time. Dependency changes
come through a PR that commits the updated `Pipfile` and `Pipfile.lock` together
(CI fails if they disagree).

MongoDB is schemaless, so collections appear on first write. Data migrations
that change existing documents ship as scripts in `scripts/`, run once by hand.
