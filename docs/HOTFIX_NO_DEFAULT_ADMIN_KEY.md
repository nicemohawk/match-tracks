# Hotfix: retire the built-in `hi-bob` admin key (Ben deploys)

Branch `fix/claude_cli_hotfix-admin-key-only`, one code commit (a4f2984) on
deployed 30c7e11. With `ENV=prod` the app reads `API_TOKENS` (a JSON object of
key → label) from the environment and refuses to boot without it; the
hard-coded `hi-bob` admin key is gone from the code. Every key in `API_TOKENS`
is an admin key, exactly as `hi-bob` is today.

The second change once planned here, closing the device read routes, is split
out to `fix/claude_cli_hotfix-close-device-reads` because it removes a route
(see below).

## What this disables

Checked against the clients that talk to production today: the build-18
iOS app (MatchTracker `feature/claude_cli_build-18-baseline`, `Backend.swift`,
`UploadService.swift`, `MatchTrackerApp.swift`) and the 2019 app
(MatchTracker `master`, `APIRouter.swift`, `AppDelegate.swift`). Both send
`Authorization: APIKey <key>` on every request, where `<key>` is read at launch
from the CloudKit public database (record `default`, field `apiKey`) and cached
in the Keychain; if the CloudKit fetch fails they use the cached value. Today
that value is `hi-bob`.

**If the CloudKit key is updated in the same step (the sequence below):
nothing a legitimate client can do today stops or changes.** Every route keeps
its current behaviour; only the key that authenticates changes. During the
window where `API_TOKENS` holds both keys, old and new installs both work.

Things that do change:
- **Anyone holding `hi-bob` loses admin access** once the last `config:set`
  drops it. That is the purpose of the hotfix: today `hi-bob` is built into
  the code and is admin on every route.
- **An install that hasn't refetched the key** (offline, or CloudKit
  unreachable, at every launch since the change) keeps sending `hi-bob` and
  gets `401 Unauthorized Access` on every authenticated route until its next
  successful launch fetch. Its queued uploads retry and go through after that.
  This is why the sequence waits before dropping `hi-bob`.
- **The app needs `API_TOKENS` set to boot.** A deploy without it crash-loops
  (see the end of this file).

**If the CloudKit step is skipped** (or the new key is not what CloudKit
serves) and `hi-bob` is then dropped from `API_TOKENS`, every request from
every installed app gets `401` on every authenticated route: match and field
uploads, team join/leave, team stats, formation, live, events, annotations,
comments, consent, receipts, benchmarks and device deletion. Only
`GET /health` and the unauthenticated legacy reads keep working. Recovery: put
`hi-bob` back in `API_TOKENS` (`config:set`, restarts), then do the CloudKit
step.

**Release class: bug fix**, provided the CloudKit key and the transition
window are done as below. It fixes a security defect (a hard-coded admin key)
without removing anything a legitimate client does, and rolls back by
redeploying 30c7e11. It is still deployed only by Ben.

## Sequence

```
KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
ssh dokku@service.nicemohawk.com config:set --no-restart match-tracks API_TOKENS="{\"$KEY\":\"operator\",\"hi-bob\":\"legacy\"}"
git push dokku fix/claude_cli_hotfix-admin-key-only:refs/heads/main   # deploy; both keys work
# CloudKit dashboard → public DB → record "default" → field "apiKey" → set to $KEY;
# wait until every install has launched once (they fetch the key at launch)
ssh dokku@service.nicemohawk.com config:set match-tracks API_TOKENS="{\"$KEY\":\"operator\"}"   # drops hi-bob, restarts
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: APIKey hi-bob' -H 'Content-Type: application/json' -d '{}' http://match-tracks.service.nicemohawk.com/devices/   # expect 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: APIKey $KEY" -H 'Content-Type: application/json' -d '{}' http://match-tracks.service.nicemohawk.com/devices/   # expect 400 (authenticated)
```
The two `config:set` lines put the key on the ssh command line; run them from
a shell on the dokku host if that matters, and don't paste `$KEY` anywhere
else. If the app crash-loops after deploy, `dokku logs match-tracks` shows
`ENV=prod requires API_TOKENS`: run the first `config:set` again without
`--no-restart`.

## The split-out change: closing the device read routes

Branch `fix/claude_cli_hotfix-close-device-reads` (commit 4c700ba on top of
this one). It removes `GET /devices/` (which today lists every device's id,
sessions with GPS tracks, and fields to anyone, unauthenticated) and makes
`GET /devices/<uuid>/`, `/devices/<id>/sessions/` and `/devices/<id>/fields/`
require an API key and answer only to that device or an admin.

Neither app calls any of these: build 18 and the 2019 app only `POST` to
`/sessions` and `/fields`, and build 18's only device-level `GET`s are team
routes, comments and `/players/me/benchmark`. But they are routes that work on
production today, unauthenticated, for anyone. Under Ben's ruling that removing
or disabling something people can do today is not a bug fix, **this change is
a feature release** and needs his greenlight. It is kept separate so the key
hotfix can ship on its own.
