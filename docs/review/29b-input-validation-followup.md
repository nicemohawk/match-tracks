# S29 follow-up review (S29-1, S29-2)

- Branch: origin/fix/claude_cli_s29-input-validation-and-leaks (PR #57, rebased onto master 5128140)
- Head SHA: 5ea8165e52a4ac1214add10d2d968d7f23e61957
- Reviewer model: Sonnet 5.5 (claude-sonnet-5-5)
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. pytest tests/ -q` on a detached worktree of the head: 883 passed, 28 deselected.

## Result: no findings

### S29-1 (match_tracks/routes.py:857 `_field_shareable_with`)
- `seeded_origin` is written only in seeding.py:202 (server-side imagery job). `ingest_trained_field` and `merge_observation_into_field` (field_service.py) build/modify rows with explicit kwargs and take no client-supplied flag; the upload payload cannot set it. A user-uploaded single-contributor field has seeded_origin=False, so it stays hidden from other devices.
- Erasure (privacy.py:197-206) keys on the same flag: a sole contributor's erase reverts the pitch to seeded=True and clears outline/contributors, so the public view never keeps a person's data.
- Privacy impact of the confirming device's outline: merge_observation_into_field with observation_count 0 gives the new rectangle full weight, and the device's raw outline fills the seed's `outline=None`. So one device's raw perimeter (GPS precision) becomes public for an already-public imagery pitch. No contributor id, `device_id` or trainer timestamp is exposed (`created_at` stays the seed's; the payload has no device fields). The location is already public via imagery; the residual is the exact walked trace. Accepted, in line with the intent of S28-7; erasure removes it. Not a finding.
- Test covers confirm-then-nearby (tests/test_api.py); the existing seed fixture now sets seeded_origin.

### S29-2 (match_tracks/team_admin.py:184)
- Missing team: `403 {"reason":"not_a_member"}`. Existing team, caller not a member (including a member of other teams): require_member returns the same `jsonify({'reason':'not_a_member'}), 403`. Status and body identical. Only a removed member gets `removed`, and that device already knows the team exists.
- Rate limit: `@device_auth_required` and `@rate_limited('write')` precede the lookup, so both paths spend the same bucket. Code canonicalisation (`canonical_team_code(code) or code`) is the same.
- A device-less caller reaching require_member's "allow" branch is not possible on app routes (the principal always carries a device_id), so no not_captain/already_owned leak.
- Test added to ROUTES in tests/test_team_existence_oracle.py.

### Rebase conflict resolutions
`git diff origin/master <head>` on tests/test_legacy_compat.py, tests/test_seeding.py and docs/BACKEND_DEVICE_REGISTRATION.md is purely additive (no master lines removed): master's S28 content and tests are intact, and S29's additions (registration ignored_keys tests, radius tests, oracle/annotate/nearby/attestation doc paragraphs) are present. Doc text for S29-1 and S29-2 matches the code.
