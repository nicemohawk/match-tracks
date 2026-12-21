# Review: `feature/claude_cli_s06-ugc-moderation`

**Scope: line-reviewed — `git diff feature/claude_cli_s05-server-team-codes feature/claude_cli_s06-ugc-moderation`**

Files covered: `match_tracks/__init__.py`, `match_tracks/blocks.py`, `match_tracks/comments.py`,
`match_tracks/events.py`, `match_tracks/models.py` (`MatchEvent`/`MatchComment` hide fields,
`DeviceBlock`), `match_tracks/privacy.py`, `match_tracks/reports.py`,
`tests/test_ugc_moderation.py`. Context read (unchanged code): every reader of
`MatchComment`/`MatchEvent` and every serializer returning `note`, `coach_label` or `events`
(`comments.py`, `events.py` ingest and reconcile, `routes.py` `_match_detail` and team stats,
`teams.py` matches, members, lineup and next, `live.py`), and `privacy.delete_device_data`.

What holds up: a hidden event stays hidden across live re-sends and authoritative reconcile.
Both upsert by `event_uuid` and never touch `hidden_at`. The two list endpoints for this content,
`GET /matches/<uuid>/comments` and `GET /teams/<code>/events`, filter on `hidden_at=None` and on
the caller's blocks. The `after` cursor cannot surface a hidden comment's body. `Match.events`
(raw notes) is only served to the owning device (`_match_detail` behind `actor_denial`); team
routes only count goals and assists from it. Blocks resolve `member_id` to a device server-side,
never return the device id, and are deleted in both directions on device deletion. Block routes
require the actor and the device secret.

---

### S06-1 — Hiding content is admin-only, and the shared app key is admin, so any install can censor any team's comments and events
- **Severity:** high
- **Location:** `match_tracks/reports.py:97-121` (`_hide_reported_content`), `:125-153` (`review_report`, gated by `_admin_denial` at `:41-45`)
- **What's wrong:** This extends S04-1 from reading reports to destroying content. With `hi-bob` in `API_TOKENS`, which is the runbook's recommended transition, anyone holding the key can file a report against any comment or event uuid, then `POST /reports/<id>/review {"action":"hide"}`. There is no unhide action, so restoring the content takes a manual DB edit.
- **Failure scenario:** An opposing parent extracts the CloudKit key and hides every goal event and coach note in a rival team's timeline by iterating event ids. Event ids are UUIDs, but any member sees them, and so does anyone who was ever a member.
- **Suggested fix:** Same as S04-1: a dedicated operator credential that excludes the shared key. Also add a `restore` action, or record enough to reverse a hide.
- **clearly-wrong:** no (it depends on the shared-key deployment state, but the outcome is unacceptable)

