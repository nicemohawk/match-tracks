# Review: S24 event ownership (PR #51) and S26 prod/dev guards (PR #52)

- Branches: `origin/fix/claude_cli_s24-event-ownership` (head `b9608983066b4c44be02eeace4f76fb06a11fcd4`), `origin/fix/claude_cli_s26-prod-dev-guards` (head `7b161dcaa16da18c4880ec6e1ad0d9685a19d9b2`)
- Base: `origin/master` `e5a0b35fccf614913daca0e826e2f8efebe073eb` (merge base of both)
- Reviewer model: Claude Opus 5.5 (`claude-opus-5-5`), independent of the authors
- Date: 2026-12-21
- Tests: `ENV=test pytest tests/` on each head in a detached scratch worktree. S24: 739 passed, 26 deselected. S26: 746 passed, 26 deselected.

## S24: event ownership

### S24-1: Low. The ownership check is check-then-write, and a new-row `save()` silently replaces a concurrent insert, so the `NotUniqueError` branch is effectively dead
- Where: `match_tracks/events.py:95-119` (`ingest_live_events`) and `:170-187` (`reconcile_session_events`). `MatchEvent.event_uuid` is the `primary_key` (`models.py:206`).
- Why: mongoengine 0.29.3 `Document._save_create`, when `_id` is set and `force_insert` is false, first calls `find_one_and_replace({_id})` and inserts only if nothing matched. If device A inserts the id after device B's `.first()` returns `None`, B's `row.save()` replaces A's whole document: `device_id` becomes B, and `coach_label` and the moderation fields are wiped. No `NotUniqueError` is raised, so the new `row.device_id != device_id` re-check in the except branch never runs. `NotUniqueError` only comes up when both writers miss the replace and both insert. `reconcile_session_events` has no handler at all.
- Reproduced with a scratch test against the branch head (mongomock):
  - A plain `MatchEvent(event_uuid=X, device_id=B).save()` over A's existing row succeeds and leaves owner B with `coach_label` None.
  - Injecting A's insert between B's read and save inside `ingest_live_events` returns `rejected == []` with owner B.
- Exploitability: low. The attacker has to win a sub-millisecond window and know the victim's client-generated UUID before its first insert. Once the row exists, the check holds. The PR describes this path as covered, which it isn't.
- Fix: insert new rows with `row.save(force_insert=True)`, so a lost race really raises `NotUniqueError`, then keep the existing re-check. Add the same `try/except NotUniqueError` to `reconcile_session_events` (treat the id as `uuid_taken` if the winner is another device, otherwise retry the update). For updates to an existing row, prefer a conditional write, e.g. `MatchEvent.objects(event_uuid=id, device_id=device_id).update_one(...)`, and treat 0 modified as taken. A regression test can monkeypatch the first read to return `None` after a competing insert, as the probe did.

### Checked, no finding
- **Write paths:** across `match_tracks/` and the scripts, the only MatchEvent writes are:
  - `ingest_live_events` and `reconcile_session_events`, now covered;
  - the annotation `row.save()` (`events.py` `annotate_event`), which only sets `coach_label`, is gated by membership and Team features, and is documented as acting on any team event;
  - operator moderation (`reports.py:162`);
  - privacy erasure deletes, filtered by the caller's own `device_id`.

  There are no `update`, `modify` or `update_one` calls.
- **Undo/delete in reconcile** is filtered by `device_id=device_id, provisional=True`, so it can't delete another device's rows. Refused ids aren't added to `uploaded_ids` or `uploaded_dates`, so they don't widen the time window. Nothing else id-keyed runs on them afterwards.
- **`Match.events`** (`routes.py:487`, counted for goals in `routes.py:711` and `teams.py:560`) still stores the full uploaded list, refused ids included. That is the uploader's own match record with no effect keyed by event id, so it isn't a finding.
- **Legacy rows with `device_id` null:** `None != device_id`, so every device is refused, the original author included. That fails closed. No current code path writes a null author: both ingest paths set it, and erasure deletes rather than nulls. Any such rows can only predate the timeline.
- **Device id case** is consistent: the live route uses `str(device_id).lower()` and the session route uses `vendor_identifier.lower()`.
- **Response shapes** match `docs/BACKEND_DEVICE_REGISTRATION.md`: the session POST always includes `rejected_events` (`[]` by default, and `[]` for skipped taken or uuid-less sessions). The live POST returns `200 {"rejected_events": [...]}` only when non-empty, otherwise `204`, and the stale path is unchanged at `200 {"stale": true}`.

## S26: prod/dev guards

### S26-1: Info. `docs/BACKEND_DEVICE_REGISTRATION.md` still offers the rollout window the prod boot now refuses
- Where: `docs/BACKEND_DEVICE_REGISTRATION.md:63-67` ("If a rollout window is needed instead: set `LEGACY_SHARED_API_KEYS` to the old CloudKit key and `DEVICE_SECRET_DUAL_ACCEPT=1`") and the credentials table row at `:11` ("legacy build, rollout only").
- Scenario: an operator follows this doc instead of the runbook. The old CloudKit key is `hi-bob`, and `ENV=prod` with dual-accept on refuses to boot (crash-loop). It fails closed, so this is not a security issue, but it contradicts "the runbook no longer instructs anything the boot refuses".
- Fix: change that paragraph to match the runbook (hard cut only in prod; the rollout window exists only for dev/staging), and mark the table row "dev/staging only".

### Checked, no finding
- **DEVICE_SECRET_DUAL_ACCEPT truthiness:** `config.py:54` parses `('1','true','True')` into a bool. The boot check (`__init__.py:56`) and the runtime `auth.dual_accept_enabled()` (`auth.py:162`) both read that same `app.config` bool, so `yes` or `on` means off at runtime and passes boot. They agree. The instance `config.py` is loaded before the prod checks, so it can't bypass them.
- **ATTEST_ALLOW_DEVELOPMENT:** the only readers are `attest_development_allowed()` (`attest.py:89`), used at `attest.py:423` and `:439`. It returns False when `os.environ['ENV']=='prod'`, whichever source set the flag (Config, instance config or env fallback). `ENV` comes from the same source that `__init__.py` uses to pick ProductionConfig.
- **LEGACY_SHARED_API_KEYS check** works on `_list_env` output for both CSV and JSON forms (covered by tests). It is defence in depth, since legacy keys are only honoured under dual-accept, which prod now refuses.
- **Runbook (`docs/DEPLOY_RUNBOOK.md`):** every remaining instruction is hard-cut. The §1 one-liner sets `DEVICE_SECRET_DUAL_ACCEPT=0` and unsets `LEGACY_SHARED_API_KEYS`, and §5 only verifies.
- **Dev/test:** `scripts/dev-server.sh` still defaults dual-accept to 1 under `ENV=dev`, which the guard doesn't touch. `test_dev_environment_honours_attest_allow_development` passes, and the full suite is green.
