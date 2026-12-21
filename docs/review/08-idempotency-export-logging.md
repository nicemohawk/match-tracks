# Review: s08 — idempotency, device export, request logging, audit, Sentry seam

**Scope: line-reviewed — `git diff feature/claude_cli_s07-attest-dev-aaguid feature/claude_cli_s08-idempotency-export-logging`**

Files covered, every line: `config.py`, `match_tracks/__init__.py`, `match_tracks/memberships.py`,
`match_tracks/models.py`, `match_tracks/observability.py`, `match_tracks/privacy.py`,
`match_tracks/reports.py`. Tests (`tests/test_idempotency_export.py`, `tests/test_observability.py`)
were read for intent, not audited line by line. Line numbers are at the s08 branch tip.

---

### S08-01 — Export gives a removed member the team's current join code
- **Severity:** medium
- **Location:** `match_tracks/privacy.py:275` (`'team_code': advertised_code(team) if team else ...`)
- **What's wrong:** The export walks *every* `DeviceTeamMembership` row, soft-removed ones included,
  and for each one returns `advertised_code(team)`, which is the team's **current** join code.
  `GET /devices/<id>/teams` (`memberships.py:372`) deliberately lists only active memberships, so the
  export is the only place a removed device can learn the current code.
- **Failure scenario:** A captain removes an abusive member and rotates the join code
  (`POST /teams/<code>/code`) to keep them out. The removed device calls
  `GET /devices/<self>/export`, reads the new code under `memberships[].team_code`, and joins again
  from a fresh device id. `join_team` only blocks the old device id (`removed_membership`, l.~311),
  so the rejoin works. It can also pass the code to anyone else.
- **Fix:** Export the code as it was stored on the membership row (`membership.team_code`, the
  canonical code). At minimum, use the canonical code for rows where `removed_at` is set. Join codes
  are a credential, not personal data about the device.
- **clearly-wrong:** yes

### S08-02 — Idempotency scope collapses unrelated callers into `admin:admin`
- **Severity:** low (superseded in s09, where the scope is always `device:<id>`)
- **Location:** `match_tracks/privacy.py:124-131` (`_idempotency_scope`)
- **What's wrong:** When `effective_device_id()` is None, the scope falls back to
  `API_TOKENS.get(principal['key'], 'admin')`. That happens for a device key sent with a mismatched
  `X-Device-ID`, and for any dev-mode "accept any key" principal. Neither key is in `API_TOKENS`, so
  every such caller shares the scope `admin:admin`, and so does any real admin key whose label
  happens to be `admin`.
- **Failure scenario:** Caller A creates a team with `Idempotency-Key: K` and lands in `admin:admin`.
  Caller B, also in `admin:admin` and reusing K (a weak client key generator or a guessed key), gets a
  200 replay of A's team, which includes its join `code`.
- **Fix:** Scope fallbacks on the raw principal key (a hash of it), not its label, and refuse
  `Idempotency-Key` from principals with no identity. Moot after s09.
- **clearly-wrong:** yes

### S08-03 — Sentry seam ships request bodies and stack locals unscrubbed (unconfirmed)
- **Severity:** low (off unless `SENTRY_DSN` is set and `sentry-sdk` is installed; it is not in the Pipfile)
- **Location:** `match_tracks/observability.py:78-106`
- **What's wrong:** `_scrub_sentry_event` strips only request headers and cookies. With
  `FlaskIntegration`, sentry-sdk still attaches the request body, the query string and, by default
  (`include_local_variables=True`), frame locals. The default EventScrubber matches variable names
  exactly, so names like `presented_secret` / `new_secret` / `plaintext` (s09 `auth.py`,
  `memberships.py`) are not in its denylist. A bare `secret` is.
- **Failure scenario:** A Mongo error during `record.save()` in `rotate_device_secret` raises
  after `new_secret` is assigned. Sentry then receives the new plaintext device secret in the frame
  vars, plus attestation and name payloads from the body. I have not confirmed this against a live
  sentry-sdk, because the package is not installed.
- **Fix:** Pass `include_local_variables=False` and `max_request_body_size='never'`, and drop
  `event['request']['data']` / `query_string` in `before_send`. Or scrub a broader denylist with
  `EventScrubber(denylist=[...])`.
- **clearly-wrong:** no

### S08-04 — Request log writes team join codes and client IPs to stdout
- **Severity:** low
- **Location:** `match_tracks/observability.py:49` (`'path': request.path`), `:53` (`remote_addr`)
- **What's wrong:** Paths such as `/teams/<code>/...` and `/join/<code>` carry live join codes, which
  let anyone join the team. The module docstring promises that "secrets are never logged". Every
  line also records `remote_addr` (personal data) next to the device id, which links a device to an
  IP for as long as logs are kept, including after a `DELETE /devices/<id>` erasure.
