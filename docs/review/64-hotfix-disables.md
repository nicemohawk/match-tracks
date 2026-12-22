# Fact-check: PR #64 `docs/HOTFIX_NO_DEFAULT_ADMIN_KEY.md`

- Doc branch: `origin/docs/claude_cli_hotfix-what-this-disables` @ f6dc285 (doc text also on `origin/fix/claude_cli_hotfix-admin-key-only` @ e3284b0)
- Backend: prod 30c7e11; commit 1 a4f2984 (`origin/fix/claude_cli_hotfix-admin-key-only` tip is e3284b0 = a4f2984 + doc); commit 2 = 233aa05 (`origin/fix/claude_cli_hotfix-close-device-reads`)
- iOS: build 18 = `origin/feature/claude_cli_build-18-baseline` @ 5b0e3a0; 2019 app = `master` @ e5b6444
- Reviewer: Claude Sonnet 5.5, 2026-12-22. Read-only; no code was run.

## Verified
- 30c7e11 `auth.py:66`: `config.get('API_TOKENS', DEFAULT_API_TOKENS)` gives `hi-bob` an admin principal. ProductionConfig sets no `API_TOKENS`, so it is always the default. Every `@auth.login_required` route therefore accepts it as admin.
- a4f2984 changes only `auth.py` (default removed, `or {}`), `config.py` (`API_TOKENS` read from env under prod) and `__init__.py` (refuse to boot under prod without `API_TOKENS`). Any key in `API_TOKENS` is admin, and nothing else changes in prod.
- No `DEFAULT_API_TOKENS` or `hi-bob` references remain in non-test code on a4f2984.
- Commit 2 (233aa05) removes `GET /devices/` and adds `@auth.login_required` plus `actor_denial` to `GET /devices/<uuid>/`, `/sessions/` and `/fields/` (owner or admin).
- Unauthenticated routes in 30c7e11: `/`, `/index/`, `/health`, `GET /devices/`, `GET /devices/<uuid>/`, `GET /devices/<id>/sessions/`, `GET /devices/<id>/fields/` (`routes.py:144-253,425`). Every other route has `@auth.login_required`.
- Build 18 HTTP calls (`Backend.swift:318-419`):
  - POST `/devices/<id>/fields`, POST `/devices/<id>/sessions`
  - GET `/teams/<c>/stats`, `/teams/<c>/formation`, `/teams/<c>/live`, `/teams/<c>/events`
  - POST `/devices/<id>/teams`, DELETE `/devices/<id>/teams/<c>`
  - POST `/devices/<id>/receipt`, `/devices/<id>/live`, `/devices/<id>/consent`
  - DELETE `/devices/<id>`
  - GET and POST `/matches/<u>/comments`, POST `/matches/<u>/events/<e>/annotation`
  - GET `/players/me/benchmark`
  - It never calls `GET /devices/`, `/devices/<uuid>/`, `/devices/<id>/sessions/` or `/fields/`.
- The 2019 app (`APIRouter.swift`) only POSTs `/devices/<uuid>/fields` and `/sessions`.
- Key source: both apps read CloudKit public DB record `default`, field `apiKey`, and send `Authorization: APIKey <key>` on every request. Build 18 caches it in the Keychain (`UploadService.swift:50-66`, key `apiKey`). The 2019 app caches it via Locksmith (`AppDelegate.swift:39-65`). Both fall back to the cached value when the CloudKit fetch fails.
- There is no 401 handling or key refetch in either app. Build 18 only matches 401 and 403 in `TeamService.explain` / `isTurnedAway`, for display.
- `GET /devices/` in 30c7e11 dumps `DeviceSchema` for every device: `id`, `name`, `vendor_identifier`, `sessions` (uuid, track, recorded_at) and `fields`. This is unauthenticated, and returns 404 only when there are no devices.
- Both verification curls are right: `POST /devices/` with `{}` returns 400 (`routes.py:179`, falsy JSON) when authenticated, and 401 otherwise.

## Findings

**H-1 (medium) — `ssh ... config:set` JSON quoting will not survive the ssh and remote shell hop.**
- Claim: the Sequence runs `ssh dokku@service.nicemohawk.com config:set ... API_TOKENS="{\"$KEY\":\"operator\",\"hi-bob\":\"legacy\"}"`.
- Evidence: the local shell strips the inner quotes, and ssh sends the bare `{"k":"operator",...}` text to the remote command parser, which strips the double quotes again. That leaves `{k:operator,hi-bob:legacy}`, which is invalid JSON. The repo's own runbook says as much and works around it with `config:set --encoded` and base64 ("so no quoting has to survive ssh", `docs/DEPLOY_RUNBOOK.md` on master, ~lines 331-338). I could not run it against dokku.
- Consequence: `json.loads` raises at import, so the app crash-loops (at step 3 or step 5) instead of falling back.
- Correction: use the runbook's `--encoded` form, or run `dokku config:set` in a shell on the host. Add a check before deploy: `ssh dokku@... config:get match-tracks API_TOKENS | python3 -c 'import json,sys; json.load(sys.stdin)'`.

