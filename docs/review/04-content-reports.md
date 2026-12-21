# Review: `feature/claude_cli_s04-content-reports`

**Scope: line-reviewed — `git diff feature/claude_cli_s03-abuse-limits feature/claude_cli_s04-content-reports`**

Files covered: `match_tracks/__init__.py`, `match_tracks/models.py` (`ContentReport`),
`match_tracks/reports.py`, `tests/test_content_reports.py`. Context read (unchanged code):
`match_tracks/memberships.py` (`actor_denial`), `match_tracks/privacy.py` (`delete_device_data`),
`match_tracks/auth.py`, `docs/DEPLOY_RUNBOOK.md`.

What holds up: submitting a report requires `actor_denial` plus the device secret, so a caller
cannot report as another device. `report_id` is server-minted. The list filters take only string
query args, so there is no operator injection. The submit response returns nothing beyond the new
id.

---

### S04-1 — With the shared app key as admin, any install can list every report, see who filed it, and close it
- **Severity:** high
- **Location:** `match_tracks/reports.py:40-44` (`_admin_denial`), `:79-93` (list), `:96-114` (review), `:23-37` (`reporter_device_id`, `note` in output)
- **What's wrong:** "Operator only" here means `principal.admin`. `DEPLOY_RUNBOOK.md` §0 recommends keeping `hi-bob`, the key shipped to every install through CloudKit, in `API_TOKENS` as an admin key. Anyone holding it can `GET /reports` and receive every report with the reporter's device id, free-text note and target. They can also `POST /reports/<id>/review` to mark reports reviewed, which removes them from `?status=open` triage.
- **Failure scenario:** A harasser who was reported pulls the shared key from CloudKit, lists reports filtered by their `team_code`, and learns which teammate's device filed against them. Under `DEVICE_SECRET_DUAL_ACCEPT=1`, a device id plus the admin key is close to impersonation, and the attacker can also look up names via `/teams/<code>`. They then mark the report reviewed so the operator never sees it.
- **Suggested fix:** Gate operator routes on an explicit operator role or label, not on `admin`. For example, keep a separate `OPERATOR_TOKENS` map that excludes the legacy shared key. At minimum, refuse the `legacy-shared` label here.
- **clearly-wrong:** no (it follows from the documented shared-key migration state, but the new route makes the hole worse)

### S04-2 — The deletion cascade does not cover reports, so a deleted device's id and notes are kept indefinitely
- **Severity:** medium
- **Location:** `match_tracks/privacy.py:142` (`delete_device_data`, which does not touch `ContentReport`); `match_tracks/models.py` (`ContentReport.reporter_device_id`, `note`)
- **What's wrong:** `DELETE /devices/<id>` is the compliance path, and it leaves `content_reports.reporter_device_id` and free-text `note` behind. s06 adds block cleanup to the cascade but still skips reports.
- **Failure scenario:** A user deletes their account. The operator's report list still shows their device id and whatever they wrote, which may include names of minors.
- **Suggested fix:** In `delete_device_data`, null out `reporter_device_id`, or set a tombstone, and clear `note` for that device's reports. Open reports can be kept with the identity removed.
- **clearly-wrong:** yes

### S04-3 — Non-string `note`, `target_id` or `team_code` causes a 500
- **Severity:** low
- **Location:** `match_tracks/reports.py:62-75`
- **What's wrong:** `check_strings` only measures values that are already `str`. A dict or list passes through to `ContentReport.save()`, which raises mongoengine `ValidationError` ("StringField only accepts string values", confirmed in the venv). No handler catches it, so the response is a 500.
- **Failure scenario:** `{"target_type":"other","reason":"x","target_id":["a"]}` returns 500 and a Sentry event. With S04-4 this is a cheap way to generate noise.
- **Suggested fix:** Reject non-string or non-null values for these fields with 400.
- **clearly-wrong:** yes

### S04-4 — No membership or target validation and no per-device cap, and the operator list is unpaginated
- **Severity:** low
- **Location:** `match_tracks/reports.py:47-76`, `:88-93`
- **What's wrong:** A device can file unlimited reports about any `team_code` or `target_id`, including teams it does not belong to and targets that do not exist. The only limit is the global write bucket (see S03-1). `GET /reports` returns the whole collection in one response, with no limit or cursor.
- **Failure scenario:** A script files tens of thousands of junk reports. The operator triage list becomes a multi-megabyte response, real reports are buried, and App Review 1.2 response times slip.
- **Suggested fix:** Require that the reporter is a member of `team_code`, when given, and that the target exists. Cap open reports per reporter, for example 20 per day. Add `limit` and `before` paging to `GET /reports`.
- **clearly-wrong:** no

### S04-5 — Tests use the admin key as the operator, so the shared-key case is untested
- **Severity:** info
- **Location:** `tests/test_content_reports.py:65-97`
- **What's wrong:** The operator tests authenticate as `hi-bob`, the shared app key in prod. They pass precisely because of the issue in S04-1, and they would not catch a fix that separates operators from the shared key.
- **clearly-wrong:** no

---

**Count:** critical 0 · high 1 · medium 1 · low 2 · info 1

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S04-1 | high | fixed | e5eb9cf: shared key is never admin (`LEGACY_SHARED_API_KEYS` -> non-admin device principal), operators are `API_TOKENS` only; test_device_auth.py::test_legacy_key_is_never_admin |
| S04-2 | medium | fixed | 9867380: `delete_device_data` deletes the reporter's `ContentReport` rows and nulls `target_id`; tests/test_deletion_cascade.py (lines 63-81) |
| S04-3 | low | fixed | 9867380: reports.py `submit_report` 400s non-string optionals; test_ugc_and_export_hardening.py::test_report_with_non_string_fields_is_400_not_500 |
| S04-4 | low | open | no membership/target validation, no per-reporter cap, `GET /reports` still unpaginated (reports.py `list_reports`) |
| S04-5 | info | superseded | by e5eb9cf: `admin_headers` are real `API_TOKENS` operator keys, shared key tested as non-admin (test_legacy_key_is_never_admin) |
