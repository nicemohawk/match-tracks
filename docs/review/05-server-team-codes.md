# Review: `feature/claude_cli_s05-server-team-codes`

**Scope: line-reviewed — `git diff feature/claude_cli_s04-content-reports feature/claude_cli_s05-server-team-codes`**

Files covered: `config.py`, `docs/CAPTAIN_APPROVED_JOINS.md`, `docs/DEPLOY_RUNBOOK.md`,
`match_tracks/memberships.py`, `match_tracks/privacy.py`, `match_tracks/teams.py`,
`tests/helpers.py`, `tests/test_memberships.py`, `tests/test_privacy.py`,
`tests/test_team_admin.py`, `tests/test_v2_integration.py`, `tests/test_v3_captain_teams.py`.
Context read (unchanged code): `match_tracks/routes.py` (`_ensure_team`,
`_validate_session_team_memberships`, `_upsert_match_from_session`), `match_tracks/models.py`
(`Team`), mongoengine `Document._save_create`.

What holds up: codes come from `secrets.choice` over a 31-symbol alphabet with no ambiguous
characters. Eight characters gives about 39.6 bits, which is ample against join attempts limited
to 10/h per device and 60/h per IP. The uniqueness check covers `code`, `current_code`,
`previous_code` and the grace resolution. Joining an unknown code now returns 404 and creates
nothing. Rotation uses the same generator.

---

### S05-1 — Session upload still creates a team from a client-chosen code and auto-joins the uploader, and that stub can shadow a rotated team's live code
- **Severity:** high
- **Location:** `match_tracks/routes.py:57-66` (`_ensure_team`), `:332-371` (`_validate_session_team_memberships` auto-join), `:407` (`_upsert_match_from_session`); interaction with `match_tracks/memberships.py:34-55` (`canonical_team_code` checks `code=` first)
- **What's wrong:** This branch's stated invariant is that codes are server-generated and no path lets a client pick one. But `POST /devices/<id>/sessions/` with `team_code: "ANYTHING"` from a device with no memberships still creates `Team(code="ANYTHING")` and a membership row. Admin-key uploads hit `_ensure_team` too. `_ensure_team` also checks only `code=`, not `current_code=` or `previous_code=`. If the chosen string equals another team's rotated `current_code`, a stub is created whose primary key is that string. `canonical_team_code` then resolves the real team's advertised code to the stub, because the `code=` lookup wins. Every `/teams/<advertised>/…` read, and the team code on live posts, now goes to the attacker's stub.
- **Failure scenario:** Both parts were confirmed with a scratch test on this branch. (a) A fresh device uploads a session tagged `VANITY`, and `Team(code='VANITY')` plus its membership now exist, so others can join `VANITY`. (b) The real team has `current_code='ROTATEDNEW'`. A fresh device uploads a session tagged `ROTATEDNEW`, and afterwards `canonical_team_code('ROTATEDNEW') == 'ROTATEDNEW'` (the stub). Real members using the advertised code get `not_a_member` on team routes and live posts, which takes the team down until an operator deletes the stub.
- **Suggested fix:** Stop creating teams in `_ensure_team`. Treat an unknown `team_code` on upload as "store without team" or return 400. Resolve tags through `canonical_team_code` before membership checks and storage, and drop the V1 auto-join, or limit it to teams that already exist.
- **clearly-wrong:** yes

### S05-2 — The runbook's "full prod config" drops the shared key that every shipped install uses
- **Severity:** medium
- **Location:** `docs/DEPLOY_RUNBOOK.md:70-78` (new §1b one-liner) vs `:8-22` (§0)
- **What's wrong:** §0 says every install authenticates with `hi-bob` and that removing it from `API_TOKENS` makes every install return 401 until CloudKit is updated. The new "Full prod config in one command" sets `API_TOKENS='{"<NEW_STRONG_KEY>":"operator"}'` with no warning. Someone copying the one-liner performs the hard cut by accident. The same section says the limiter is "≈ 4× per client", but it is per API key, which in practice is shared by all users (see S03-1).
- **Failure scenario:** The operator pastes the one-liner at deploy time, and all users are logged out of the backend.
- **Suggested fix:** Include `"hi-bob":"legacy-shared"` in the one-liner, or add a bold note pointing back to §0. Correct the "per client" sentence.
- **clearly-wrong:** yes

