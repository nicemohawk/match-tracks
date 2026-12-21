# Review: fix/claude_cli_s17-review-findings

- Branch: `fix/claude_cli_s17-review-findings`
- Base: `fix/claude_cli_s16e-auth-config-hardening`
- Head SHA: cae2dbbb8e2fb0034654188b366676c4e8f17cf9
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent reviewer
- Date: 2026-12-21

Scope: 11 commits, aa16b52..cae2dbb. I read the whole diff and the functions it touches. Suite in a detached worktree: **681 passed, 26 deselected**. `ruff check .` (0.17.8) is clean.

## Findings

### S17-1 (low): the "refuse the 6th challenge" fix lets anyone who knows a device id block that device's registration for as long as they like
- Where: `match_tracks/memberships.py:563-572` (`issue_device_challenge`).
- What happens: the cap is still keyed only on the caller-supplied `X-Device-ID`. `GET /devices/challenge` is unauthenticated. An attacker who knows a victim's device id sends 5 requests, and the victim's own `GET /devices/challenge` then gets `429 too_many_outstanding_challenges` for 5 minutes. Repeating that every 5 minutes (5 requests, far under the 20/min per-IP bootstrap limit) keeps the victim from ever getting a challenge. That blocks `POST /devices/<id>/secret` (first registration, or recovery after losing the secret).
- Why it is worse than before: the old eviction attack needed the attacker to hit the gap between the victim's challenge and secret calls. Now no timing is needed, and one IP can hold several device ids locked out. S14-4's suggested fix ("so an attacker can only fill their own quota") only holds if the quota belongs to the caller, and here the quota belongs to the victim's id.
- Mitigation: an attacker needs the device id, which the API does not show to teammates.
- Fix: key the live-challenge cap on (claimed device id, `request.remote_addr`), storing the IP on `DeviceChallenge`, or key it on IP alone. The per-IP bootstrap limiter already bounds the total, so an attacker can only fill their own bucket. Add a test: 5 challenges from IP A, then a 6th for the same id from IP B returns 200.

### S17-2 (low): the report cap's rollback can refuse every racing report, not just the excess, and its Retry-After can be up to 24 h
- Where: `match_tracks/reports.py:55` and `:112-115`.
- What happens: after inserting, each request recounts and rolls back if `count >= cap + 1`. Two concurrent submissions at 19 reports both pass the pre-check, both insert (count 21), both recount 21, and **both** delete themselves. The device ends at 19, below the cap of 20, and both get `429 report_limit_reached` with `Retry-After` set to when the oldest report ages out, which can be nearly 24 h. With k racers, all k are refused whenever 19 + k > 20. The cap does hold, so this fails closed, but the docs line "may refuse one more report than strictly needed" understates it, and an app that honours `Retry-After` drops a legitimate report for up to a day. The case is rare: a single device rarely files concurrent reports.
- Fix: after the insert, rank the new report within the window and refuse only if that rank is at or above the cap. Count the reports in the window for this device that sort before it by `(created_at, report_id)`, and refuse if that count is ≥ `MAX_REPORTS_PER_DEVICE_PER_DAY`. Exactly the excess is then refused. Alternatively, correct the doc wording.

## Fixes checked, closed with no new issue
- **S14C-1, uuid-less uploads.** `_mint_missing_uuids` runs before the takeover split, tag filtering and schema load. The minted uuid is returned in `added_sessions`/`added_fields` and stored in `Match`/`CommunityField`. Fields now report only what `ingest_trained_field` stored. It returns the canonical field on idempotent hits and merges, and `None` only for an unfittable rectangle, so `rejected_fields` lists only genuinely unfittable outlines. The response gains a key, which is additive. The legacy app (`MatchTracker/Data Model/Mappable.swift:47`) already sends a uuid, so minting does not cause duplicates when it re-uploads its whole field list.
- **S14C-2, canonical code always resolves; checked for IDOR.** Every path route already used `canonical_team_code(code) or code`, so the immutable code already reached them before this change. The only callers that change are `_drop_unauthorized_team_tags` (active, non-removed member check), `attach_team_subscription` (`_caller_manages`), `live` (`require_member`) and `generate_unique_team_code`. Each is still gated. Joining goes through `resolve_join`, which still returns `rotated` for `team.code` once `current_code != code`, so the immutable code gives 409. The new test covers two rotations and a join attempt. No new read or act path for non-members.
- **S14C-3, join codes.** `declined` and `expired` rows carry only `team_code`. `rotate_code` clears `JoinRequest`, so no pending row outlives a rotation. The MatchTracker app does not read `join_code` yet, so no client breaks.
- **S14C-4 / S14-3, runbook.** The collection name (`join_requests`), the `requested_at` key and the 30-day `expireAfterSeconds` match `models.py:420-427`. The dedup keeps the oldest per pair (`$sort`, then `$push` preserves order, then `slice(1)`). The rollback collMod (1209600) is correct.
- **S16A-1, Sentry.** The URL is dropped and replaced by `request.url_rule.rule` only inside a matched request. `cookies`, `data` and `query_string` are still stripped, and no transactions are sampled.
- **S13, CI.** The `pipenv verify` command exists in current pipenv. I recomputed the Pipfile hash (plette algorithm) and it equals the lock's `_meta.hash` (`e834f824…`), so the step passes. The ruff one-liner reads `develop.ruff.version` = `==0.17.8` and installs `ruff==0.17.8`. `actions/checkout` runs before it. `dev-server.sh` uses `pipenv sync --dev`.
- **S13-5, dev server.** It binds `127.0.0.1` by default via `BIND_HOST`. The `run.py` default is unchanged, and prod uses gunicorn.
- **S14-1, per-route body cap.** Flask 3.1.3's `Request.max_content_length` has a setter (`flask/wrappers.py:88`), and Werkzeug 3.1.9 builds the limited `stream` lazily on the first body read. The setter runs as the first line of both views. `device_auth_required`, `rate_limited` and the two `before_request` hooks (`_assign_request_id`, `reject_invalid_device_ids`) never touch the body, so the raised cap applies. `get_json(silent=True)` does not swallow the 413 because `get_data` sits outside its try. Legacy clients only POST `/sessions` and `/fields` (`APIRouter.swift`), and `strict_slashes=False`, so no other legacy route needs more than 2 MiB.
- **S14-4.** It works as written (5 live challenges, then 429 with Retry-After; expired ones don't count), but see S17-1.
