# Review: `fix/claude_cli_s01-launch-security`

**Scope: line-reviewed — `git diff chore/claude_cli_s00-ci fix/claude_cli_s01-launch-security`**

Files covered: `Pipfile`, `README.md`, `config.py`, `docs/BACKEND_DEVICE_REGISTRATION.md`,
`docs/DEPLOY_RUNBOOK.md`, `match_tracks/__init__.py`, `match_tracks/auth.py`,
`match_tracks/privacy.py`, `match_tracks/routes.py`, `tests/test_legacy_compat.py`,
`tests/test_v2_integration.py`. Context read (unchanged code): `match_tracks/memberships.py`
(`actor_denial`, `reassign_captain`), `match_tracks/models.py`.

What holds up: an unset or unknown `ENV` now stops the boot. Before this change it fell
through to `DevelopmentConfig`, which turns on `DEV_ACCEPT_ANY_API_KEY`, so every key was
accepted as admin. The prod guard runs after the instance config loads, so values from
either the env or `instance/config.py` satisfy it. Malformed `API_TOKENS` JSON raises at
import. The hard-coded `hi-bob` default is gone from code.

---

### S01-1 — The device read routes and `DELETE /devices/<id>` only block callers with no key; the shared app key (admin) still opens them for any device
- **Severity:** high
- **Location:** `match_tracks/routes.py:197`, `:248`, `:426` (new `actor_denial` gates); `match_tracks/memberships.py:211-218` (`actor_denial` passes any admin); `docs/DEPLOY_RUNBOOK.md:16-22` (recommends keeping `hi-bob` in `API_TOKENS`)
- **What's wrong:** `actor_denial` returns `None` for any admin principal. The runbook says the iOS app's CloudKit-distributed shared key is `hi-bob`, and its recommended path keeps it in `API_TOKENS` as an admin key. Anyone who pulls that key from the app's public CloudKit record can call `GET /devices/<any>/sessions/` and `/fields/` (full GPS tracks), `GET /devices/<any>/`, and `DELETE /devices/<any>` (irreversible wipe of another user's data). Before this branch the reads needed no key at all. Now they need a key that every install already has.
- **Failure scenario:** An attacker extracts the shared key and learns a victim's device UUID (from a log, a shared screenshot or a support ticket). They then download that child's match tracks or delete their account data.
- **Suggested fix:** Land the shared-key demotion with this branch, or at minimum treat `DELETE /devices/<id>` as device-only and not admin-passable through `actor_denial` while the shared key is admin. Don't ship the "keep `hi-bob` as admin" runbook option without the demotion.
- **clearly-wrong:** no. The docs acknowledge it as a migration step, but the runbook's recommended path leaves the hole open in production.

### S01-2 — The deletion cascade leaves the device id in several collections
- **Severity:** medium
- **Location:** `match_tracks/privacy.py:133-207`
- **What's wrong:** After `DELETE /devices/<id>`, these still hold the deleted device id:
  - `Team.owner_device_id`: ownership is never cleared or reassigned. `reassign_captain` handles only membership roles. `PATCH`/`DELETE /teams/<code>` (owner-gated) become admin-only for that team. If the same IDFV comes back (vendor id reused after reinstall while another app from the vendor stays installed), it silently regains ownership.
  - `CommunityField.device_id` ("original uploader", `models.py:145`): only `contributing_device_ids` is scrubbed.
  - `MatchComment.author_device`: tombstoned by name, but the id is kept.
  - `AuditLog.actor_device`: retained until the 90-day TTL. This may be acceptable as an audit record; say so explicitly.
- **Failure scenario:** A compliance deletion ("delete everything about my child's device") returns 202 but leaves the identifier linked to the team ownership, field uploads and comment rows. The team owner is also orphaned.
- **Suggested fix:** Clear or reassign `Team.owner_device_id` for teams owned by the device, null out `CommunityField.device_id`, and null out `MatchComment.author_device` while tombstoning. Document that `AuditLog` is kept on purpose.
- **clearly-wrong:** yes for `Team.owner_device_id` and `CommunityField.device_id`. No for `AuditLog` (retention policy).

### S01-3 — `MatchEvent` deletion by author removes rows from team timelines
- **Severity:** low
- **Location:** `match_tracks/privacy.py:173`
- **What's wrong:** `MatchEvent.device_id` is the author of an event on a team timeline (`models.py:199`). Deleting by author removes those events from shared team history, including any `coach_label` another member wrote on them. That differs from comments, which are tombstoned and kept.
- **Failure scenario:** A player deletes their device, and the coach's annotations on that player's goals disappear from the team timeline.
- **Suggested fix:** Decide deliberately between deleting the events and anonymising them (`device_id=None`, keeping kind and time). If anonymising, match the comment tombstone behaviour.
- **clearly-wrong:** no (product decision).