**H-2 (medium) — "rolls back by redeploying 30c7e11" is incomplete after the CloudKit step.**
- Claim: "rolls back by redeploying 30c7e11".
- Evidence: 30c7e11 never reads `API_TOKENS` from env (`config.py` has none) and only accepts `hi-bob`. Once CloudKit serves `$KEY`, clients send `$KEY`, and a 30c7e11 redeploy returns 401 to every authenticated request.
- Correction: rollback after the CloudKit step also means setting the CloudKit `apiKey` back to `hi-bob`, and installs refetch at next launch only (see H-3). A rollback is also not "free" for the bug-fix criterion "can be rolled back"; say so, or roll forward by re-adding `hi-bob` to `API_TOKENS` instead.

**H-3 (medium) — "Its queued uploads retry and go through after that" overstates both clients.**
- Build 18: `UploadQueue` holds an `APIClient` constructed once with a fixed `apiKey` (`UploadService.swift:77-81`, `Backend.swift:304-306`). The queue is created lazily by `makeQueueIfNeeded`, which `autoUpload`, `upload` and `flushQueue` can all call before `bootstrapAPIKey` finishes. If it is created with the old Keychain key, every flush in that process still sends the old key after CloudKit refreshes `apiKey`, until the process is killed and relaunched. Backoff is `60*2^n` s, capped at 6 h, with no give-up. The key is fetched only in `bootstrap()`, run from the root view's `.task` (`MatchTrackerApp.swift:36,137`), not on foreground. `TeamService` does read the Keychain per call, so it recovers sooner.
- 2019 app: there is no retry queue. `DataSource.post` just prints the error (`DataSource.swift:39-50`), so an upload sent with a stale key is lost until the user re-posts. The key is fetched once, in `didFinishLaunching`, and defaults to `"smarmy"` (`APIRouter.swift:25`) until the async fetch returns. If the CloudKit record exists but has no `apiKey`, there is no Keychain fallback.
- Correction: "wait until every install has launched once" should read "has been force-quit and relaunched". Say that only build 18 queues retries and only after a relaunch, and that 2019-app uploads made with the stale key are not retried. For the window before dropping `hi-bob`, treat any install that has not had a process relaunch as at risk.

**H-4 (low) — "benchmarks" is listed as an authenticated route that breaks, but it does not exist in 30c7e11.**
- Claim: the skipped-CloudKit list includes "benchmarks"; the last section says build 18 calls `/players/me/benchmark`.
- Evidence: `git grep -i benchmark 30c7e11 -- '*.py'` returns nothing. Build 18 calls `GET /players/me/benchmark` (`Backend.swift:378`), but production returns 404 with any key.
- Correction: drop "benchmarks" from the list of routes that go 401. Note that the route is not on production.

**H-5 (low) — wrong commit hash for the split-out change.**
- Claim: "commit 4c700ba on top of this one".
- Evidence: the branch `fix/claude_cli_hotfix-close-device-reads` has 233aa05 on top of e3284b0 (the doc commit), which is on top of a4f2984. There is no 4c700ba.
- Correction: say 233aa05.

**H-6 (low) — the "what breaks if CloudKit is skipped" list is incomplete.**
- Claim: the list ends at "device deletion", and "Only `GET /health` and the unauthenticated legacy reads keep working".
- Evidence: the list omits `GET /devices/<id>/teams` and `GET /devices/<id>/matches[/<uuid>]`. It also omits `GET /fields/nearby`, `/fields/seed-request`, `/fields/<id>/imagery`, `/teams` (POST), `/teams/<code>` (GET, PATCH, DELETE), `/claim`, `GET /devices/<id>/entitlements`, `POST` and `PUT /devices/`, and the 2019 app's `/devices/<id>/sessions` and `/fields` POSTs. Build 18 does not use most of these. Unauthenticated routes also include `/` and `/index/`.
- Correction: "every authenticated route" is accurate, but the enumerated list is not exhaustive. Reword it as "e.g." and add the 2019-app uploads. The 2019 app's endpoints are already covered by "match and field uploads".

**H-7 (low) — the `GET /devices/` description omits `name` and `vendor_identifier`.**
- Claim: "lists every device's id, sessions with GPS tracks, and fields".
- Evidence: `DeviceSchema` (`models.py:79-90`) also dumps `name` and `vendor_identifier`. The latter is the device UUID that serves as the identifier on every device route.
- Correction: add "name, vendor_identifier". This strengthens the case for closing the route.

**H-8 (low) — the doc contradicts the runbook on master about `hi-bob` in `API_TOKENS`.**
- Claim: the Sequence puts `"hi-bob":"legacy"` into `API_TOKENS`.
- Evidence: `DEPLOY_RUNBOOK.md` on master says "Never put `hi-bob` in `API_TOKENS` — that makes it an operator key", and requires keys of at least 32 characters. The hotfix has no length check, but `token_urlsafe(32)` is 43 characters, so that part is fine.
- Correction: add a line that putting `hi-bob` in `API_TOKENS` is deliberate and temporary, and that it is admin on every route for the whole window. The doc already says `hi-bob` is admin today, so this is only an explicit pointer.

**H-9 (low) — the curl verification uses `http://`; the apps and the runbook use `https://`.**
- Evidence: the runbook uses `https://match-tracks.service.nicemohawk.com`, and build 18 does too (`Backend.swift:291`). If dokku redirects http to https, curl without `-L` prints 301, not 401 or 400.
- Correction: use `https://` in both curls.

**Unverifiable from code:** "Today that value is `hi-bob`" (the CloudKit record content) can only be confirmed in the CloudKit dashboard.
