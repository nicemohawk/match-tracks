# Review: fix/claude_cli_s14c-audit-fixes

- Branch: `fix/claude_cli_s14c-audit-fixes`
- Base: `fix/claude_cli_s14-review-fixes` (7d51596)
- Head SHA: f2de39b92afafd05dbddb4ef974810b558c85ac7
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent reviewer
- Date: 2026-12-21

Scope: match_tracks/*, CI workflow, pytest.ini, tests/integration/conftest.py, docs. I skimmed docs/review/ but did not re-review it.
The unit suite passes (623 passed, 26 deselected at the s16b head). Findings 1–3 were reproduced with a throwaway test, saved at
`/private/tmp/claude-501/s/673147587240/scratchpad/review-new/repro_test.py`. I ran it against the s16b head, so all three still exist at the top of the stack.

## Integration CI job: verdict, it will run the 26 tests
- `.github/workflows/ci.yml` `integration` job: it starts a `mongo:8` service on `localhost:27017`. The health check uses `mongosh`, which the mongo:8 image ships. The job sets `MATCH_TRACKS_TEST_MONGO_URL=mongodb://localhost:27017` and runs `pytest tests/integration -q -m integration`.
- `pytest.ini` has `addopts = -m "not integration"`. The command line's `-m integration` comes after addopts, and with argparse the last `-m` wins. Running `--collect-only -m integration` collects **26 tests**.
- All four modules set `pytestmark = pytest.mark.integration`.
- `tests/integration/conftest.py` behaves as follows:
  - It skips only when the env var is unset. CI sets it.
  - With the var set but the server unreachable, the tests **error**, not skip. I checked this with `mongodb://localhost:1`: the first test errored after the 15 s server selection timeout. A broken service therefore turns CI red instead of passing silently.
  - It replaces the mongomock connection with a real one, runs `ensure_indexes()`, and overrides `app` so the parent fixture's `drop_database('matchdb')` never runs.
  - The root conftest has no autouse fixtures that could interfere.
- I could not run the tests against a real mongod: there is no mongod or docker on this machine. No GitHub Actions run exists yet for these branches.

## Findings

### S14C-1 (high): uploads without a uuid (and field outlines that can't be fitted) are accepted with 200 but stored nowhere
- Location: `match_tracks/routes.py:346` (sessions loop), `:414` (`_upsert_match_from_session` returns when there is no uuid), `:519` and `:527` (fields loop skips entries without a uuid). The field path also loses entries when `field_service.ingest_trained_field` returns `None` for a degenerate outline.
- Cause: the branch stops appending to `Device.sessions` and `Device.fields`. `_EmbeddedSchema.uuid` is optional (`allow_none=True, load_default=None`), and `Session.uuid` is commented "V2", so pre-V2 (2019) clients send no uuid. Those uploads now reach neither `Match` nor `CommunityField`.
  - The response still lists them in `added_sessions` / `added_fields`.
  - The legacy GETs return `[]`.
- Reproduced: a POST of a session without a uuid returned `200`, `added_sessions` had 1 entry, and `GET /sessions/` returned `[]`. The same happened for a field without a uuid.
- Failure scenario: an old app build uploads a match. The server says it was added, but the match is permanently lost. Before this branch it was kept in the embedded list.
- Suggested fix, either of:
  - Mint a server uuid (`uuid4`) for sessions/fields that have none before the Match/CommunityField write, and return it in `added_*`.
  - Reject them with 422 so the client keeps its copy.
  - For degenerate field outlines, store a non-canonical CommunityField row (or an embedded copy) so the legacy GET can still return the upload.
  - Add a regression test for both cases.

### S14C-2 (medium): the canonical `team_code` this branch tells clients to key on stops resolving after rotation, so session tags are silently dropped
- Location: `match_tracks/memberships.py:49-56` (`canonical_team_code`), used without a fallback at `match_tracks/routes.py:400` (`_drop_unauthorized_team_tags`) and `match_tracks/entitlements.py:819` (team-subscription assign).
- The new contract (BACKEND_DEVICE_REGISTRATION.md, "One code pair everywhere") says: "`team_code` (canonical, immutable id; use it as the key)". But `canonical_team_code(team.code)` returns the canonical only while `team.previous_code == team.code` and the grace is active.
  - After two rotations (or 30 days after one), passing the canonical code returns `None`.
  - Path routes survive because they use `canonical_team_code(code) or code`.
  - The session tag path and entitlement assign have no such fallback.
- Reproduced: after two rotations, an active member uploaded a session tagged with the canonical `team_code`. It came back in `untagged_sessions`, so the match is stored untagged and missing from team stats. `GET /teams/<canonical>` still returned 200.
- Failure scenario: an app that follows the new contract and tags uploads with `team_code` silently loses team attribution once a captain rotates the code. Assigning a Team subscription by `team_code` would likewise return `404 unknown_team`.
- Suggested fix: in `_canonical_team_code_exact`, treat `presented == team.code` as resolving to `team.code` for these member-gated paths. Or use the `or code` fallback (or a `Team.objects(code=tag)` lookup) in `_drop_unauthorized_team_tags` and `entitlements.py:819`. Membership/captain checks still gate both. Add a regression test that rotates twice.

### S14C-3 (medium): a declined device learns the team's new join code after a rotation
- Location: `match_tracks/memberships.py:453-466` (the declined rows in `list_teams` use `team_code_pair(team)`). `match_tracks/teams.py:357`: `rotate_code` clears `JoinRequest` rows but not `JoinDecline` rows.
- Reproduced: device X was declined, then the captain rotated the code. `GET /devices/X/teams` returned `{status: "declined", join_code: <new code>, retry_after: 604799}`.
- Failure scenario: rotation is the captain's way to cut off a leaked or abused code ("The old code may have leaked" in `rotate_code`). Exactly the device the captain refused gets the fresh code pushed to it. Once the 7-day cooldown ends it can re-request with the new code, and it can pass the code to others.
- Suggested fix: omit `join_code` from `declined` and `expired` rows, since only active members need the advertised code. Or emit the code the device originally presented. Add a test.

### S14C-4 (low): runbook misstates how mongoengine handles a changed TTL; rollback after collMod is not covered
- Location: `docs/DEPLOY_RUNBOOK.md:150`, together with `match_tracks/models.py` (JoinRequest TTL changed from 14 to 30 days).
- The runbook says mongoengine "never changes an existing one". In fact `ensure_indexes` calls `create_index` with the same key and different options, which raises `IndexOptionsConflict` (code 85) on the first access to the collection.
  - If the collMod step is skipped, every JoinRequest query (join, list teams, requests) returns 500.
  - Rolling back to a 14-day build after the collMod hits the same conflict.
- Low because JoinRequest may not be deployed in prod yet.
- Suggested fix: reword the runbook to say the step is mandatory, failing to run it causes 500s, and a rollback needs the reverse collMod. Alternatively set `auto_create_index: False` for this model and manage the index in a migration.

## Checked, no issue found
- Team events: `team_features_summary` gates `note` and `coach_label` correctly; the membership check comes first.
- `list_teams`: expired rows (14 to 30 days) are shown as `expired`, and `join_team` deletes an expired row before inserting a new one, so the unique index does not block a re-request.
- `team_code_pair` is added to the responses the docs list.
- Integration `clean_database` / `app` fixtures do not drop `matchdb` on a real server.