### S05-3 — Removing the "replay returns existing" behavior makes team creation non-idempotent under client retry
- **Severity:** low
- **Location:** `match_tracks/privacy.py:83-97`
- **What's wrong:** Previously a retried `POST /teams` with the same code returned the existing team. Now every retry mints a new team, owned by the same device, with a different code. The iOS client retries on network timeouts. A later commit in the stack (`5538cba`, "Idempotent team create") appears to address this, so it applies only if s05 ships on its own.
- **Failure scenario:** A timeout after the server commits causes the app to retry, leaving the captain with two teams. They share the code from the second, while the first is orphaned and owned.
- **Suggested fix:** Accept a client idempotency key, as the later commit does. Make sure s05 does not deploy without it.
- **clearly-wrong:** no

### S05-4 — `Team.save()` on a primary-key collision silently replaces the existing team
- **Severity:** low
- **Location:** `match_tracks/privacy.py:91-96`; `match_tracks/memberships.py:71-81`
- **What's wrong:** `Team.code` is the primary key. For a new document with `_id` set, mongoengine's `_save_create` does `find_one_and_replace({'_id': pk})` and only inserts if nothing matched (confirmed in the installed mongoengine source). The check-then-save in `generate_unique_team_code` is not atomic. In the vanishingly rare case of a concurrent identical draw, the second create would overwrite the first team's owner, name and consent flag instead of failing. The same mechanism makes the `except NotUniqueError` in `routes._ensure_team` dead code.
- **Failure scenario:** Practically negligible at 31⁸ codes. The point is that the code reads as if a collision would raise, and it does not.
- **Suggested fix:** Use `team.save(force_insert=True)` and retry generation on `NotUniqueError`. Bound the `while True` loop, which spins forever if `TEAM_CODE_LENGTH` is misconfigured to 1–2.
- **clearly-wrong:** yes (`force_insert` is the obvious fix)

### S05-5 — Joining is exact-match and case-sensitive while codes are uppercase
- **Severity:** low
- **Location:** `match_tracks/memberships.py:83-100` (`resolve_join`), `:279-303` (`join_team`)
- **What's wrong:** Server codes are uppercase-only, but `team_code` from the request is not uppercased or trimmed. Before this branch, a mistyped code auto-created a new team. Now it returns `404 team_not_found`. That is better, but a user who types `abcd2345` on a keyboard without autocapitalization gets a misleading "team not found".
- **Suggested fix:** Apply `.strip().upper()` to presented codes for new-format codes. Legacy mixed-case codes need the existing exact match as a fallback.
- **clearly-wrong:** no

### S05-6 — Tests do not cover the remaining client-chosen code path or a collision
- **Severity:** info
- **Location:** `tests/test_privacy.py` (new create-team tests), `tests/test_memberships.py:55-65`
- **What's wrong:** The suite proves that `POST /teams` ignores `code` and that join returns 404 for unknown codes. It does not prove that the invariant holds across ingest: there is no session-upload test (see S05-1) and no forced-collision test for `generate_unique_team_code`, for example by monkeypatching `secrets.choice`.
- **clearly-wrong:** no

---

**Count:** critical 0 · high 1 · medium 1 · low 3 · info 1

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S05-1 | high | fixed | 0780c5c: session upload never creates teams/memberships; test_session_ingest_hardening.py::test_unknown_team_code_creates_nothing and ::test_unknown_code_cannot_shadow_a_rotated_teams_code |
| S05-2 | medium | fixed | e5eb9cf runbook: §0 says never put `hi-bob` in `API_TOKENS`, shared key handled via `LEGACY_SHARED_API_KEYS`; one-liner in §1b is operator-only by design |
| S05-3 | low | fixed | 1db1940: `Idempotency-Key` replay in privacy.py `create_team`; test_idempotency_export.py::test_retry_with_same_key_returns_same_team |
| S05-4 | low | fixed | a9d98b2: `team.save(force_insert=True)` with 5 attempts in privacy.py, `generate_unique_team_code` loop bounded to 1000; test_team_create_and_join_hardening.py::test_code_collision_never_replaces_an_existing_team |
| S05-5 | low | open | memberships.py `join_team`/`resolve_join` still exact-match, no `.strip().upper()` (no `.upper()` on codes anywhere in match_tracks) |
| S05-6 | info | fixed | 0780c5c session-upload tests and a9d98b2 forced-collision test (monkeypatched `generate_unique_team_code`) |
