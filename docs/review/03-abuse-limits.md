# Review: `feature/claude_cli_s03-abuse-limits`

**Scope: line-reviewed — `git diff feature/claude_cli_s02-device-attest feature/claude_cli_s03-abuse-limits`**

Files covered: `config.py`, `match_tracks/__init__.py`, `match_tracks/auth.py`,
`match_tracks/entitlements.py`, `match_tracks/events.py`, `match_tracks/live.py`,
`match_tracks/memberships.py`, `match_tracks/payload_limits.py`, `match_tracks/privacy.py`,
`match_tracks/rate_limit.py`, `match_tracks/routes.py`, `match_tracks/team_admin.py`,
`match_tracks/teams.py`, `tests/test_request_limits.py`, plus the test churn in
`tests/test_entitlements.py`, `test_live.py`, `test_memberships.py`, `test_privacy.py`,
`test_team_admin.py`, `test_team_events.py`, `test_v3_captain_teams.py`. The churn is a mechanical
swap of slug device ids for UUIDs, and no assertion was weakened. Context read (unchanged
code): `match_tracks/join_rate.py`, `comments.py`, `seeding.py`, `docs/DEPLOY_RUNBOOK.md`,
`docs/BACKEND_UPGRADE_PROMPT_V3.md`.

What holds up: the bucket table and its eviction are mutated only under `_lock`. The idle
eviction rule (idle more than 600 s and refilled to capacity) cannot drop a bucket that is
still limiting. `is_valid_device_id` accepts the uppercase hyphenated `identifierForVendor`
form iOS sends, and rejects `{...}` and `urn:uuid:` forms. `MAX_CONTENT_LENGTH` is enforced by
Werkzeug before any view runs.

---

### S03-1 — The rate-limit key is the API key, and every shipped install shares one key, so these limits are global
- **Severity:** critical
- **Location:** `match_tracks/rate_limit.py:79-84` (`_bucket_key`). New decorators at `memberships.py:263,328,345,435,463,503`, `routes.py:164,198,215,256,439`, `entitlements.py:301,338`, `privacy.py:58,82,141`, `team_admin.py:54,79,99`.
- **What's wrong:** `_bucket_key` uses the `Authorization: APIKey` token whenever one is present. Per `docs/DEPLOY_RUNBOOK.md` §0 and `docs/BACKEND_UPGRADE_PROMPT_V3.md:208-210`, every shipped install sends the same CloudKit key (`hi-bob`). All app users therefore share one `write` bucket (60/min), one `read` bucket (120/min), one `live` bucket and one `comment` bucket. This branch extends that global bucket to join, list teams, device create/read/update, session and field reads, entitlements, receipt submission, secret issue/rotate, consent, team create and data deletion. `TRUSTED_PROXY_COUNT` does not help, because it only matters for requests with no key.
- **Failure scenario:** Confirmed with a scratch test against this branch. With the read limit at 3, five requests from five different device ids using `hi-bob` got `[401, 401, 401, 429, 429]`. In production, about 60 users opening the app in the same minute (for example at kickoff) exhaust `write` for everyone. One person with the key, which is public in CloudKit, can loop `POST /devices/<random-uuid>/teams` and lock every user out of joins, uploads, secret issuance and `DELETE /devices/<id>`. The 429 is spent before `actor_denial` runs, so requests that fail auth still burn the shared budget.
- **Suggested fix:** When the token is the shared or legacy key, key the bucket on something per client: `request.remote_addr` once ProxyFix is configured, or `(token, X-Device-ID)` combined with the IP. Keep per-token keying only for per-device and operator keys. Better still, apply the limit after `actor_denial` and the secret check, keyed on the verified device id.
- **clearly-wrong:** yes

