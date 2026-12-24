# Deploy runbook — backend launch stack

Covers the stacked local branches up to `feature/claude_cli_ugc-export-observability`.
The backend **fails closed**: under `ENV=prod` it refuses to boot unless
`API_TOKENS`, `MONGO_URL`, `ATTEST_APP_ID`, `ATTEST_APPLE_ROOT_CERTS_PATH`,
`ENTITLEMENT_APPLE_ROOT_CERTS_PATH`, `APPLE_APP_ID_PREFIX`, `APP_STORE_URL`
and `LEGACY_REGISTRATION_CLOSES_AT` are set (and both cert paths load at least one certificate) and `TRUSTED_PROXY_COUNT` is at least 1, and the built-in `hi-bob` admin default is
gone. Do the steps below **before** deploying, or the app will crash-loop on
boot. Nothing here has been applied to prod — these are for Ben.

**Precondition: TLS on the backend host.** Device secrets, operator keys and
StoreKit receipts travel in request headers/bodies, and Apple only delivers App
Store Server Notifications to `https://`. Do not deploy (or point a build at the
backend) until the host terminates TLS; every verify step below uses `https://`.

**Precondition: the app no longer sends an API key.** An app route answers `426`
to a request with an API key and no device secret, so the 1.0 build must be made
from an app `master` that contains
`61f8afcefc0d040b6685643410cfdba00304e276` (key removed, every request tested, and
a CI rule that keeps it out).

## Pre-deploy data steps (one maintenance window, web scaled to zero)
These run against prod Mongo **before** the new build serves traffic; the new
code creates unique indexes on first use and would fail on existing duplicates.

The running build (PR #14, `30c7e11`) must not serve traffic once any step has
run. Its mongoengine models are strict and don't declare the fields these steps
write (e.g. `Entitlement.kind`/`status`/`source`/`team_code`,
`Team.current_code`/`join_policy`, `DeviceTeamMembership.member_id`/`role`), so
it raises `FieldDoesNotExist` on every migrated row it reads.

**Where the steps run.** On the dokku host, in one-off containers of the **new**
image (`dokku run`), which carry the app's config and so pass the `ENV=prod`
boot checks. The PR #14 image doesn't contain the scripts, and a run from a
checkout elsewhere would need every boot setting in the local shell plus
network access to prod Mongo. So the push comes first, with web scaled to zero,
which builds the new image without serving it. The Mongo steps run in a
"prod shell" (below). `dokku <command>` below is
`ssh dokku@service.nicemohawk.com <command>` from your machine, and `FILE` is
`match-tracks-pre-deploy-<YYYYMMDD-HHMM>.gz`.

**Secrets stay off command lines.** `MONGO_URL` carries the database password
and `API_TOKENS` the operator key. Never put either in a command's arguments
(they show in `ps`, shell history and, over ssh, the command dokku receives)
and never print the app's config (`config:show`, `config:get MONGO_URL`).
Which commands you use depends on the plugin check below:
- **Mongo plugin** (`<service>` is the service `mongo:app-links` names):
  - prod shell: `ssh -t dokku@service.nicemohawk.com mongo:connect <service>`;
  - backup: `dokku mongo:export <service> > FILE` (streams to your machine).
- **No plugin.** On a machine that can reach the database (normally the dokku
  host, with mongosh and MongoDB Database Tools 100.x installed), write the
  URL to files only you can read, without it passing through the screen or
  any command's arguments:
  ```
  (umask 077; ssh dokku@service.nicemohawk.com config:get match-tracks MONGO_URL > ~/.match-tracks-mongo-url)
  (umask 077; { printf 'uri: "'; tr -d '\n' < ~/.match-tracks-mongo-url; printf '"\n'; } > ~/.match-tracks-mongo-tools.yaml)
  ```
  - prod shell (uses the URL's database, else `matchdb`, as the app does):
    ```
    mongosh --nodb --shell --eval 'const url = require("fs").readFileSync(require("os").homedir() + "/.match-tracks-mongo-url", "utf8").trim(); db = connect(url); if (!/^mongodb(\+srv)?:\/\/[^\/?]+\/[^\/?]+/.test(url)) db = db.getSiblingDB("matchdb"); print("database: " + db.getName())'
    ```
  - backup, scoped to the app's database `<DB>` (the name the prod shell
    prints; without `--db`, a URL with no database path dumps every database
    on the server):
    `mongodump --config="$HOME/.match-tracks-mongo-tools.yaml" --db=<DB> --gzip --archive=FILE`
    (`--config` reads the `uri` from the file).
  - Remove both files once the backup is no longer needed (after section 4's
    checks pass, or after a rollback); for a later rollback, write them again
    the same way.

**Check every prod shell's database.** The app uses the database named in
`MONGO_URL`'s path, or `matchdb` (`MONGODB_DB` in `config.py`) when the URL has
none; a bare `connect()` would land on `test`, where every count is empty.
`db.getName()` must print that name (with the plugin, the URL always names it)
and `db.getCollectionNames()` must include `teams`, `players` and `matches`.

**COUNTS** (used below) prints every collection's document count; run it in a
shell connected to the database you want to count:
```
db.getCollectionNames().filter(c => !c.startsWith("system.")).sort().forEach(c => print(c + " " + db[c].countDocuments({})))
```

**Read-only checks before the window** (they change nothing):
- `dokku nginx:show-config match-tracks | grep -i forwarded`: dokku's nginx
  sets `X-Forwarded-For` itself, so it is the one proxy in front of gunicorn
  and `TRUSTED_PROXY_COUNT=1` is right. DNS shows no CDN in front of it:
  `dig +short match-tracks.service.nicemohawk.com` gives a single A record, the
  Linode host. If either shows another hop, stop and fix the count first.
- `dokku plugin:list | grep -i mongo`, then (if it is installed)
  `dokku mongo:app-links match-tracks`: if that names a service, use the
  plugin commands above; otherwise the no-plugin ones. Neither prints the URL.
  Check for Ben: `dokku mongo:help` lists `app-links`, `connect`, `export`
  and `import` on the installed plugin version.

The window, in order:

1. **Before the window:** apply the section 1 config (section 1 gives the
   commands, with `--no-restart`). The running PR #14 build doesn't read the new
   keys. Check the closing date first, in a checkout of the build to deploy:
   `ENV=dev LEGACY_REGISTRATION_CLOSES_AT=<the date> python -m match_tracks.check_registration_date`.
   Also check there that the operator captain route exists:
   `grep -rn "/operator/teams/<code>/captain" match_tracks`. **If it prints
   nothing, stop:** a wrong captain could not be corrected after the deploy.
2. **Stop serving:** `dokku ps:scale match-tracks web=0`. This stops the PR #14
   containers, and later deploys start no web container while the scale is 0.
3. **Back up the database** (after the scale-down, so nothing writes after the
   dump) with the backup command above; keep FILE until the new build is
   verified. Then run COUNTS in a prod shell and save its output as
   `prod-counts-<YYYYMMDD-HHMM>.txt`, and note `db.getName()` (`<DB>`) and
   `db.version()`.
4. **Prove the backup restores, before any data step.** On your machine, with
   Docker, mongosh and the Database Tools:
   ```
   test -s FILE && gzip -t FILE && ls -l FILE
   grep -cE '^(teams|players|matches) [1-9]' prod-counts-<YYYYMMDD-HHMM>.txt   # must print 3
   docker run --rm -d --name mt-restore-check -p 127.0.0.1:27018:27017 mongo:<db.version() major.minor>
   mongorestore --uri="mongodb://127.0.0.1:27018" --gzip --archive=FILE
   mongosh "mongodb://127.0.0.1:27018/<DB>" --quiet --eval '<COUNTS>' > restored-counts.txt
   diff prod-counts-<YYYYMMDD-HHMM>.txt restored-counts.txt && echo backup restores
   docker rm -f mt-restore-check
   ```
   (The scratch database is local and holds no secret, so its URL may be an
   argument.) It passes only if the `grep` prints 3 (prod has teams, players
   and matches, so the counts came from the app's database and are not two
   empty files) and `diff` prints nothing. Stop here, with web still at 0 and
   nothing migrated, if FILE is empty, `gzip -t` fails, the `grep` prints
   less than 3, `mongorestore` reports an error or `diff` prints anything.
   If prod really has no teams or no players (no team-tagging build ever used
   it), confirm that against `db.getName()` before going on. Check for Ben:
   that `mongo:export` writes a gzipped
   `mongodump --archive` (the restore above fails clearly if not).
5. **Build the new image without serving:** from a checkout of `master`,
   `git push dokku master:main` (section 4). With web at 0 it builds and
   releases but starts nothing. Check the closing date in the app's new
   configuration:
   `dokku run match-tracks python -m match_tracks.check_registration_date`.
   Fix the date before going on if it exits with `STOP`: the server starts with
   any date, but one in the past refuses every pre-1.0 device.
6. **Run data steps 1–7 below**, the Python ones with `dokku run`, each after
   its preview.
7. **Serve:** `dokku ps:scale match-tracks web=1`, then run section 4's checks.

**Rollback:** once any step has run, rolling back to PR #14 (`30c7e11`) fails on
the migrated rows (strict models, above). Roll back in this order:
1. `dokku ps:scale match-tracks web=0`.
2. **Empty the database.** A restore replaces only the collections in the
   backup (`mongorestore --drop` drops just those), so anything the new build
   created would otherwise survive into PR #14's database: its own collections
   (`device_secrets`, `join_requests`, …) and the rows and indexes of any PR #14
   collection that didn't exist at backup time (e.g. `entitlements` rows
   PR #14's strict model rejects). In a prod shell (check `db.getName()` first,
   as above), on both routes:
   ```
   db.getCollectionNames().filter(c => !c.startsWith("system.")).forEach(c => db[c].drop())
   ```