### S01-4 — `ENV=dev` still opens every key as admin, and nothing stops a deployed host from running with it
- **Severity:** low
- **Location:** `match_tracks/__init__.py:19-23`, `config.py:40-45`, `match_tracks/auth.py:32-42`
- **What's wrong:** Failing closed covers an unset `ENV` only. `ENV=dev` on a staging or prod host (a copy-paste from `scripts/dev-server.sh` or the README) gives the any-key-is-admin mode silently. The only signal is a single logger warning.
- **Failure scenario:** A staging dokku app is configured with `ENV=dev` and exposed publicly. Every request with any `APIKey` header is admin.
- **Suggested fix:** In dev mode, also require that the bind host is loopback, or that `MONGODB_HOST` is local, before enabling `DEV_ACCEPT_ANY_API_KEY`. Or refuse dev mode when `MONGO_URL` is set.
- **clearly-wrong:** no.

### S01-5 — `DEVICE_API_KEYS` values from the env are not normalised
- **Severity:** low
- **Location:** `config.py:5-18`, `:37`; consumed at `match_tracks/auth.py:68-70`, `:105-108`
- **What's wrong:** `effective_device_id` compares the lowercased `X-Device-ID` header with the raw map value. An uppercase UUID in the env JSON makes every request from that device fail `actor_denial` with `not_your_device`. Non-string values aren't rejected either.
- **Failure scenario:** An operator pastes `{"key":"ABCD-…"}`, and the device gets 403 on every device route.
- **Suggested fix:** Lowercase and validate the values in `_json_env` (or in `ProductionConfig`) for `DEVICE_API_KEYS`.
- **clearly-wrong:** yes.

### S01-6 — Admin token lookup isn't constant-time, and key strength isn't checked
- **Severity:** info
- **Location:** `match_tracks/auth.py:64-70`, `match_tracks/__init__.py:31-38`
- **What's wrong:** `token in admin_tokens` is a dict lookup, so the timing leak is negligible. The boot guard accepts any non-empty dict, including `{"hi-bob": …}` alone.
- **Suggested fix:** Optionally warn at boot when a known-weak or legacy key is present in prod.
- **clearly-wrong:** no.

---

**Count by severity:** critical 0 · high 1 · medium 1 · low 3 · info 1


## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S01-1 | high | fixed | e5eb9cf: `device_auth_required` (`auth.py`) never admits an admin key and `actor_denial` (`memberships.py:268`) matches only the authenticated device; `test_device_auth.py::test_admin_key_alone_is_401_on_app_routes` (covers device GETs and `DELETE /devices/<id>`); runbook §0 says never put `hi-bob` in `API_TOKENS`. |
| S01-2 | medium | fixed | 9867380: `privacy.py:204-209` nulls `CommunityField.device_id` and unsets `Team.owner_device_id`, deletes authored comments, keeps `AuditLog` on purpose (comment `privacy.py:269`); `test_deletion_cascade.py::test_owned_team_becomes_unowned_and_captaincy_passes_on`, `::test_community_field_keeps_geometry_but_loses_the_uploader`, `::test_authored_comments_are_deleted_but_others_stay`, `::test_audit_log_rows_are_kept`. |
| S01-3 | low | open | Product call, no decision recorded: `privacy.py:230` still deletes `MatchEvent` rows by author (integration test `test_deletion_cascade.py:107` asserts count 0), so coach labels on the deleted device's events go with them. |
| S01-4 | low | fixed in s14c-1 (pending) | `ENV=prod` already hard-disables dev accept-any (`auth.py:dev_accept_any_key_enabled`, `test_dev_mode_hard_disabled_under_prod_env`), but `DevelopmentConfig` still defaults it on (`config.py:105`); s14c-1 turns it off by default. |
| S01-5 | low | open | `config.py` `_json_env` still does not lowercase or type-check `DEVICE_API_KEYS` values and `auth.py` compares the raw value; now only reachable in the dual-accept legacy window. |
| S01-6 | info | not a bug | Dict lookup, negligible timing leak (reviewer agreed); `hi-bob` no longer exists in code (`grep` of `match_tracks/` and `config.py` is empty, only test fixtures and runbook text). Optional weak-key boot warning not added. |