### S03-2 — `GET /join/<code>` needs no auth but keys its bucket on any `Authorization` value the caller sends, so the limit is bypassed and the bucket table can be flooded
- **Severity:** medium
- **Location:** `match_tracks/teams.py:647-648`; `match_tracks/rate_limit.py:79-84`, `:62-76`, `:118-125`
- **What's wrong:** `join_page` has `@rate_limited('read')` without `@auth.login_required`, and `_bucket_key` trusts the token without verifying it. Sending a fresh random `Authorization: APIKey <uuid>` on each request gives a fresh bucket each time, so the route is effectively unlimited. Each request also adds a table entry. Once the table passes `RATE_LIMIT_MAX_BUCKETS`, every new-key request runs the full idle scan plus an O(n log n) `sorted()` of about 50k entries while holding the global `_lock`. That measured about 3 ms per request locally. It serializes every rate-limited request in the worker, and LRU eviction also resets drained buckets belonging to other identities.
- **Failure scenario:** Confirmed with a scratch test: 10 requests with random tokens gave 0 × 429 and 10 buckets. A script sending about 300 req/s of random-token `/join/x` keeps the table at the cap and each worker's limiter lock about 100% busy, which slows every authenticated route.
- **Suggested fix:** In `_bucket_key`, use the token only when `auth.current_user()` is set, and use `remote_addr` otherwise. For eviction, keep an `OrderedDict` and pop from the front (O(1)) instead of sorting on every over-cap insert.
- **clearly-wrong:** yes

### S03-3 — `DELETE /devices/<id>` is now rate-limited, contradicting its own "never rate-limited" compliance comment
- **Severity:** medium
- **Location:** `match_tracks/privacy.py:138-141`
- **What's wrong:** The comment on the line above the route says "compliance path — never rate-limited", and this diff adds `@rate_limited('write')`. Because of S03-1, that is the global write bucket.
- **Failure scenario:** A user taps "Delete my data" during a busy minute, or while someone is draining the shared bucket, and gets a 429. The app may not retry, so a deletion request is silently lost.
- **Suggested fix:** Remove the decorator, or fix S03-1 first and then decide deliberately. Either way, make the comment match the code.
- **clearly-wrong:** yes (the code contradicts its documented intent)

### S03-4 — `TRUSTED_PROXY_COUNT` defaults to 0 and this branch documents no prod value, so per-IP limits key on nginx
- **Severity:** medium
- **Location:** `config.py:47`; `match_tracks/__init__.py:40-46`; `match_tracks/memberships.py:270` (`join_rate.join_allowed(..., request.remote_addr)`)
- **What's wrong:** Behind dokku's nginx with the default of 0, `remote_addr` is the proxy, so the per-IP join limit (60/hour) is global. This branch's `DEPLOY_RUNBOOK.md` does not mention the new key; s05 adds it later. Separately, `x_host=trusted_proxy_count` trusts `X-Forwarded-Host`. If nginx does not set that header, a client-supplied value passes through and becomes `request.host`. Nothing reads `request.host` today, so this is latent.
- **Failure scenario:** After deploy without the setting, the 61st join of the hour across all users returns `429 rate_limited`.
- **Suggested fix:** Add `TRUSTED_PROXY_COUNT=1` to the runbook in this branch, or log a warning under `ENV=prod` when it is 0. Drop `x_host`, or make nginx overwrite `X-Forwarded-Host`.
- **clearly-wrong:** no (deployment config)

### S03-5 — The string caps cover only some free-text ingest routes
- **Severity:** low
- **Location:** `match_tracks/teams.py:440-470` (`PUT /teams/<code>/lineup`: `name`, slot names), `teams.py:521-550` (`PUT /teams/<code>/next`: `title`, `place`, entry `name`s, unbounded `in` list), `team_admin.py:63-64` (`PATCH /teams/<code>`: `name`, no type or length check), `comments.py` (`author` fallback), `live.py:77-78` (only `team_code` and `match_uuid` are checked), `payload_limits.py:61-73` (`check_events` checks only top-level string values, not nested dicts or lists)
- **What's wrong:** The module docstring presents `MAX_STRING_LENGTH` as the cap on "any free-text field", but these UGC fields bypass it and are bounded only by the 2 MiB body limit. They are returned to every teammate. `PATCH` also stores a non-string `name` as a `ValidationError`, which comes back as a 500.
- **Failure scenario:** A captain sets a 2 MB lineup name or "next match" title, and every teammate's app downloads it on each poll.
- **Suggested fix:** Call `payload_limits.check_strings` in these routes and add a list-length cap for `in` and `slots`.
- **clearly-wrong:** no