3. **Restore the backup** into the empty database:
   - no plugin:
     `mongorestore --config="$HOME/.match-tracks-mongo-tools.yaml" --nsInclude="<DB>.*" --gzip --archive=FILE`
     (only the app's database, which step 2 emptied; it must report no
     failed documents);
   - plugin: `dokku mongo:import <service> < FILE`. Whether `mongo:import`
     merges into or replaces existing collections is not checked (check for
     Ben: `dokku mongo:help import` or the plugin README); into an empty
     database it doesn't matter.
4. Run COUNTS in a prod shell; it must match `prod-counts-<YYYYMMDD-HHMM>.txt`
   exactly.
5. Deploy `30c7e11` and scale web back to 1. dokku's `main` is then ahead of
   `30c7e11`, so the deploy is a force-push of that branch on the **dokku**
   remote (never force-push GitHub `master`):
   ```
   git push -f dokku 30c7e11:refs/heads/main
   dokku ps:scale match-tracks web=1
   ```
Anything written after the window (new teams, joins, purchases) is lost by the
restore; App Store purchases come back when the app re-posts receipts.
**Devices that registered a device secret get `401` after a rollback:** PR #14
authenticates only `Authorization: APIKey` (its built-in `hi-bob`), which the
registering iOS build no longer sends. Their `device_secrets` rows are gone
too, so if the new build is deployed again they are refused until they
register again (check for iOS: that the app re-registers when its secret is
refused). PR #14 does not read the section 1 config, so that can stay, except
`LEGACY_REGISTRATION_CLOSES_AT`: set a new date before deploying the new build
again, or devices with data are refused once the old one has passed.

1. **Entitlements migration:** `dokku run match-tracks env PYTHONPATH=. python scripts/migrate_entitlements_v4.py`.
   It drops the old unique `(device_id, product_id)` index and backfills
   `kind`/`status`, so the new code never has to run against the old index.
   Re-runnable. **Preview first** in a prod shell and note both answers:
   ```
   db.entitlements.getIndexes().map(i => i.name)
   db.entitlements.countDocuments({original_transaction_id: {$exists: false}})
   ```
   The first lists `device_id_1_product_id_1` if the drop is still to do; the
   second is the most legacy rows it can backfill. The script must print at
   most that many backfilled, and afterwards the index is gone from the list.
