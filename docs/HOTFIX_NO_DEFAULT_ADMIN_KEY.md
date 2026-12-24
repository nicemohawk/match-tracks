# Hotfix: retire the built-in `hi-bob` admin key (Ben deploys)

Branch `fix/claude_cli_hotfix-admin-key-only`: one code commit (a4f2984) on
deployed 30c7e11, plus this note. With `ENV=prod` the app reads `API_TOKENS`
(a JSON object of key → label) from the environment and refuses to boot
without it; the hard-coded `hi-bob` admin key is gone from the code. Every key
in `API_TOKENS` is an admin key, exactly as `hi-bob` is today.

The second change once planned here, closing the device read routes, is split
out to `fix/claude_cli_hotfix-close-device-reads` (commit 233aa05) because it
removes a route; see the end of this note.

## What this disables

Checked against the clients that talk to production today: the build-18 iOS
app (MatchTracker `feature/claude_cli_build-18-baseline`: `Backend.swift`,
`UploadService.swift`, `TeamService.swift`, `MatchTrackerApp.swift`) and the
2019 app (MatchTracker `master`: `APIRouter.swift`, `AppDelegate.swift`). Both
send `Authorization: APIKey <key>` on every request. They read `<key>` only at
launch, from the CloudKit public database (record `default`, field `apiKey`),
and cache it in the Keychain; if the fetch fails they use the cached value.
Neither app fetches the key again while it runs, and build 18 misreads a 401 (see
"Tell testers" below). Today CloudKit is expected to
serve `hi-bob` (check this in the CloudKit dashboard before starting; the code
can't show it).

**If the CloudKit key is updated in the same step and every install is
relaunched before `hi-bob` is dropped (the sequence below): nothing a
legitimate client can do today stops or changes.** Every route keeps its
current behaviour; only the key that authenticates changes. While
`API_TOKENS` holds both keys, old and new installs both work.

What does change:
- **Anyone holding `hi-bob` loses admin access** once the last step drops it.
  That is the purpose of the hotfix: today `hi-bob` is in the code and is
  admin on every authenticated route.
- **An install still running with the old key** gets `401` on every
  authenticated route once `hi-bob` is dropped, until it is force-quit and
  relaunched with CloudKit reachable. In build 18, a running process keeps
  the key it launched with (its upload queue holds a client built with that
  key), so "relaunched" means force-quit and reopened, not brought back from
  the background. One restart isn't always enough (see "Tell testers" below).
  Build 18's queued uploads persist on disk and go through after that. The 2019
  app has no upload queue: anything it sends with a stale key is lost.
- **The app needs `API_TOKENS` set to boot.** A deploy without it crash-loops
  (see the end of the sequence).

**If the CloudKit step is skipped** (or CloudKit doesn't serve the new key) and
`hi-bob` is then dropped from `API_TOKENS`, every request from every installed
app gets `401` on every authenticated route: in build 18, match and field
uploads, team join and leave, team stats, formation, live, events,
annotations, comments, consent, receipts and device deletion. Other
authenticated routes (`/devices/<id>/teams`, `/matches`, `fields/nearby`,
seeding, team management, entitlements, `POST`/`PUT /devices/`) fail the same
way for any client. Only `/`, `/index/`, `GET /health` and the
unauthenticated device reads keep working. Recovery: put `hi-bob` back in
`API_TOKENS` (`config:set`, which restarts), then do the CloudKit step.

**Rollback** to 30c7e11 is not a plain redeploy once CloudKit has the new key:
30c7e11 ignores `API_TOKENS` and accepts only `hi-bob`. Set the CloudKit
`apiKey` back to `hi-bob` first, then redeploy 30c7e11; installs that already
fetched the new key get 401 until they restart, with or without the extra commit
below. Send the testers the message below again, for the same two restarts.

**Release class: bug fix**, provided the CloudKit key, the relaunch window and
the rollback order are done as written. It fixes a security defect (a
hard-coded admin key) without removing anything a legitimate client does. It
is still deployed only by Ben.

## Tell testers before dropping the old key

A phone still using the old key gets `401`. Build 18 takes that to mean the
player was removed from the team: the Team tab says they can't see the team and
suggests leaving it, and its saved season is cleared. Nothing was removed on the
server. But a player who follows the advice does leave: the phone deletes that
team's waiting uploads and sends the leave once it has the new key. The matches
stay on the phone and joining again works, but those uploads aren't sent again by
themselves.

So message every tester before the last step: **force-quit the app**, open it,
leave it open for a minute, force-quit it again and open it again. And if the Team
tab says you can't see your team, don't leave the team; do the same steps again.
It takes two fresh starts, because uploads can keep the old key until the second
one. Waiting uploads are kept and tried again when the app is opened, but a failed
one can wait up to 6 hours first.

**Optional extra commit:** `fix/claude_cli_hotfix-426-for-old-key` is this hotfix
plus one commit that answers a key that isn't accepted with `426` instead of
`401`. Build 18 then says the team service isn't answering, keeps the saved
season and its uploads, and tries again later. To use it, push that branch
instead of this one in the sequence, and expect `426` where it says `401` for the
old key. The 2019 app treats both alike.

**How long to accept both keys** is the owner's choice. A longer overlap gives
testers more time to restart the app; a shorter one retires the old key sooner.
Suggested: 48 hours with the extra commit, 7 days without it.

## Which CloudKit record the installed app reads

CloudKit has two separate databases, Development and Production, and an app reads
only one. Build 18 was installed from Xcode and doesn't name one, so it most
likely reads **Development**. A change made only in Production would then reach no
phone.

- Look at the record in the public database of **both** environments. Change it in
  the one the installed build uses: Development is expected; both if unsure.
- While both keys are accepted, a working app doesn't show which key it uses. The
  only proof is dropping the old key. So restart your own phone as described
  above, drop the old key, and check that the Team tab loads and an upload goes
  through. If not, put both keys back at once (`config:set` with `$BOTH`) and look
  at the record again. Do this with the extra commit deployed: without it, a phone
  that still has the old key clears its saved season.
- Once build 18 is retired, delete the record from both environments.

## Check the server first (read-only)

Do both checks before the sequence, from a shell on the dokku host (the quoting
doesn't survive `ssh dokku@…`). They are written to print verdicts and setting
names, not keys; still, don't paste their output anywhere public. They apply
equally to the later full deploy of `master`.

1. **`ENV` is exactly `prod`**, lower case, no spaces:
   ```
   [ "$(dokku config:get match-tracks ENV)" = "prod" ] && echo "ENV ok" || echo "STOP: ENV is not exactly prod"
   ```
   The production settings and their safeguards apply only for that exact
   value. If it says STOP, set it (`dokku config:set match-tracks ENV=prod`,
   which restarts the app on the production settings) and check that the app
   still answers `/health` and that installs still sync, before anything else.
2. **Whether an `instance/config.py` exists, and which settings it names.** The
   app loads that file after the environment, so any setting in it wins. If it
   sets `API_TOKENS`, the `API_TOKENS` environment variable below has no
   effect, in this hotfix and on `master`. The file is not in the repo; it can
   only have been put on the server. This lists its plain `NAME =` settings and
   counts the lines that mention `API_TOKENS` in any form:
   ```
   dokku enter match-tracks web sh -c 'f=/app/instance/config.py; if [ -f "$f" ]; then grep -oE "^[A-Z][A-Z0-9_]* *=" "$f" | sort -u; echo "API_TOKENS lines: $(grep -c API_TOKENS "$f")"; else echo "no instance/config.py"; fi'
   dokku storage:report match-tracks   # is /app/instance a mount that survives a deploy?
   ```
   If `dokku enter` rejects the one-liner, run `dokku enter match-tracks web`
   and type the part between the single quotes there.
   - `no instance/config.py`: go on.
   - `API_TOKENS lines` above 0: remove that setting from the file on the host
     before the sequence, so the environment variable takes effect. If the file
     isn't on a mount, a deploy drops it with the old container.
   - It names `DEVICE_API_KEYS`, or anything else: stop and check what it is
     for. This hotfix doesn't change it.

## Sequence

Run these from a shell on the dokku host (`dokku …`) so the key stays off ssh
command lines; over ssh, use `--encoded` exactly as shown, because plain
`API_TOKENS="{…}"` quoting doesn't survive the ssh hop. Putting `hi-bob` into
`API_TOKENS` is deliberate and temporary here: it keeps current installs
working until they have the new key. (The launch-stack runbook's "never put
`hi-bob` in `API_TOKENS`" is about the later full deploy, after this hotfix.)

```
read -rs KEY < <(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
BOTH=$(printf '{"%s":"operator","hi-bob":"legacy"}' "$KEY" | base64 | tr -d '\n')
ONLY=$(printf '{"%s":"operator"}' "$KEY" | base64 | tr -d '\n')
ssh dokku@service.nicemohawk.com config:set --encoded --no-restart match-tracks API_TOKENS="$BOTH"
git push dokku fix/claude_cli_hotfix-admin-key-only:refs/heads/main   # deploy; both keys work
# CloudKit dashboard → the right environment (above) → public DB → record "default" → field "apiKey" → set to $KEY.
# Message the testers (above) and wait until every install has been restarted as described there.
# Keep this shell open: $BOTH puts the old key back if your own phone fails the check above.
ssh dokku@service.nicemohawk.com config:set --encoded match-tracks API_TOKENS="$ONLY"   # drops hi-bob, restarts
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: APIKey hi-bob' -H 'Content-Type: application/json' -d '{}' https://match-tracks.service.nicemohawk.com/devices/   # expect 401
printf 'Authorization: APIKey %s\n' "$KEY" > /tmp/hotfix-auth && chmod 600 /tmp/hotfix-auth
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H @/tmp/hotfix-auth -H 'Content-Type: application/json' -d '{}' https://match-tracks.service.nicemohawk.com/devices/   # expect 400 (authenticated)
rm /tmp/hotfix-auth
```
Check that `dokku config:help` lists `--encoded` before starting. If the app
crash-loops after deploy, `dokku logs match-tracks` shows
`ENV=prod requires API_TOKENS`: run the first `config:set` again without
`--no-restart`.

## The split-out change: closing the device read routes

Branch `fix/claude_cli_hotfix-close-device-reads` (commit 233aa05 on top of
this one). It removes `GET /devices/`, which today returns every device's
`vendor_identifier`, `name`, sessions (with GPS tracks) and fields to anyone,
unauthenticated. It also makes `GET /devices/<uuid>/`,
`/devices/<id>/sessions/` and `/devices/<id>/fields/` require an API key and
answer only to that device or an admin.

Neither app calls any of these: both only `POST` to `/sessions` and `/fields`,
and build 18's `GET`s are team routes, comments and
`/players/me/benchmark` (which 30c7e11 doesn't have). But they are routes that
work on production today, unauthenticated, for anyone. Under Ben's ruling
that removing or disabling something people can do today is not a bug fix,
**this change is a feature release** and needs his greenlight. It is kept
separate so the key hotfix can ship on its own.
