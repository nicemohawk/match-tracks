# Review: fix/claude_cli_s32-json-bodies-and-small-fixes

- Branch: `origin/fix/claude_cli_s32-json-bodies-and-small-fixes`
- Base: `origin/master`
- Head SHA: `7b80b630efe29cc6413cef5311de16ce91fba628`
- Reviewer model: Claude Opus 5.5 (`claude-opus-5-5`), independent reviewer
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` gives **1094 passed, 28 deselected** in a detached worktree at the head SHA.

## Findings

### S32-1 (Medium): an update to an existing match skips model validation, so a non-dict `stats`/`events`/`track` is stored and breaks the team's reads

- `match_tracks/routes.py:390-392` (`_save_match_record`, update path `owned.update_one(**{f'set__{name}': ...})`)
- **Scenario:** a team member uploads a session normally. They then re-upload the same uuid with `"stats": [1]` or `"events": ["x"]` (or `"track": "str"`, or `stats` with a `$`-prefixed key).
  - On master, `match.save()` raised `ValidationError` ("Only dictionaries may be used in a DictField"). The request got a 500 and nothing was written.
  - On this branch, `update_one` stores the value. mongoengine only validates scalar fields on update operators; `ListField` and `DictField` go through `to_mongo` with no validation.
  - After that, `GET /teams/<code>/stats` raises `AttributeError` (`stats.get` / `event.get`) for every teammate. Formation (`formation.py:331`) and matches played together (`teams.py:566-570`) read the same fields, so they are exposed too. The row stays broken until someone edits it by hand.
- **Reproduced** with mongomock: master's second upload raised ValidationError and the victim's team stats returned 200. On the branch the second upload returned 200 and the victim's team stats raised AttributeError. The insert path still validates (`save(force_insert=True)`), so only re-uploads are affected.
- **Context:** master already has a similar hole. A dict `stats` with a non-numeric value, such as `{"time_on_pitch_s": "x"}`, passes validation on insert and breaks the same endpoint with a TypeError. That is why this is Medium and not High. Still, the branch drops a type guarantee the readers rely on.
- **Fix:** validate before either write, e.g. `candidate = Match(uuid=match_uuid, **field_values); candidate.validate()`, then `update_one`. Better: reject non-dict `stats`/`track` and non-list-of-dict `events` in `payload_limits.check_sessions` with a 400, so the insert path also stops returning 500. Add a regression test that re-uploads `stats: [1]`. Separately, type-checking `stats` values (pre-existing) would close the master-era variant.

### S32-2 (Low, docs/pre-existing): after erasure, a token-less purchase can be claimed by any device; the new L4 text says otherwise

- `docs/BACKEND_DEVICE_REGISTRATION.md` L4 paragraph ("Any other device id is refused `403 account_token_mismatch`"); behaviour in `match_tracks/entitlements.py:763-765` (`_receipt_binding_denial`, `payer is None` gives None).
- **Scenario:** a v4 row whose transaction carries no `appAccountToken` (`claimed_without_token=True`). Before erasure, a second device gets `403 subscription_claimed`. Erasure sets `device_id=None`. Afterwards any device that submits a JWS for that original transaction gets 200 and becomes the payer.
- **Reproduced:** the other device got 403 before erasure and 200 after it, and became the row's `device_id`. The attacker needs an Apple-signed JWS for that transaction, which in practice means the same Apple ID or Family Sharing, so the real-world risk is low. The branch did not change this behaviour, but the new documentation states a guarantee that does not hold for token-less rows.
- **Fix:** qualify the doc ("for a transaction that carries an `appAccountToken`; a token-less row is claimed by the first device to submit it, as for legacy purchases"). Or, if it should not be claimable, make erasure keep a marker that makes `_receipt_binding_denial` refuse token-less claims on erased rows. Add a test pinning whichever is chosen.

## Checked, no finding

- **Every `get_json` site is covered.** The remaining raw calls already handle non-object bodies: `reports.py:95`, `teams.py:734`, `routes.py:126` (`_json_body_value`), and `routes.py:186/255` (non-silent `get_json()` on the device GET/PUT, unchanged).
- **Auth and rate-limit ordering is unchanged.** `json_object()` replaces the old expression in place, inside the view and after the decorators. The 400 fires at the same point as the old 500 (or old missing-field 400 for falsy non-dicts), so it reveals nothing new before auth.
- **`/appstore/notifications`.** A non-object body now gets 400 instead of 500. Apple retries on any non-2xx either way, and Apple never sends a non-object body. This is consistent with the existing `signed_payload_required` 400.
- **`new_events`.** A non-list value is ignored and non-dict items are skipped (`_event_id` guard). OK.
- **Model hooks.** `Match` has no `clean()`, signals or `save()` override. `created_at` is only a default on insert, so it is correctly left alone on update.
- **Losing race.** The Player upsert and `ingest_track_observation` run before the strict insert fails, same as on master. The Player row is the uploader's own (team already limited to its memberships). The extra field observation is a pre-existing minor overcount; no finding.
- **Match erased mid-upload.** If the device's own match is deleted mid-upload (erasure), `update_one` matches 0 rows. The session is then reported as `uuid_taken` instead of being re-created. The reason is slightly misleading, but this is safer than master, which resurrected the row.
- **`/matches` limit clamp.** `max(1, min(limit, 100))` is correct, and a non-numeric value falls back to 20.
