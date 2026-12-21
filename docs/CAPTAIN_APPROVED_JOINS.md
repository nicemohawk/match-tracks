# Captain-approved joins (design, not built)

Status: proposal. Server-generated codes ship first; this is the next step if a
leaked code still lets strangers in.

## What exists today
- Codes are now server-generated (8 chars, no ambiguous characters) and
  unguessable, but anyone **holding** the code can join.
- `Team.requires_consent` (V3 §7) already holds joins as `JoinRequest` rows until
  a captain accepts (`GET /teams/<code>/requests`, accept/decline). It is opt-in
  per team and was built for minors' consent, not as the default.

## Proposal
Make "captain approves new members" a general team setting, reusing the
`JoinRequest` machinery rather than adding a second queue.

1. **Setting.** Add `Team.join_policy` ∈ `open | approval` (default `open` to keep
   today's behavior). `requires_consent=True` implies `approval`.
2. **Join.** `POST /devices/<id>/teams` with a valid code on an `approval` team
   returns `202 {pending: true}` and creates/keeps one `JoinRequest`. The first
   member still becomes captain immediately (someone has to approve the rest).
3. **Review.** Captain (and coach, if we allow it) lists pending requests and
   accepts/declines. Accept creates the `DeviceTeamMembership` with role
   `player`; decline deletes the request and rate-limits re-requests from that
   device for the team (e.g. 24 h).
4. **Notify.** Requests surface through the existing team poll the app already
   does; no push required for v1.
5. **Expiry.** Pending requests older than 14 days are dropped.
6. **Audit.** Accept/decline write `AuditLog` rows like other captain actions.

## Open questions for Ben
- Default for new teams: `open` or `approval`? (Youth teams likely want `approval`.)
- Can coaches approve, or captains only?
- Should rotating the code also clear pending requests from the old code?

## App impact
The backend already returns `202 {pending: true}` for consent teams and serves
`GET /teams/<code>/requests` + `POST /teams/<code>/requests/<member_id>`. If the
iOS app already handles those for consent teams (check MatchTracker), the client
change is a settings toggle plus reusing that screen.