- **Fix:** Log `request.url_rule.rule` (the route template) instead of the concrete path, or redact
  the `<code>` segment. Document the IP retention, or truncate the address.
- **clearly-wrong:** no

### S08-05 — Audit `actor_device` for operator actions is a client-chosen header
- **Severity:** low
- **Location:** `match_tracks/memberships.py:276` (`actor_device=effective_device_id()`), used by
  `revoke_device_secret` (`:533`) and `review_report` (`reports.py:153`)
- **What's wrong:** On an admin principal, `effective_device_id()` returns whatever `X-Device-ID`
  says. An operator call that carries a device header (or a proxy that adds one) records that device
  as the actor of a revocation or report review.
- **Failure scenario:** An audit row reads "device X revoked device Y's secret" when an operator key
  did it. That misleads incident review, and it survives X's own erasure for 90 days.
- **Fix:** For admin principals, write `actor_device=None` and carry the operator label in a
  dedicated `actor_operator` field, not in free-text `detail`.
- **clearly-wrong:** yes

### S08-06 — Export leaks operator labels; erasure misses the new collections
- **Severity:** info
- **Location:** `match_tracks/privacy.py:298` (`_document_json(report)` includes `reviewed_by`);
  `delete_device_data` (`:155-222`)
- **What's wrong:** (a) Reporters can see the operator label (`API_TOKENS` value) that reviewed their
  report. (b) `IdempotencyRecord` rows (`scope=device:<id>`, 24 h TTL) and the reporter's
  `ContentReport` rows are exported, but `DELETE /devices/<id>` does not remove them.
  (c) The export omits `JoinRequest`, `LiveStatus` and `SeedRequest` rows for the device, which
  the delete does remove. An access request therefore returns less than the server holds.
- **Fix:** Exclude `reviewed_by`. Add `IdempotencyRecord(scope='device:<id>')` and
  `ContentReport(reporter_device_id=...)` to the cascade (or anonymise them). Add the missing
  collections to the export.
- **clearly-wrong:** no

### S08-07 — Idempotent replay ignores the body; a crash can orphan a team
- **Severity:** info
- **Location:** `match_tracks/privacy.py:87-117`
- **What's wrong:** A replayed key returns the original team even if the new body differs (no
  request fingerprint). The team is saved before its `IdempotencyRecord`, so a crash between the two
  leaves an unreferenced team, and the retry creates a second one. The race path, where the loser
  deletes its own team and replays the winner, is correct.
- **Fix:** Store a hash of the body with the record and return 422 on mismatch. Write the record
  first in a "pending" state if orphans matter.
- **clearly-wrong:** no

---

Checked with no issues found: request-id regex and echo (`[A-Za-z0-9._-]{1,128}`, so no header
injection); the request-id hook is registered before `reject_invalid_device_ids`, so early 400s
still get an id; `after_request` runs on 500s; export excludes `DeviceSecret` and the device's own
`device_id` from `player`; the revoke audit row is written after the record is updated.

**Count by severity:** critical 0 · high 0 · medium 1 · low 4 · info 2

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S08-01 | medium | fixed | 9867380: privacy.py export returns `team_code: None` for removed memberships; test_ugc_and_export_hardening.py::test_export_hides_team_code_for_removed_memberships |
| S08-02 | low | superseded | by s09 e5eb9cf: `_idempotency_scope` is always `device:<id>`; test_idempotency_export.py::test_idempotency_scope_is_the_acting_device |
| S08-03 | low | open | observability.py `_scrub_sentry_event` still only strips headers/cookies; `sentry_sdk.init` has no `include_local_variables=False`/body suppression (sdk still not installed) |
| S08-04 | low | open | observability.py still logs concrete `request.path` (join codes) and `remote_addr` |
| S08-05 | low | fixed | 8b5192c: `effective_device_id()` is None for admin principals so audit `actor_device` is None; test_operator_team_moderation.py::test_operator_secret_revocation_audit_has_no_claimed_device |
| S08-06 | info | open | cascade now deletes reports and `IdempotencyRecord` (9867380, tests/test_deletion_cascade.py); export still includes `reviewed_by` and omits `LiveStatus`/`SeedRequest` |
| S08-07 | info | open | privacy.py `create_team` replay still ignores body and saves team before the idempotency record (info, no fix scheduled) |
