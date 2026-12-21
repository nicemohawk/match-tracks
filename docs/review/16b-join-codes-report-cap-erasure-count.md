# Review: feature/claude_cli_s16b-join-codes-report-cap-erasure-count

- Branch: `feature/claude_cli_s16b-join-codes-report-cap-erasure-count`
- Base: `fix/claude_cli_s16a-robustness-privacy` (5ca2362)
- Head SHA: c23ae7b0f0855a63597b113a8312fda712385c17
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent reviewer
- Date: 2026-12-21

Scope: memberships.py (code variants), team_admin.py, reports.py, privacy.py, models.py and the docs. Unit suite at this head: 623 passed, 26 deselected.

## Authorization with rotated codes: holds
- `patch_team` and `delete_team` now resolve `canonical_team_code(code) or code` and then call `owner_denial(team)`. That compares `team.owner_device_id` with the authenticated device, so it does not depend on which code was presented.
  - The current code, the previous code during its grace, the canonical code, and lower-case forms all reach the same team.
  - All of them still need the owner.
- `claim_team` now calls `require_member(team.code)` with the canonical code. Before, it used the presented code, which for a rotated code would have checked membership against the wrong key and denied a real member. The fix is correct.
- In `resolve_join`, an as-typed match returns before the upper-cased retry, and so does a `rotated` result. Codes rotated away are still refused, and a lower-case variant cannot reach a different team.
- The upper-cased retry does not shrink the brute-force space, because minted codes are already upper case.

## Findings

### S16B-1 (low): the report cap counts first and inserts later, so concurrent requests can exceed 20 a day
- Location: `match_tracks/reports.py:52` (`recent_reports.count()`), with the insert later in `submit_report`.
- Failure scenario: a device at 19 reports sends N parallel `POST /devices/<id>/reports`. All of them see a count of 19 and all are stored. Only the per-minute write limiter bounds the overshoot, and on multiple workers that limiter is per process.
- Impact: operators receive more reports than intended. No data is exposed.
- Suggested fix: accept as a soft cap and document it, or enforce it atomically with a per-device daily counter document (`find_one_and_update` with `$inc` and a `$lt` guard).

## Not introduced here, still present at this head
- S14C-2 (the canonical `team_code` is rejected for session tags and entitlement assign after rotation) is untouched by the case-insensitivity change. It is reproduced at this head; see `14c-audit-fixes.md`.

## Checked, no issue found
- `deleted_team_events`: `MatchEvent.objects(device_id=…, team_code__nin=[None, '']).delete()` returns the count. The remaining events are deleted on the next line, so total deletion is unchanged.
- The new `ContentReport` index `('reporter_device_id', 'created_at')` builds as a valid compound spec in mongoengine 0.29.3.
- `Retry-After` stays positive: the oldest report in the window has `created_at > window_start`.
- The report `team_code` is canonicalized, with a fallback to the raw value. The admin list filter is canonicalized the same way.
- `_presented_code_variants` stringifies non-string input instead of raising.
