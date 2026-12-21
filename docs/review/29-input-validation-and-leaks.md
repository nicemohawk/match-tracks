# Security review: S29 input validation and leaks

- Branch: `origin/fix/claude_cli_s29-input-validation-and-leaks`
- Base: `origin/master` (ce44dcfdf174ec02bb879fc3c0ce2428b93cfa93)
- Head: 16260176036a2ce252510a3cd06784274268e9a3
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), independent (did not write the change)
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` on a detached worktree at head gave **842 passed, 28 deselected**. Two throwaway repro tests (below) passed, which confirms both findings. They were deleted and the worktree removed afterwards.

## Findings

### S29-1: Medium. Imagery-seeded public fields disappear from `/fields/nearby` once one device confirms them
- `match_tracks/routes.py:844-853` (`_field_shareable_with`) together with `match_tracks/field_service.py:155-156` (`canonical.seeded = False` on any real observation).
- Scenario: the seeding job creates a public pitch (`seeded=True`, `contributing_device_ids=[]`), and every device sees it. Device A then plays or trains there. `merge_observation_into_field` sets `seeded=False` and `contributors=[A]`, so the field now counts as single-contributor and private, and it vanishes for every other device. Because a public pitch drops off the map, a watcher also learns that exactly one device has used it. The new test `test_seeded_fields_are_shown_to_every_device` covers only the unobserved seeded case.
- Repro (passed at head): save a seeded `CommunityField`; viewer B's GET `/fields/nearby` returns 1 field. Trainer A POSTs `/devices/<A>/fields/` with an outline at the same spot. The stored field is now `seeded=False, contributors=[A]`, and B's GET returns `[]`.
- Fix: record where the field came from in a flag that is never cleared (for example `from_imagery=True`, set in `seeding.py:166-180` and left alone by `merge_observation_into_field`). Treat that flag as public in `_field_shareable_with`. Add a regression test: a seeded field observed by one device stays visible to other devices.

### S29-2: Low. `POST /teams/<code>/claim` still answers whether a team exists
- `match_tracks/team_admin.py:183-184`: `404 unknown_team` for a missing team, but `403 not_a_member` from `require_member` for an existing team the caller is not in.
- Scenario: the branch removes the existence oracle from 20+ team routes and points to the join route as the only remaining oracle. Join is throttled per device and per IP by `join_rate.join_allowed`. Claim is behind the general `write` limiter only, so it is a cheaper oracle than join. That undoes most of the value of the change. The docs (`docs/BACKEND_DEVICE_REGISTRATION.md`) say claim is "not changed here", so the gap is known but still open.
- Repro (passed at head): with team `CLAIMREAL` holding no membership for outsider D, POST `/teams/CLAIMREAL/claim` as D returns `403 {"reason":"not_a_member"}`, and POST `/teams/CLAIMNONE/claim` returns `404 {"reason":"unknown_team"}`.
- Fix: `if team is None: return jsonify({'reason': 'not_a_member'}), 403`. Add `('post', '/teams/{code}/claim', None)` to `ROUTES` in `tests/test_team_existence_oracle.py` and update the docs line.

## Checked, no finding

1. **JSON operator injection sweep** (every `json_data.get`/`body.get` across `match_tracks/*.py` traced to `.objects(...)` and raw `find*` calls):
   - `join_team` / `canonical_team_code` / `resolve_join` pass the value through `str()` in `_presented_code_variants`.
   - These already reject non-strings: `reports.py`, `blocks.py` `member_id`, `transfer_subscription` / `operator_reassign_payer`, `put_device_player`, `events` annotation, and `_drop_unauthorized_team_tags`.
   - These pass the value through `str()` first: session and event ids (`_event_id`, `_split_off_*`, `_upsert_match_from_session`) and `set_member_role` (whitelist).
   - `_consume_challenge` passes a raw `challenge` to `find_one_and_delete`. A dict gets there only when `ATTEST_ALLOW_UNVERIFIED` is on (non-prod), and the query is limited to the caller's own device_id, so I did not raise it.
   - `resolve_field_uuid(session_dict['field_uuid'])` given a dict raises AttributeError (500), not an injection.
   - No uncovered route found.
2. **Existence leak elsewhere:**
   - Reason strings match between a missing team and a non-member of an existing team on every changed route: `not_a_member`, `not_captain`, `not_allowed` and `not_team_owner` all come from the same gate the existing-team path uses. Events, live and formation never checked existence.
   - `/join/<code>` renders the code without a lookup, so it is not an oracle.
   - Join's 404 is intentional and documented.
   - Residual timing gap: the missing-team path skips the 2+ membership queries. That is a small, noisy signal, much weaker than join or claim, so it is not a finding.
   - A caller with no X-Device-ID still gets 200 vs 403 because `require_member` allows unknown membership. That predates this branch (legacy V3 §0).
3. **Nearby rule:**
   - Alias stubs are excluded (`merged_into=None`). Contributors live on the canonical row.
   - A missing (`None`) contributors list and an empty one are both handled by `or []`. Erasure drops the device from the list, so the field correctly falls back to private or hidden.
   - The caller check uses `effective_device_id()`, the authenticated device, not a query parameter.
   - The seeded case is wrong after confirmation; see S29-1.
   - Note: the two-device threshold counts device ids, so one person with two App-Attested installs who knows roughly where the field is could unlock another person's outline. That is a design limit, not a bug.
4. **Attestation logging:** every `AttestationError` reason is a fixed string or an exception class name (`attest.py:116-450`). The log line holds only the path device id, and only after the device's own challenge was consumed. No key, attestation, challenge or secret material is logged.
5. **Contract and test intent:**
   - Changed tests flip 404 to 403 and narrow the nearby visibility test. Their intent is kept and documented in `BACKEND_DEVICE_REGISTRATION.md` and `team-management-contract.md`.
   - `POST /devices/` drops nested sessions and fields, but master already never persisted them beyond `Device`. The additive `ignored_keys` is documented.
   - Seed `radius_m`: the cap and 400 reasons are documented, and `0`/omitted still means the default.
   - No undocumented iOS-visible change found apart from the S29-1 side effect: seeded pitches vanish after a first observation.
