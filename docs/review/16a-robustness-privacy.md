# Review: fix/claude_cli_s16a-robustness-privacy

- Branch: `fix/claude_cli_s16a-robustness-privacy`
- Base: `fix/claude_cli_s14c-audit-fixes` (f2de39b)
- Head SHA: 5ca23622d32ff870e06342facb03dc84357f11a4
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent reviewer
- Date: 2026-12-21

Scope: blocks.py, observability.py, privacy.py, routes.py, teams.py and the doc change. The unit suite passes at the top of the stack.

## Findings

### S16A-1 (low): Sentry events still carry the request URL, which includes join codes and device ids
- Location: `match_tracks/observability.py:78-89` (`_scrub_sentry_event`).
- The branch moves the request log to route templates so that "team join codes stay out of the logs". But the Sentry scrubber only removes `cookies`, `data` and `query_string`. `event['request']['url']` (for example `https://…/teams/ABC234/stats` or `/devices/<id>/…`) is still sent to the third party.
- Failure scenario: any 500 on a team route ships the live join code to Sentry. Anyone with Sentry access can then join approval-free (`open`) teams.
- Suggested fix: in `_scrub_sentry_event`, replace `request_data['url']` with the route template (`flask.request.url_rule.rule` when available) or drop it.

## Checked, no issue found
- `_json_body_value`:
  - A missing or malformed body, or one that is not an object, gives 400.
  - A non-list `sessions`/`fields` value either goes through `SessionSchema.load(many=True)` and gets 422, or is handled by the `isinstance` guards before it.
- `_parse_timestamp` returns None on bad input. `get_team_stats` gives `400 invalid_since`. The other modules' parsers were already tolerant.
- `decide_join_request`: the request is claimed by `delete() != 1` before any membership or decline write. A concurrent second decision, or a rotation that cleared the row, gets 404, so no stale admit is possible.
- Block create: the `NotUniqueError` fallback relies on the unique (blocker, blocked_member_id) index, which exists. Unblock deletes every row for the blocked device, scoped to the blocker, which matches the documented intent. `blocked_device_id` is `required=True`, so there is no None-wildcard delete.
- Request log: no IP. `route` is the template, or None for unmatched requests.
- Sentry: `include_local_variables=False` and `max_request_body_size='never'` are valid sentry-sdk options.
- Erasure route without `rate_limited`: auth and actor checks still apply, and after erasure the secret is gone, so repeated calls get 403.
