# Review: fix/claude_cli_s14-review-fixes vs chore/claude_cli_s13-readme-lint, head 7d51596ca22fd2410a7d2ebac569cde79e76f46a, reviewer claude-opus-5-5, 2026-12-21

Scope: 13 commits (6d6e34d..7d51596): JWS chain OIDs, environment allow-list, legacy row absorb, rotation needing the current secret, legacy key refusal, `force_insert` on secret and team, limiter keying and bootstrap scope, challenge cap, operator `effective_device_id` and audit label, session upload that no longer creates teams, uuid takeover, device route binding, team create and join hardening, deletion cascade, report validation, hidden-comment replay, team-code leaks in blocks and export, 16 MiB body cap, removal surviving leave and rejoin, the legacy Player.team_code exit.
Verification: read the full diff and the touched functions. Suite: 603 passed, ruff clean. The removed `test_v2_integration` tests covered the auto-join behaviour that was deliberately dropped; `test_session_ingest_hardening.py` replaces them.

## S14-1 (medium): the 16 MiB body cap is global and also covers unauthenticated routes
- Where: `config.py:63`, `MAX_CONTENT_LENGTH` raised from 2 MiB to 16 MiB with no per-route limit.
- Scenario: `POST /appstore/notifications` (unauthenticated, 600/min per IP), `POST /devices/<id>/secret` and every authenticated JSON route now buffer and `json.loads` bodies of up to 16 MiB. A 16 MiB JSON array of small numbers grows to hundreds of MB as Python objects, and the Procfile runs 4 sync gunicorn workers. A few concurrent requests from one IP, sent before any auth or rate-limit decision that depends on the body, can push workers out of memory. The rate limiter counts requests, not bytes.
- Fix: keep the global default at about 2 MiB and raise the limit only for the session upload (and field upload) endpoints. Flask ≥2.3 supports a per-request `request.max_content_length`, for example set in a `before_request` keyed on `request.endpoint`. Notifications from Apple are a few KB, so 64 KiB is plenty there.

## S14-2 (medium): Sandbox entitlements are honoured in production by default, and the docs' advice to turn that off breaks later App Reviews
- Where: `config.py:78` (`ENTITLEMENT_ALLOWED_ENVIRONMENTS` defaults to {Production, Sandbox}) and the comment and docstring in `match_tracks/entitlements.py:92-96` ("Set to just Production once review is done").
- Scenario A, Sandbox left on: every TestFlight tester's purchase is a free Sandbox transaction, signed by Apple with the same chain. If TestFlight builds talk to the prod backend, any public TestFlight tester gets real Plus and Team entitlements in prod for free, and so do sandbox-account holders. Scenario B, following the comment: once Sandbox is turned off, the next app version's App Review purchases (always Sandbox, against the prod server) get `400 environment_not_allowed`. A reviewer then sees the purchase fail, which is a common rejection reason.
- Fix: keep accepting Sandbox, as Apple recommends, but make it visible and limited. Store the `environment` on the row, which already happens. Treat Sandbox rows as active only for a short TTL, or only for an allow-list of device ids or `appAccountToken`s. Or point TestFlight builds at a staging backend. Rewrite the comment so it does not tell operators to switch to Production-only. Record the choice in DECISIONS.md.

## S14-3 (low): the new unique index on JoinRequest(device_id, team_code) can fail to build on existing data
- Where: `match_tracks/models.py:417`.
- Scenario: the pre-fix `join_team` did check-then-insert with only `member_id` unique, so concurrent joins could leave duplicate pending requests for the same device and team. If any exist, mongoengine's automatic index creation on first JoinRequest access raises DuplicateKeyError, and join, decide, list-requests and leave start returning 500 until someone removes the duplicates by hand. The deploy runbook has no dedup step.
- Fix: add a runbook or migration step that removes duplicates (keep the oldest per pair) before deploying, or build the index explicitly in a migration script.

## S14-4 (low): the outstanding-challenge cap lets an unauthenticated caller evict a victim's challenge
- Where: `match_tracks/memberships.py:32` and `:509`.
- Scenario: `GET /devices/challenge` is unauthenticated and keyed on a client-supplied `X-Device-ID`. Each call deletes the oldest challenges for that id beyond 5. Someone who knows a victim's device id can send 5 requests while the victim is between fetching a challenge and posting `/devices/<id>/secret`, and the victim's attestation then fails. This is the same class of lockout that the rate-limiter change in this branch removed. It is limited by needing the device id, which the API does not show to teammates, and by 20/min per IP.
- Fix: do not evict. Refuse the 6th challenge (429) or let challenges expire by TTL, so an attacker can only fill their own quota. Alternatively, cap challenges per IP rather than per claimed id.

## S14-5 (low): `_absorb_legacy_rows` silently detaches a second team
- Where: `match_tracks/entitlements.py:656`.
- Scenario: the payer has a v4 row attached to team A and a legacy row of the same product attached to team B. The next receipt deletes the legacy row, so team B loses Team features with no `team_subscription_detached` audit entry and no signal to B's captain. The absorb also runs even when this receipt is stale or expired. It deletes an active legacy row whatever the status of the new row, so a device that sends an old expired transaction can lose a working legacy entitlement.
- Fix: log `team_subscription_detached` for B when the codes differ. Absorb only when the new row is active, or when the status of the legacy row would be preserved.

## Checked, no finding
- Chain shape: the leaf OID `1.2.840.113635.100.6.11.1` and intermediate OID `1.2.840.113635.100.6.2.1` match Apple's app-store-server-library. Chain length is 2 or 3, the leaf is not a CA, and the top cert must be or chain to the pinned root.
- Environment mismatch on notifications is recorded and not applied. Receipts outside the allow-list are 400.
- Rotation now needs `device_auth_required` plus `actor_denial`. A legacy principal on a device that has a secret gets 401 before that.
- `force_insert` is used on DeviceSecret and Team.
- `_bucket_key` trusts only configured operator keys, and unauthenticated buckets are keyed per IP.
- `effective_device_id()` is None for admin principals. The audit label comes from `API_TOKENS`, not from headers.
- Session ingest: a takeover of another device's uuid is skipped both before ingest and in `_save_match_record` / `_upsert_match_from_session`. Tags survive only for active, non-removed members. `_upsert_player` never clears `team_code` on an untagged session.
- `create_device` and `update_device` are bound to the caller.
- Join: decline cooldown before the policy branch, a pending request stays pending, the removed check comes first, `leave` keeps the removed row, `is_member` treats any membership row as overriding the legacy `Player.team_code`, and `remove_member` clears the matching `Player.team_code`.
- `set_member_role`: only the captain can grant coach. `decide_join_request` requires a boolean.
- Deletion cascade: comments, reports, idempotency records, the CommunityField uploader, and team ownership are removed or unset. `ContentReport.target_id` is `null=True`, so nulling it is safe.
- Report fields are type-checked. Replay of a hidden comment returns 410. The team code is hidden in blocks and export once the device has left.
- Contract notes, not bugs: uploads tagged with a team the device is not a member of now return 200 with `untagged_sessions` instead of 400 or auto-join, so new V1-only installs no longer build legacy teams. `decide_join_request` with a non-boolean `accept` is now 400 instead of a decline. Confirm the shipped iOS clients send a JSON boolean.