### S06-2 — Blocking hides only comments and the blocked device's own events; the blocked user's other content still reaches the blocker
- **Severity:** medium
- **Location:** unfiltered read paths: `match_tracks/teams.py:100` (`GET /teams/<code>`, member names), `teams.py:569` (`GET /teams/<code>/matches`, per-player rows and names), `live.py:131` (`GET /teams/<code>/live`, names and positions), lineup/next GETs in `teams.py` (names typed by the coach); `events.py:227-228` (`coach_label` written *by* a blocked coach on someone else's event is still shown); `blocks.py:1-6` (the docstring claims all teammate-content read paths use it)
- **What's wrong:** App Review 1.2 expects blocking an abusive user to remove their UGC from the blocker's view. Player display names are free text, and `team_member` is an accepted report type, yet they appear unfiltered on four endpoints. `MatchEvent` does not record who wrote `coach_label`, so an abusive coach's annotations cannot be filtered at all.
- **Failure scenario:** A player blocks a teammate whose display name is a slur. The name still appears in the roster, the live view and the match list, and abusive coach labels on the player's own events stay visible.
- **Suggested fix:** Decide the scope explicitly. At minimum, mask the name, for example "Blocked member", for blocked device ids in members, matches, live, lineup and next. Add `coach_label_by_device` on annotate and filter it in `get_team_events`.
- **clearly-wrong:** no (a product scope decision, but the docstring promises more than the code does)

### S06-3 — Hiding an annotation is permanent for that event, so later legitimate labels are suppressed too
- **Severity:** low
- **Location:** `match_tracks/events.py:227` (render check), `:269` (`annotate_event` overwrites the label but leaves `coach_label_hidden_at` set)
- **What's wrong:** `coach_label_hidden_at` hides whatever label the event carries now, not the specific text that was reported. A coach who rewrites the label gets a 204, and the new text never shows.
- **Failure scenario:** An operator hides "useless" on event X. The coach later writes "great run", which is invisible to everyone with no error.
- **Suggested fix:** Clear `coach_label_hidden_at` when the label changes, or store the hidden text and compare against it.
- **clearly-wrong:** no

### S06-4 — Replaying a comment id returns a hidden comment's body
- **Severity:** low
- **Location:** `match_tracks/comments.py:143-150`
- **What's wrong:** The idempotent-replay branch returns `_comment_json(existing)` without checking `hidden_at`. It requires the same match and entitlement, so in practice only someone who already saw the id can use it.
- **Failure scenario:** The author's client replays its outbox after moderation and shows the moderated text again, which is confusing. A member who scraped ids before the hide can also re-read hidden text.
- **Suggested fix:** If `existing.hidden_at` is set, return `{"reason": "hidden"}` with 410, or return the comment with `body` blanked.
- **clearly-wrong:** yes

### S06-5 — `create_block` accepts any `member_id`, including from teams the blocker never shared, and echoes that team's internal code
- **Severity:** low
- **Location:** `match_tracks/blocks.py:55-71`, `:33-38` (`_block_json` returns `team_code`)
- **What's wrong:** There is no check that the blocker is, or was, a member of `membership.team_code`. The response returns the internal immutable `code`, not `advertised_code`. That code is a join credential for any team that has never rotated, and it is inconsistent with every other route, which returns advertised codes. Combined with the 404 `member_not_found`, it works as an existence oracle. Member ids are random UUIDs, so exploitation needs a leaked member id, for example from a former team.
- **Failure scenario:** A user removed from team T keeps a member id they saw there. Blocking it returns T's internal code. If T has not rotated, they can rejoin with it.
- **Suggested fix:** Require that the blocker shares (or shared) the team. Return `advertised_code`, or drop `team_code` from the response.
- **clearly-wrong:** yes (internal code vs advertised code)

### S06-6 — Concurrent duplicate block requests can 500, and per-member rows confuse unblocking
- **Severity:** low
- **Location:** `match_tracks/blocks.py:61-71`; `models.py` `DeviceBlock` unique index `(blocker_device_id, blocked_member_id)`
- **What's wrong:** The check-then-insert has no `NotUniqueError` handling, so a double tap can produce a 500. Blocks filter by *device* but are keyed and removed by *member id*. If the blocker blocked the same person via two teams, unblocking one leaves the filter in place, so "unblock" appears not to work.
- **Suggested fix:** Catch `NotUniqueError` and return the existing row. On unblock, remove all rows for that `blocked_device_id`, or key blocks by device.
- **clearly-wrong:** no

### S06-7 — The cascade still leaves the deleted device's reports and moderation stamps behind
- **Severity:** info
- **Location:** `match_tracks/privacy.py:147-148`
- **What's wrong:** The block cleanup is correct. `ContentReport.reporter_device_id` and `note` are still retained; see S04-2. `hidden_by` stores the operator label, not a device, so no cleanup is needed there.
- **clearly-wrong:** no

### S06-8 — Tests do not cover the paths most likely to leak
- **Severity:** info
- **Location:** `tests/test_ugc_moderation.py`
- **What's wrong:** No test covers comment-id replay after a hide (S06-4), a hidden event surviving a live re-send or reconcile (this holds today, but nothing locks it in), unblocking after blocking via two teams (S06-6), or the unfiltered roster, matches and live reads (S06-2). `test_block_filters_for_blocker_only` checks only comments and events, so it does not support the blocks docstring's claim about all read paths.
- **clearly-wrong:** no

---

**Count:** critical 0 · high 1 · medium 1 · low 4 · info 2

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S06-1 | high | fixed | e5eb9cf: operators are `API_TOKENS` keys only, shared key never admin (test_legacy_key_is_never_admin); no `restore`/unhide action was added |
| S06-2 | medium | deferred | product call (block scope) |
| S06-3 | low | open | events.py:231 still hides on `coach_label_hidden_at`; `annotate_event` does not clear it when the label changes |
| S06-4 | low | fixed | 9867380: comments.py replay of hidden comment no longer returns body; test_ugc_and_export_hardening.py::test_replaying_a_hidden_comments_id_does_not_return_its_body |
| S06-5 | low | fixed | 9867380: blocks.py `_block_json` returns the advertised code only to active members; tests ::test_block_response_shows_the_advertised_code_only_to_active_members, ::test_block_of_a_foreign_members_id_reveals_no_team_code (any-member-id existence oracle remains) |
| S06-6 | low | open | blocks.py `create_block` still has no `NotUniqueError` handling; `delete_block` still removes one per-member row only |
| S06-7 | info | fixed | 9867380: cascade deletes the reporter's `ContentReport` rows; tests/test_deletion_cascade.py |
| S06-8 | info | open | replay-after-hide test added (9867380); still no test for hidden event surviving live re-send/reconcile, two-team unblock, or roster/matches/live reads |