2. **Grandfathered teams:** `dokku run match-tracks env PYTHONPATH=. python scripts/grant_legacy_team_complimentary.py`,
   only after step 1. It refuses to run (exit 1) while the old
   `device_id_1_product_id_1` index exists, which would otherwise fail its
   second team with E11000. Details under "Grandfathered teams" below. Re-runnable.
3. **`join_requests` dedupe and TTL:** run both steps of section 3a (dedupe on
   `(device_id, team_code)`, keeping the oldest request per pair, then the
   `collMod` to the 30-day TTL). First check, in a prod shell,
   `db.getCollectionNames().includes("join_requests")`. Skip this step only if
   it prints `false`. PR #14 creates no join requests, but a second attempt
   (after a build that does served, without the rollback's drop) finds the
   collection, and then the step is required.
4. **`device_secrets.attest_key_id` must be unique** (new sparse unique index: one
   attested key, one device id). First check
   `db.getCollectionNames().includes("device_secrets")`, and skip this step
   only if it prints `false` (as for step 3, a second attempt may find it).
   Otherwise clear explicit nulls, then confirm no key backs two device ids;
   the second command must print nothing:
   ```
   db.device_secrets.updateMany({attest_key_id:null},{$unset:{attest_key_id:""}})
   db.device_secrets.aggregate([{$match:{attest_key_id:{$type:"string"}}},{$group:{_id:"$attest_key_id",n:{$sum:1}}},{$match:{n:{$gt:1}}}])
   ```
   If it lists a key, delete the stale `device_secrets` rows in `mongosh` (the
   operator revoke route needs the app running, and it is stopped); the
   affected device re-registers. A device that has data can't register again
   after `LEGACY_REGISTRATION_CLOSES_AT`, so delete its row before that date.
   New rows store the key id canonically (standard-alphabet, padded base64 of
   the decoded bytes), so URL-safe or unpadded spellings of one key collide.
   iOS already sends that form, so existing rows need no rewrite; this should
   print nothing (any hit was written by the dev unverified path):
   ```
   db.device_secrets.find({attest_key_id:{$type:"string",$not:/^([A-Za-z0-9+\/]{4})*([A-Za-z0-9+\/]{2}==|[A-Za-z0-9+\/]{3}=)?$/}},{_id:1})
   ```
5. **V3 teams migration**, in exactly this sequence:
   1. **Dry run:** `dokku run match-tracks python -m match_tracks.migrate_v3 --dry-run`.
      It writes nothing (no documents and no indexes) and prints, per team,
      its existing rows (flagged when their `joined_at` values fall within
      seconds, as one `scripts/migrate_v2.py` run would leave them), each
      backfill candidate (a default-team player with no row: its tagged match
      count, first and last match, and how many other devices have rows on
      the team) with what will happen to it, the memberships it would create,
      the captain it would elect, owner hand-overs, the move to approval and
      the default teams it would clear (step (d) below, which only the backup
      undoes), then every team's captain after the run (elected or existing,
      with the player's name), the devices with no secret that will hold a
      captaincy, a team ownership or a subscription, the teams with a code
      that is not only capital letters and digits (by name and hash;
      `--find-team <hash>` shows the code), the totals and a `plan_hash`.
   2. **Review each team** against the roster you know. By default every
      candidate becomes a member: that is exactly the access PR #14 grants
      through its `Player.team_code` fallback, so it widens nothing. PR #14
      data can't tell a device that left (leave deleted the row and kept
      `Player.team_code`) from one that only uploaded with the shared key
      (no row either), so the evidence lines are for you to judge; the
      migration decides nothing from them. For each device that left, add
      `--exclude-device <device hash>`; for a team none of whose row-less
      players should come back, `--exclude-team-backfill <team hash>` (both
      repeatable). Their default team is cleared instead. An unknown hash
      is an error and nothing is written. If you exclude anything, run the
      dry run again with those flags and review its table and `plan_hash`.
      **Check the captain of every team** against the person you know runs it.
      Note the wrong ones and correct them after the deploy with
      `POST /operator/teams/<code>/captain`; if the build being deployed
      doesn't have that route (window item 1), stop. Before the first deploy no device
      has a secret, so the unregistered list names every captain, owner and
      payer; compare it with `GET /operator/legacy-devices` later (section 5).
      This output holds players' names: keep it on your terminal.
   3. **Real run** with the same flags and that hash:
      `dokku run match-tracks python -m match_tracks.migrate_v3 --confirm-plan <plan_hash> [the same flags]`.
      It recomputes the plan, prints the same table for the record and
      applies it only if the hash matches; otherwise it exits 2 and writes
      nothing (the data or the flags changed since the dry run: go back to
      1). The hash is keyed like the labels below, covers every planned
      write and the flags, and reveals no code. It leaves out what the run
      doesn't write: existing captains, players' names, unregistered devices, irregular codes.
   Teams are printed as `'<name>' [<hash>]` (the name as a Python string
   literal, so control characters in it show as escapes) and devices as
   `device <hash>`, never by code: `Team.code` is the primary key (the Mongo
   `_id`) and a legacy team's join code. `<hash>` is the first 8 hex digits
   of an HMAC-SHA-256 of the code or device id keyed with the app's
   `MONGO_URL` (it carries the database password, so the hash of a short
   legacy code can't be reversed without it; a URL with no password gives
   unkeyed hashes and a warning, and then the output must stay on your
   terminal). To find a team from its hash (this prints that team's code; do
   it only when you need it; it reads only):
   `dokku run match-tracks python -m match_tracks.migrate_v3 --find-team <hash>`.
   A backfilled row never outranks an active captain or an owner with a
   row, and a departed owner who is excluded loses the team to the captain.
   For the strictest cut, add `--skip-first-run-backfill` (excludes every
   candidate): those players get no
   membership, their default team is cleared, and they must join again through
   captain approval. A team whose members were all default-team players then
   has no captain to approve anyone: the run lists these under
   `legacy_teams_without_members`, and each needs an operator (or the default
   backfill) before anyone can rejoin it.
   It elects a captain where none is active: the owner if they have an active
   row, else the earliest `joined_at` (for backfilled rows, the first tagged
   match; ties by match uuid). It gives the captain each team whose owner has
   no active row (the owner left under PR #14, which kept the owner), or
   leaves it unowned if memberless, so the team can be claimed and its consent
   gate raised. It moves every legacy team (no `join_policy`: its code
   predates server-minted codes and may be guessable) to `approval`, recording
   its members then as the only devices that may claim it or captain it when
   it is memberless. Afterwards it clears every `Player.team_code` left
   without a membership row, since membership is now the row alone.
   It needs nothing from steps 1–4 and they need nothing from it
   (it writes only `teams`, `players` and `device_teams`, and reads `matches`; step 2 reads only
   team codes, and it creates or deletes no team). With web at 0 the
   order doesn't matter, so it comes after them, which keeps the existing step
   numbers that other sections cite. Re-runnable: if the window is interrupted
   and the old build serves traffic again, re-run it before web is scaled up,
   never after. Once the new build serves, an unmigrated legacy team reads as
   `open`, so strangers who join before a late re-run would be recorded as
   original members, and a captain's `PUT /join-policy` would make the
   migration skip the team. Until it runs, the new build
   already refuses claims on unowned teams and captaincy of memberless legacy
   teams to strangers. It is also required, not optional: until it runs,
   members linked only by `Player.team_code` get `403 not_a_member` and their
   uploads are stored untagged for good, and the default teams it clears can
   only be restored from the backup.
6. **Remove fields inferred from match tracks.** The new build never makes a
   field from a match; this removes the ones PR #14 did. It must not run while
   PR #14 can still serve, or uploads recreate them; inside the window that
   holds. Same sequence as step 5:
   1. **Dry run:** `dokku run match-tracks python -m match_tracks.migrate_track_fields --dry-run`.
      It writes nothing (no documents and no indexes) and prints one line per
      field it would remove or is unsure of (uuid, source, rounded size,
      observation, device, match and alias counts), one per walked field that
      `--restore-walked` would restore or remove (with or without the flag), one
      per other walked field that more than its one uploader can or may see,
      with the reason it is left as is, then the totals and a `plan_hash` over
      all of it. It never prints coordinates, device ids or names.
   2. **Review.** `remove` lines are fields no device uploaded an outline for:
      only match tracks built them, from one device (`inferred`) or several
      (`community`). They go, with their cached imagery, and matches linked to
      them keep everything but that link. `AMBIGUOUS, kept` lines stay unless
      you add `--include-field <uuid>` (repeatable). Most would be pitches
      found in satellite imagery that a track then confirmed: PR #14 replaced
      their rectangle with the track's, so nothing of the imagery result is
      left, but removing one lets a later seed job find the pitch again.
      With no imagery provider ever configured, expect none.
      **Use `--restore-walked` once you have read the dry run** (it is off by
      default). Tracks also added players' devices to walked fields, so the new
      build would show a walked outline to everyone because somebody played
      there (`walked_fields_restorable_and_shared_only_through_tracks`). For
      each `walked once` line the flag stores what the walk alone would have:
      the walker as only contributor, source `trained`, one observation,
      confidence 0.7 and the rectangle of the walked outline. Only the walker
      then sees the field until a second device uploads it; linked matches keep
      their link. It restores only where the data proves who uploaded the one
      outline: no alias stub, or one stub on a field that `Device.fields`
      (PR #14's copy of every uploaded field) and the match stored with it show
      a track created.
      **The flag also deletes**, which only the backup undoes: the `walked by a
      device that erased its data` fields, as erasure in the new build does,
      whether one outline or several were uploaded. A field qualifies when no
      device that uploaded an outline, or may have, is still a contributor or
      still has its device record; its matches are unlinked. Every other field
      with several outlines, imagery pitches and fields without proof are
      listed as `left as is` with the reason and don't change; devices that only
      played there can still see those. `shared by design` means two or more
      contributors really uploaded the field.
      After adding any flag, run the dry run again and review its table and
      `plan_hash`.
   3. **Real run** with the same flags and that hash:
      `dokku run match-tracks python -m match_tracks.migrate_track_fields --confirm-plan <plan_hash> [the same flags]`.
      It recomputes the plan, prints the same table and applies it only if the
      hash matches; otherwise it exits 2 and writes nothing (go back to 1).
      If it is interrupted, go back to 1 with the same flags; it finds what is
      left (drop `--include-field` for a field that is already gone).
   It writes only `community_fields` and `matches.field_uuid`, reads `device`,
   needs nothing from steps 1–5 and is needed by none of them. Only the backup
   restores what it removes or restores to the walk. Re-runnable, also after the
   new build serves, but run `--restore-walked` in the window: until then
   everyone sees those outlines, and later uploads and erasures leave fewer
   fields with proof of who walked them. Cached imagery
   lives in the container (`instance/imagery`) unless `IMAGERY_CACHE_DIR` is on
   mounted storage; in the first case PR #14's cache went with its container.
7. **Clear match and live values the new build no longer stores.** It removes
   from `matches.stats` every key except the five the server uses
   (`payload_limits.NUMERIC_STATS_KEYS`), and `heart_rate`, `current_speed`,
   `x` and `y` from `live_status`. **It can't be undone except from the backup**,
   which still holds the values until you delete it.
   1. **Dry run:** `dokku run match-tracks python -m match_tracks.migrate_dropped_stats --dry-run`.
      It writes nothing (no documents and no indexes) and prints how many rows
      hold each key, the totals and a `plan_hash`, with no ids or values. Key
      names come from clients, so only plain identifiers are printed; the rest
      are counted as `other key name(s)`.
   2. **Review** the key names: none may be one the server should keep.
   3. **Real run:** `dokku run match-tracks python -m match_tracks.migrate_dropped_stats --confirm-plan <plan_hash>`.
      It applies the plan only if the data still gives that hash; otherwise it
      exits 2 and writes nothing (go back to 1). If it is interrupted, go back
      to 1 as well.
   Run it after the build that stops storing these keys has replaced PR #14, or
   in this window, where nothing serves: a build that still stores them would
   write them back with the next upload. The new build never does, so running
   it later is safe too and it is re-runnable. It needs nothing from steps 1–6.

## 0. Auth model and what breaks current installs
- **App routes** authenticate on `X-Device-ID` + `X-Device-Secret` (issued by
  App Attest registration). No `Authorization` header. Admin keys are rejected
  there. See `BACKEND_DEVICE_REGISTRATION.md`.
- **Operator routes** — `GET /reports`, `POST /reports/<id>/review`,
  `DELETE /devices/<id>/secret`, `PATCH /operator/teams/<code>` and
  `GET /operator/legacy-devices` — take
  `Authorization: APIKey <API_TOKENS key>`. Owner rename/archive/claim and field
  seed requests are app routes for the owning/requesting device.
- **Abusive team name:** `PATCH /operator/teams/<code>` with
  `{"name": "Team 1", "reason": "..."}` (or `{"archived": true}`). The change is
  audit-logged and locks that field against owner/captain edits; lift with
  `{"unlock_name": true}` / `{"archived": false}`.

Prod today accepts only the built-in `hi-bob` admin key, so the shared key the
current iOS build fetches from CloudKit **is `hi-bob`**. After this deploy, an
install that has not registered a device secret gets `401` on every app route, or
`426 upgrade_required` when it sends an API key, as pre-1.0 apps do: they keep
their data and try again later.

**Hard cut (the only supported prod path):** `DEVICE_SECRET_DUAL_ACCEPT=0`,
`LEGACY_SHARED_API_KEYS` unset. Ship the registering iOS build in the same
window. A rollout window (`DEVICE_SECRET_DUAL_ACCEPT=1` with a legacy shared
key) is not supported in prod: it lets any unregistered device id in without
attestation, and prod refuses to boot if any `LEGACY_SHARED_API_KEYS` entry is
`hi-bob` or shorter than 32 characters.

Prod refuses to boot if `DEVICE_SECRET_DUAL_ACCEPT` is on.

**Never put `hi-bob` in `API_TOKENS`** — that makes it an operator key.

## 1. Required dokku config (before deploy)
`API_TOKENS`, `DEVICE_API_KEYS` and `LEGACY_SHARED_API_KEYS` are read from the
env, so set them with `dokku config:set`. Apply all of it **before** the
pre-deploy window and always with `--no-restart`: `config:set` and
`config:unset` otherwise restart the app, and a restart during or after the
window would bring PR #14 back up against migrated rows. The new values take
effect when the new build starts (window item 7).

**`API_TOKENS` holds the operator key, a secret. Create a new one for this
deploy**, not the key build 18 reads from CloudKit: the command below replaces it,
and no app needs a key in this build. Create the key in your
password manager (at least 32 characters, e.g. 32 random bytes URL-safe
base64; prod refuses to boot on a shorter key) and paste it at a hidden
prompt, so it is not in your shell history, on screen or in the commands
you type. Preferred, in a shell on the dokku host (the key is then an
argument only of that host's short-lived `dokku` process):
```
read -rs OPERATOR_KEY    # paste the key, press return; nothing is shown
dokku config:set --no-restart match-tracks "API_TOKENS={\"$OPERATOR_KEY\":\"operator\"}"
unset OPERATOR_KEY
```
With only `ssh dokku@` access, run the same `read -rs` on your machine, then
(base64, so no quoting has to survive ssh):
```
ssh dokku@service.nicemohawk.com config:set --no-restart --encoded match-tracks \
  "API_TOKENS=$(printf '{"%s":"operator"}' "$OPERATOR_KEY" | base64 | tr -d '\n')"
unset OPERATOR_KEY
```
That still puts the encoded key in the ssh command line (your machine's `ps`)
and in the command dokku receives. Check for Ben: whether you have a shell on
the host, and that `dokku config:help` lists `--encoded`.

- `ENV=prod` and `MONGO_URL` are already set on the app (leave them).
- The Apple keys in 1a (`ATTEST_APP_ID`, both root cert paths, `APPLE_APP_ID_PREFIX`,
  `APP_STORE_URL`) and `LEGACY_REGISTRATION_CLOSES_AT` are **required**: the app
  will not boot without them.
- `DEVICE_API_KEYS` is optional (defaults to `{}`); app auth uses `X-Device-Secret`.
- `LEGACY_SHARED_API_KEYS`: leave unset in prod (see the hard cut above).

### 1a. Device credentials (App Attest) — required for secret issuance in prod
| Key | Set to | If unset |
|---|---|---|
| `ATTEST_APP_ID` | `<10-char Apple Team ID>.com.nicemohawk.MatchTracker` | **Boot refused** under `ENV=prod` |
| `ATTEST_APPLE_ROOT_CERTS_PATH` | Path in the container to Apple's App Attest Root CA PEM (file or directory); must load at least one certificate (directories: `.pem`/`.crt`/`.cer` files only) | **Boot refused** |
| `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` | Path to Apple's root PEM for StoreKit JWS (file or directory); must load at least one certificate (directories: `.pem`/`.crt`/`.cer` files only) | **Boot refused** |
| `APPLE_APP_ID_PREFIX` | The 10-char Apple Team ID, used in the `apple-app-site-association` document | **Boot refused** (otherwise the AASA would ship the `TEAMID` placeholder and Universal Links would not work) |
| `APP_STORE_URL` | The App Store listing URL, e.g. `https://apps.apple.com/app/matchtracker/id<numeric id>`; the `/join/<code>` invite page links to it | **Boot refused** (otherwise the invite page would link to the `id0000000000` placeholder) |
| `LEGACY_REGISTRATION_CLOSES_AT` | When registration of pre-1.0 devices closes: **30 days after the 1.0 TestFlight build is available to testers** (the deploy is planned for the day that build is ready), as an ISO 8601 date (its midnight) or datetime, UTC unless it carries an offset. If the build slips, move it too. Every start logs the date and the days remaining, with a warning when it is past or more than 60 days ahead | **Boot refused** (also if it doesn't parse, in every environment); elsewhere unset means open |
| `ENTITLEMENT_ALLOWED_ENVIRONMENTS` | Comma-separated or JSON list of Apple environments whose purchases grant entitlements. Default `Production,Sandbox` | Default applies |
| `DEVICE_SECRET_DUAL_ACCEPT` | `0` (leave unset) in prod | Default `0`: any install without a registered secret gets 401 (426 if it sends an API key) on every device route |
| `ATTEST_ALLOW_DEVELOPMENT` | Leave unset (`0`) in prod; ignored under `ENV=prod` | Default `0`: only production attestations (AAGUID `appattest`) register |

**Attestation environments.** TestFlight and App Store builds always attest in
Apple's production environment (AAGUID `appattest` + 7 zero bytes) and are always
accepted. Development-signed (Xcode) builds attest in the sandbox (AAGUID
`appattestdevelop`; `appattestsandbox` is accepted too) and are rejected with
`development_attestation_not_allowed` unless `ATTEST_ALLOW_DEVELOPMENT=1`. Both
are fully verified against Apple's root either way; set the flag only on a
dev/staging backend (it is ignored under `ENV=prod`). Any other AAGUID is rejected. The AAGUID environment, the
authData `apple_validation_category_01` (must be `1`, OS-distributed, when sent;
absent on older OS versions) and `apple_bundle_version_01` are stored on the
device's secret row (`attest_environment`, `attest_validation_category`,
`attest_bundle_version`). One attested key can register only one device id
(`409 attest_key_already_registered`).

**`ENTITLEMENT_ALLOWED_ENVIRONMENTS`.** The default accepts both `Production` and
`Sandbox`: App Review buys in Sandbox against the production server, and
**TestFlight purchases are Sandbox too**, so keep Sandbox allowed through review
and beta. Once the app is live and you no longer need either, set
`ENTITLEMENT_ALLOWED_ENVIRONMENTS=Production`. Rows record their `environment`
and the entitlement JSON returns it (`plus.environment`,
`team_subscriptions[].environment`) so Sandbox grants are visibly flagged. Only the iOS app registers; the watch app and widgets never call the
server.

`ATTEST_ALLOW_UNVERIFIED`, `ENTITLEMENT_ALLOW_UNVERIFIED` and
`DEV_ACCEPT_ANY_API_KEY` are development-only and are ignored under `ENV=prod`;
never set them. There is no unattested registration or unsigned-receipt path in
production for 1.0.
The root PEMs must be in the deployed image (commit them under e.g. `certs/`) or
mounted with `dokku storage:mount`; dokku does not persist files written at runtime.

**Rollout order:** hard cut = deploy with `DEVICE_SECRET_DUAL_ACCEPT=0`
and ship the iOS build that registers (`GET /devices/challenge` → attested
`POST /devices/<id>/secret`, no API key) in the same window. There is no
rollout window in prod.

### 1b. Abuse limits (defaults are fine; set the proxy count)
| Key | Default | Prod |
|---|---|---|
| `TRUSTED_PROXY_COUNT` | `0` | **`1`**: exactly the number of proxies in front of gunicorn (dokku's nginx is one). Prod refuses to boot below 1: at 0 every client shares nginx's IP and the rate limiter throttles everyone together. Never set it higher than the real hop count: the extra `X-Forwarded-For` entries are client-written, so a client could choose its own IP to dodge the limiter or drain a victim IP's failed-auth budget |
| `MAX_CONTENT_LENGTH` | `2097152` (2 MiB) | default (every route except the two uploads) |
| `MAX_UPLOAD_CONTENT_LENGTH` | `16777216` (16 MiB) | default (session and field uploads only: room for batched offline uploads) |
| `MAX_TRACK_POINTS` | `50000` | default |
| `MAX_EVENTS_PER_REQUEST` | `2000` | default |
| `MAX_STRING_LENGTH` | `4000` | default |
| `MAX_SESSIONS_PER_UPLOAD` | `200` | default — sessions in one `POST /devices/<id>/sessions/`; more is `400 too_many_sessions` |
| `MAX_FIELDS_PER_UPLOAD` | `200` | default — fields in one `POST /devices/<id>/fields/`; more is `400 too_many_fields` |
| `MAX_MATCHES_PER_DEVICE` | `20000` | default — stored matches per device; new sessions past it are listed in `rejected_sessions` as `device_match_limit` |
| `LEGACY_LIST_PAGE_SIZE` | `200` | default — default and maximum page of the legacy `GET /devices/<id>/sessions/` and `/fields/` |
| `SEED_REQUEST_MAX_RADIUS_M` | `5000` | default — largest `radius_m` for `POST /fields/seed-request`; more is `400 radius_too_large` |
| `RATE_LIMIT_MAX_BUCKETS` | `50000` | default |
| `RATE_LIMIT_BOOTSTRAP_PER_MINUTE` | `20` | default — unauthenticated bootstrap (`GET /devices/challenge`, `POST /devices/<id>/secret`), per client IP |
| `RATE_LIMIT_AUTH_FAILURES_PER_MINUTE` | `30` | default — wrong device secrets / operator keys, per client IP (see below) |
| `TEAM_CODE_LENGTH` | `8` | default |

**Failed-auth bucket.** Only a presented-but-wrong credential spends a token
of a per-IP bucket: an `X-Device-Secret` that does not match, or a wrong
operator key. That includes a secret presented for an unknown or erased device
id, which spends exactly like a wrong secret for a registered one, so the
403-vs-429 answer cannot reveal which device ids have registered. Missing
credentials (e.g. old builds after the hard cut) and revoked devices answer
401/403 as before and spend nothing; successful requests spend nothing. Credentials are
always checked first: once the bucket is empty, wrong credentials from that IP
get `429` instead of 401/403 until it refills (30/min by default), while valid
ones keep working, so a noisy client on a shared NAT cannot lock others out.
It is per IP on purpose (a claimed device id is attacker-supplied). It still
needs `TRUSTED_PROXY_COUNT` set correctly, or every client shares nginx's IP.

The rate limiter is in-process: with `--workers=4` each worker enforces its own
budget (effective limit ≈ 4× per client). A shared Redis limiter is deferred.

Full prod config apart from `API_TOKENS`, which is set as section 1 shows
(fill the placeholders, none of which is secret; before the window,
`--no-restart`, see section 1):
```
ssh dokku@service.nicemohawk.com config:set --no-restart match-tracks \
  ATTEST_APP_ID='<TEAMID>.com.nicemohawk.MatchTracker' \
  ATTEST_APPLE_ROOT_CERTS_PATH='/app/certs/app-attest' \
  ENTITLEMENT_APPLE_ROOT_CERTS_PATH='/app/certs/app-store' \
  APPLE_APP_ID_PREFIX='<TEAMID>' \
  APP_STORE_URL='https://apps.apple.com/app/matchtracker/id<numeric id>' \
  LEGACY_REGISTRATION_CLOSES_AT='<TestFlight build date + 30 days, YYYY-MM-DD>' \
  ENTITLEMENT_ALLOWED_ENVIRONMENTS='Production,Sandbox' \
  DEVICE_SECRET_DUAL_ACCEPT=0 \
  TRUSTED_PROXY_COUNT=1
ssh dokku@service.nicemohawk.com config:unset --no-restart match-tracks LEGACY_SHARED_API_KEYS
```
This is the hard cut from section 0: dual-accept off, no legacy shared key. The
two cert directories ship in the repo (`certs/`, see section 3), so they are in
the image at those paths.

### 1c. Behavior changes current installs will notice
- **Team codes are server-generated.** `POST /teams` ignores a client code and
  returns an 8-char code; joining an unknown code is `404 team_not_found` (no
  auto-create). The app must create teams via `POST /teams` and share the
  returned code. Existing teams keep their codes.
- **Device ids must be UUIDs** (path and `X-Device-ID`), else `400 invalid_device_id`.
- **App requests carry no API key.** `X-Device-ID` + `X-Device-Secret` only;
  an API key alone gets `426` on app routes, whatever the key. Export (`GET /devices/<id>/export`) is
  device-only.
- **`POST /teams` accepts `Idempotency-Key`** so a retried create returns the
  same team.
- **Moderation:** operators can hide reported content on review
  (`{"action":"hide"}`); devices can block teammates (`/devices/<id>/blocks`).
- **Content reports:** operators triage with `GET /reports?status=open` and
  `POST /reports/<id>/review` using an `API_TOKENS` key.

### 1d. Subscriptions and App Store Server Notifications
- **App Store Connect → App Information → App Store Server Notifications:** set
  the Production and Sandbox URLs to
  `https://<backend host>/appstore/notifications`, Version 2. This needs TLS
  on the backend host first.
- The notification JWS chains to the same Apple root as receipts
  (`ENTITLEMENT_APPLE_ROOT_CERTS_PATH`, required to boot). Every notification and
  receipt must carry this app's `bundleId` (`data.bundleId` on notifications,
  including TEST); a missing or foreign one is rejected `400`.
- `ENTITLEMENTS_ENFORCED` defaults to on. Team features (live, formation,
  events, comments and notes, per-match coach stats) need an attached Team
  subscription.
- **Sandbox purchases (App Review, TestFlight) stay accepted** but last at most
  `ENTITLEMENT_SANDBOX_MAX_DAYS` (default 7) from when they are applied; only a
  newer Sandbox transaction renews them, and a Production subscription always
  wins. Count them with the `sandbox entitlement:` log lines. Do not remove
  Sandbox from `ENTITLEMENT_ALLOWED_ENVIRONMENTS`: every App Review buys in
  Sandbox. `ENTITLEMENT_SANDBOX_MAX_DAYS=0` rejects Sandbox outright.
- `RATE_LIMIT_APPSTORE_PER_MINUTE` (default 600 per IP) for the notifications endpoint.
- **Migration:** `scripts/migrate_entitlements_v4.py` runs **before** deploy (see
  "Pre-deploy data steps"); legacy rows read as active until it backfills them.
- **Grandfathered teams (before deploy):** run
  `scripts/grant_legacy_team_complimentary.py` against prod Mongo after the
  migration and before the subscription build serves traffic (pre-deploy
  step 2). Every team that exists then keeps Team features through
  `LEGACY_TEAM_COMPLIMENTARY_EXPIRES` (ISO date, last covered day UTC, default
  `2027-12-31`); a paid Team subscription takes precedence.
  The date is read on every request: `dokku config:set <app>
  LEGACY_TEAM_COMPLIMENTARY_EXPIRES=2028-06-30` extends or shortens it,
  `=none` removes it, nothing to re-run. Re-running the script is safe but also
  covers teams created since the first run.
- New teams require captain approval by default; pre-deploy step 5 moves
  legacy teams to approval too.

## 2. Dependencies
`Pipfile.lock` is committed and current; CI installs from it (`pipenv sync --dev`)
and audits it. The dokku buildpack installs from the same lock. After changing the
`Pipfile`, run `pipenv lock` and commit the lock in the same PR.

## 3. Certs (so features stop 503ing)
Both Apple roots are public certificates committed under `certs/`, one directory
per setting, so prod only points the two paths at them (`/app/certs/...` in the
dokku image). `tests/test_pinned_apple_roots.py` fails if either file changes.
Fetched 2026-12-21 from https://www.apple.com/certificateauthority/:

| File | Setting | Subject | Valid until | SHA-256 fingerprint |
|---|---|---|---|---|
| `certs/app-attest/Apple_App_Attestation_Root_CA.pem` | `ATTEST_APPLE_ROOT_CERTS_PATH` | Apple App Attestation Root CA | 2045-03-15 | `1CB9823BA28BA6AD2D33A006941DE2AE4F513EF1D4E831B9F7E0FA7B6242C932` |
| `certs/app-store/AppleRootCA-G3.cer` (DER) | `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` | Apple Root CA - G3 | 2039-04-30 | `63343ABFB89A6A03EBB57E9B3F5FA7BE7C4F5C756F3017B3A8C488C3653E9179` |

Replacing either file is a security change: fetch it from that page, check the
fingerprint, and update the table and the test in the same PR.
The app refuses to boot under `ENV=prod` if either path is unset or missing.
- Optional: `SENTRY_DSN` enables error reporting, but only if `sentry-sdk` is
  added to the Pipfile; unset = no-op.

## 3a. Index changes on an existing database (mandatory before deploy)
At boot mongoengine asks Mongo to create each declared index. A missing index
is built; an existing index with the same keys but different options is **not**
changed: Mongo raises `IndexOptionsConflict` (code 85) on the first access to
that collection, so every query on it answers 500. Run both steps below in
a prod shell **before** web is scaled up, as pre-deploy step 3.
Skip them only if `db.getCollectionNames().includes("join_requests")` prints
`false`; on a second attempt the collection may exist.

1. **Remove duplicate join requests.** The new unique index on
   `(device_id, team_code)` fails to build (`DuplicateKeyError`, then 500s on
   join, decide, list and leave) if racing joins left duplicates. **Preview**
   how many it deletes, and note `to_delete` and `db.join_requests.countDocuments({})`
   (no output means no duplicates):
   ```
   db.join_requests.aggregate([
     {$group: {_id: {device_id: "$device_id", team_code: "$team_code"}, count: {$sum: 1}}},
     {$match: {count: {$gt: 1}}},
     {$group: {_id: null, duplicated_pairs: {$sum: 1},
               to_delete: {$sum: {$subtract: ["$count", 1]}}}}
   ])
   ```
   Then keep the oldest request per pair:
   ```
   db.join_requests.aggregate([
     {$sort: {requested_at: 1}},
     {$group: {_id: {device_id: "$device_id", team_code: "$team_code"},
               member_ids: {$push: "$_id"}, count: {$sum: 1}}},
     {$match: {count: {$gt: 1}}}
   ]).forEach(group =>
     db.join_requests.deleteMany({_id: {$in: group.member_ids.slice(1)}}))
   ```
   Re-run the aggregation without the `forEach`; it must return nothing, and
   `db.join_requests.countDocuments({})` must have fallen by exactly `to_delete`.
2. **Raise the join request TTL from 14 to 30 days**, if the index exists
   (`db.join_requests.getIndexes().some(i => i.key.requested_at === 1)` prints `true`):
   ```
   db.runCommand({collMod: "join_requests",
     index: {keyPattern: {requested_at: 1}, expireAfterSeconds: 2592000}})
   ```

**Rollback** (to a later build, not PR #14, which needs the backup restore under
"Pre-deploy data steps"): a build that declares the 14-day TTL hits the same conflict
after step 2. Before rolling back to it, set the TTL back:
```
db.runCommand({collMod: "join_requests",
  index: {keyPattern: {requested_at: 1}, expireAfterSeconds: 1209600}})
```
The unique `(device_id, team_code)` index can stay: builds that declare it use
the same options, and mongoengine leaves undeclared indexes alone.

## 4. Deploy + verify
Push inside the pre-deploy window, with web scaled to 0 (window item 5):
```
git push dokku master:main
```
Then run the data steps, `dokku ps:scale match-tracks web=1`, and verify:
- `curl -s https://match-tracks.service.nicemohawk.com/health` → `{"status":"ok"}`.
- `dokku logs match-tracks` shows no `RuntimeError: ENV=prod requires ... ;
  refusing to start` (that names the missing setting or cert path — fix config,
  redeploy).
- A request with the new operator key is accepted on an operator route
  (e.g. `GET /reports`); an app route with no credentials is
  `401 device_auth_required`; responses carry `X-Request-ID`. Send the key
  from a 0600 header file, not as a `curl` argument:
  ```
  read -rs OPERATOR_KEY
  (umask 077; printf 'Authorization: APIKey %s\n' "$OPERATOR_KEY" > ~/.match-tracks-operator-header); unset OPERATOR_KEY
  curl -s -H @"$HOME/.match-tracks-operator-header" 'https://match-tracks.service.nicemohawk.com/reports?status=open'
  curl -s -H @"$HOME/.match-tracks-operator-header" 'https://match-tracks.service.nicemohawk.com/operator/legacy-devices'
  rm ~/.match-tracks-operator-header
  ```
- **Right after scaling up**, before anyone updates the app: in the second
  answer `closed` must be `false` and `closes_at` the date you intended. Run
  `dokku run match-tracks python -m match_tracks.check_registration_date`
  again too. If either is wrong, set the right date with `dokku config:set`
  at once (this restarts the app).

## 5. After deploy — retire the shared key
1. Confirm `LEGACY_SHARED_API_KEYS` is unset and `DEVICE_SECRET_DUAL_ACCEPT=0`
   without printing the rest of the config:
   ```
   dokku config:get match-tracks LEGACY_SHARED_API_KEYS | wc -c    # must print 0
   dokku config:get match-tracks DEVICE_SECRET_DUAL_ACCEPT          # 0 or nothing
   ```
2. The key that build 18 reads from CloudKit goes after the closing date (below).

**Pre-1.0 devices.** Registration of pre-1.0 devices closes on
`LEGACY_REGISTRATION_CLOSES_AT`; registrations are audited.
- **On day 14 and day 25** after the build reached testers, call
  `GET /operator/legacy-devices` with the operator key (header file as in
  section 4) and contact the testers behind the `unregistered` devices: those
  still to register that hold a captaincy, a team ownership or a subscription.
  They need to open the 1.0 build before the date.
- `registered` is the audit. Its rows expire after 90 days, so save the answer
  if you need it longer.
- Correct a captain with `POST /operator/teams/<code>/captain`.
- To give everyone more time, set a later date with `dokku config:set` (this
  restarts the app) **before** the old one passes. Set after it, a later date
  reopens registration for every pre-1.0 device that has not registered, and
  does not help a device whose app has already started over with a new id.
- **After the closing date, once build 18 is retired** (no tester still has it;
  it was installed from Xcode, so it doesn't expire like a TestFlight build), retire its key, in this order:
  1. Make sure no operator uses that key: every operator request and script must
     work with the separate operator key from section 1. If that key is the same
     one, first create a new operator key as in section 1.
  2. CloudKit dashboard → public database → delete the record `default` (its
     field `apiKey` is the key build 18 reads) in **both** environments,
     Development and Production.
  3. Drop the key from `API_TOKENS` by setting it to the operator key alone, in
     a shell on the dokku host (this restarts the app):
     ```
     read -rs OPERATOR_KEY    # paste the operator key, not build 18's
     dokku config:set match-tracks "API_TOKENS={\"$OPERATOR_KEY\":\"operator\"}"
     unset OPERATOR_KEY
     ```
     With several operator keys, list each of them in that JSON object. If
     section 1's command already replaced build 18's key, this changes nothing.
  4. Check: `GET /reports?status=open` answers `200` with the operator key and
     `401` with the old one (header file as in section 4, one key at a time).