### S03-6 — The 2 MiB body cap may reject legitimate batched offline session uploads *(unconfirmed: depends on iOS batching)*
- **Severity:** low
- **Location:** `config.py:43`; `match_tracks/routes.py:276` (`POST /devices/<id>/sessions/` takes a `sessions` list)
- **What's wrong:** One 90-minute track at 1 Hz is about 5,400 points, or roughly 200–300 KB of JSON. An app that queues several matches offline and posts them in one request can exceed 2 MiB. `MAX_TRACK_POINTS=50000` is also unreachable under a 2 MiB body, since 50k points is already about 2 MB. If the client's retry queue resends the same batch, a 413 can wedge it permanently.
- **Failure scenario:** A device offline for a weekend tournament posts 8 sessions at once, gets 413, and retries forever.
- **Suggested fix:** Confirm iOS batch sizes. Either raise the cap for this route, or make the client split batches on 413.
- **clearly-wrong:** no

### S03-7 — Rejecting non-UUID device ids locks out any existing non-UUID device rows, including from `DELETE` *(unconfirmed: depends on prod data)*
- **Severity:** low
- **Location:** `match_tracks/auth.py:89-114`; `match_tracks/__init__.py:64-65`
- **What's wrong:** The hook returns 400 before auth for any path `identifier` or `device_id` that is not a UUID. Any legacy row whose `vendor_identifier` or `device_id` is not a UUID can no longer read, update or delete its own data through the API.
- **Failure scenario:** An early TestFlight build or a test device registered with a slug id cannot use `DELETE /devices/<id>`.
- **Suggested fix:** Before deploy, run a count query on `devices.vendor_identifier`, `device_teams.device_id` and `players.device_id` for non-UUID values. If any exist, migrate them or exempt the delete route.
- **clearly-wrong:** no

### S03-8 — The trusted-proxy test does not exercise the app's wiring
- **Severity:** low
- **Location:** `tests/test_request_limits.py:151-166`
- **What's wrong:** The test builds its own `ProxyFix` and asserts Werkzeug's behavior, plus that the default is 0. It never shows that `match_tracks/__init__.py` installs ProxyFix when `TRUSTED_PROXY_COUNT>0`, or that the limiter then keys on the forwarded IP. The wiring runs at import time from config, so a regression there would pass this test. Also, nothing tests S03-1's interaction with the shared key, which is the case that matters in prod.
- **Suggested fix:** Factor the wiring into a function, for example `install_proxy_fix(app)`, and test it through `app.test_client()` with `environ_base`.
- **clearly-wrong:** no

---

**Count:** critical 1 · high 0 · medium 3 · low 4 · info 0

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S03-1 | critical | fixed | 9e515bf/e5eb9cf: `rate_limit._bucket_key` keys on device principal, else a configured operator key, else IP; test_auth_rate_limit.py::test_authenticated_requests_are_limited_per_device |
| S03-2 | medium | fixed | 9e515bf: unknown `Authorization` falls to the IP bucket; test_random_authorization_values_share_the_ip_bucket (eviction still O(n log n) `sorted`, now IP-bounded) |
| S03-3 | medium | open | privacy.py `delete_device_data` still has `@rate_limited('write')` and the stale "never rate-limited" comment; bucket is now per-device so shared-bucket harm is gone |
| S03-4 | medium | fixed | `TRUSTED_PROXY_COUNT=1` in docs/DEPLOY_RUNBOOK.md §1b (fa73a36); `x_host` in ProxyFix still set (latent, nothing reads `request.host`) |
| S03-5 | low | open | partial: slots capped at 11 and PATCH name via `check_strings`; lineup `name`/slot names, `/next` title/place/`in` entries and non-string PATCH `name` still unchecked in teams.py/team_admin.py |
| S03-6 | low | fixed | 9867380: default `MAX_CONTENT_LENGTH` 16 MiB; test_ugc_and_export_hardening.py::test_default_body_cap_is_16_mib |
| S03-7 | low | open | runbook only documents the UUID rule (§1c); no pre-deploy non-UUID count query or exemption for DELETE |
| S03-8 | low | open | tests/test_request_limits.py::test_trusted_proxy_count_selects_forwarded_client_ip unchanged; wiring in `__init__.py` still untested |
