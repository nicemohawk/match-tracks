# Review: chore/claude_cli_s13-readme-lint vs feature/claude_cli_s12b-purchase-binding, head 39250e6d140b68e5303973adebbfa3b02d20440a, reviewer claude-opus-5-5, 2026-12-21

Scope: README rewrite, dev-server script, ruff F401, regenerated Pipfile.lock, CI `pipenv sync` + pip-audit.
Verification:
- Recomputed the Pipfile hash with pipenv's algorithm: it matches `Pipfile.lock` `_meta.hash` (`e834f824…`), so the lock is in sync with the Pipfile.
- The lock pins flask 3.1.3, werkzeug 3.1.9, pymongo 4.20.3, mongoengine 0.29.3, cryptography 51.0.1, gunicorn 27.0.1, plus dev pytest, mongomock and ruff 0.17.8.
- Suite: 530 passed. `ruff check .` is clean with F401.
- The removed imports (`Team` and `effective_device_id` in events.py, and those in the tests) are unused. F821 would have caught them otherwise.

## S13-1 (medium): CI cannot catch a Pipfile change that was not re-locked, which is the failure the runbook used to warn about
- Where: `.github/workflows/ci.yml:27` (`pipenv sync --dev`) and the audit job (`pipenv requirements --dev`).
- Scenario: a PR edits `Pipfile` (adds a package) without running `pipenv lock`. `pipenv sync` and `pipenv requirements` read only the lock and do not compare `_meta.hash` with the Pipfile, so test, lint and audit all pass. The dokku buildpack runs `pipenv install --deploy`, which aborts on the stale lock, so the deploy fails. If the new package is imported, the app also fails at import in prod even though CI tested without it, because the tests ran against the lock only.
- Fix: in the test job, use `pipenv install --deploy --dev` (installs from the lock and fails if it is stale), or add a `pipenv verify` step before `sync`.

## S13-2 (medium): the README deploy steps say to regenerate the lock at deploy time
- Where: `README.md:99` ("regenerate `Pipfile.lock` with `pipenv lock`, push to the dokku remote's `main`").
- Scenario: whoever deploys follows the README. They re-resolve every dependency to whatever is newest that day and push that to production. This set of versions was never tested or audited by CI. It also contradicts `docs/DEPLOY_RUNBOOK.md` §2 on the same branch, which says the lock is committed and CI installs and audits it.
- Fix: drop the `pipenv lock` step from the deploy section. Say the committed lock is what ships, and that lock changes go through a PR.

## S13-3 (low): dev-server.sh can rewrite the lock
- Where: `scripts/dev-server.sh:52` (`PIPENV_VENV_IN_PROJECT=1 pipenv install --dev`).
- Scenario: when the Pipfile is ahead of the lock, `pipenv install` re-locks and rewrites `Pipfile.lock` in the working tree. A developer can then commit an unreviewed lock churn without noticing.
- Fix: use `pipenv sync --dev` (or `install --deploy --dev`).

## S13-4 (low): the lint job runs an unpinned ruff
- Where: `.github/workflows/ci.yml:43` (`pip install --upgrade pip ruff`).
- Scenario: a new ruff release changes F401 behaviour or adds a fix, and CI goes red on a PR that did not touch the code. Local `pipenv run ruff` (0.17.8) and CI also disagree.
- Fix: install from the lock (`pipenv sync --dev && pipenv run ruff check .`), or pin `ruff==0.17.8`.

## S13-5 (low): the dev server is reachable on the LAN with every auth bypass on
- Where: `scripts/dev-server.sh:86`, which turns on `DEVICE_SECRET_DUAL_ACCEPT`, while `config.py` DevelopmentConfig now defaults `ATTEST_ALLOW_UNVERIFIED=1`. Flask binds to 0.0.0.0, and `DEV_ACCEPT_ANY_API_KEY` was already on.
- Scenario: on shared Wi-Fi, anyone who can reach `:8080` gets an admin principal with any `APIKey`, and can register or act as any device. This affects only the developer's local DB, and the production guards (`ENV=prod`) are intact, so the impact is limited to local data.
- Fix: bind to 127.0.0.1 by default and use LAN only with an opt-in flag, or print a warning. Accepted risk if this is intentional.
