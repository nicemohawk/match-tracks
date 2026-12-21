# Review: s10 — operator team moderation (rename/archive with owner lock)

**Scope: line-reviewed — `git diff feature/claude_cli_s09-device-auth-no-api-key feature/claude_cli_s10-operator-team-moderation`**

Files covered, every line: `match_tracks/models.py`, `match_tracks/team_admin.py`,
`match_tracks/teams.py`, `docs/BACKEND_DEVICE_REGISTRATION.md`, `docs/DEPLOY_RUNBOOK.md`,
`tests/test_operator_team_moderation.py`. Line numbers are at the s10 branch tip.

Lock-bypass sweep: I grepped every write to `Team.name`, `Team.archived` / `archived_at` and every
`Team(...)` construction at s10. The writers are `team_admin.patch_team` (`:76-82`, lock checked
`:70-73`), `team_admin.operator_patch_team` (`:123-132`), `team_admin.delete_team` (`:162-163`,
archive only, which is the locked direction), `teams.put_team` (`:157`, lock checked `:154`),
`privacy.create_team` (new team only) and `routes._ensure_team` (new stub only, `name=None`).
No raw `update(set__name=...)` exists. No path un-archives or renames a locked team without an
operator.

---

### S10-01 — Lock can be overwritten by a concurrent owner save (unconfirmed)
- **Severity:** low
- **Location:** `match_tracks/team_admin.py:58-83` (`patch_team`), `teams.py:154-158` (`put_team`)
- **What's wrong:** The lock check and the write are separate: the code loads the document, checks
  `name_locked_by_operator`, then calls `team.save()`. mongoengine's `save()` on a loaded document
  `$set`s only the changed fields, so an owner request that loaded the team before the operator's
  save writes its `name` after the operator's rename. The lock flag stays `True` (the owner never
  touched it), so the outcome is the abusive name with the lock still set.
- **Failure scenario:** The owner keeps sending `PATCH /teams/<code> {"name": "<slur>"}` in a loop.
  An operator rename that lands between one request's load and its save is overwritten, and the UI
  shows "locked by operator" next to the owner's name. The window is narrow; this is not reproduced.
- **Fix:** Make the owner write conditional:
  `Team.objects(code=..., name_locked_by_operator__ne=True).update_one(set__name=...)`, and treat 0
  modified as `403 name_locked_by_operator`. Do the same for the unarchive path.
- **clearly-wrong:** no

### S10-02 — Operator audit rows attribute the action to a client-chosen device id
- **Severity:** low
- **Location:** `match_tracks/team_admin.py:125`, `:128`, `:134` → `memberships.log_audit`
  (`memberships.py:259`, `actor_device=effective_device_id()`)
- **What's wrong:** On this admin route, `effective_device_id()` returns the unauthenticated
  `X-Device-ID` header (see S09-06). An operator request that carries the header produces
  `operator_team_renamed` rows whose `actor_device` is that device. The real operator appears only
  inside the free-text `detail`.
- **Failure scenario:** A team owner disputes a moderation action. The audit row says their own (or
  another member's) device did the rename.
- **Fix:** Store `actor_device=None` and a structured `actor_operator=<label>` for operator actions.
  Keep `reason` in its own field, not concatenated into `detail`, where a reason containing
  ` operator=...` can forge the label as it appears in the text.
- **clearly-wrong:** yes

### S10-03 — Lock covers only `Team.name`; other owner-controlled text is unmoderated
- **Severity:** info
- **Location:** `match_tracks/teams.py:425` (`lineup.name = name`, coach/captain-writable); `team_admin.py:120-125`
- **What's wrong:** Guideline-1.2 moderation locks the team name, but the team lineup has its own
  free-text `name`, shown to every member, that coaches and captains can set with no operator lock
  or hide path. The operator rename also skips `_valid_team_name` (an empty string is accepted and
  locked).
- **Fix:** Route operator rename through the same name validation. Either add the lineup name to
  the report/hide targets or document it as out of scope.
- **clearly-wrong:** no

### S10-04 — Owner PATCH/DELETE resolve only the canonical code
- **Severity:** info (existed before s10, surfaced by the operator route's different lookup)
- **Location:** `match_tracks/team_admin.py:59`, `:153`, `:173` (`Team.objects(code=code)`) vs
  `:103` (`canonical_team_code(code) or code`)
- **What's wrong:** The operator route accepts a rotated `current_code`. Owner PATCH, DELETE and claim
  return 404 for the code the app actually advertises after a rotation. This is not a lock bypass;
  it fails closed.
- **Fix:** Use `canonical_team_code` in the owner routes too.
- **clearly-wrong:** no

---

Checked with no issues found: the route is `@auth.login_required` plus an explicit `admin` check, so
device, legacy and dev keys cannot reach it (legacy principals live only in `g.device_principal`).
Body validation rejects a non-string name and a non-bool `archived`. `archived: false` correctly
lifts the archive lock, and `unlock_name` is ignored when `name` is also sent (the name is
re-locked). Owner `archived: true` on an operator-archived team is a harmless no-op. Captain `PUT`
checks the lock after the captain check, so non-captains still get `not_captain`. Tests use
`bare_client` for admin calls; the one `client` call on the operator path
(`test_operator_route_rejects_device_credentials`) gets injected device credentials, which is the
intended input there.

**Count by severity:** critical 0 · high 0 · medium 0 · low 2 · info 2

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S10-01 | low | deferred | s10 low-severity race: `patch_team` (`team_admin.py:58`) and `put_team` still load-check-save; unreproduced, later. |
| S10-02 | low | fixed | 8b5192c: `log_audit` writes `actor_device=effective_device_id()` = None for operators and the label in `detail` (`memberships.py:299`); `test_operator_audit_row_ignores_a_spoofed_device_header`. No separate `actor_operator` field and `reason` is still in `detail`. |
| S10-03 | info | deferred | Still open: `operator_patch_team` skips `_valid_team_name` and lineup `name` (`teams.py:469`) has no operator lock; info only, not addressed on this branch. |
| S10-04 | info | deferred | Still open: owner PATCH/DELETE/claim use `Team.objects(code=code)` (`team_admin.py:59`, `:153`, `:173`); fails closed (404), operator route resolves rotated codes (`test_operator_route_resolves_rotated_current_code`). |
