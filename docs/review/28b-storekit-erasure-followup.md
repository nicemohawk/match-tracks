# Review 28b: S28-5/6/7 follow-ups (PR #56)

- Branch: fix/claude_cli_s28-storekit-erasure-hardening
- Range: d70f572..84ad092abd89b50578ec4c733065f3673ca60869
- Reviewer model: Sonnet 5.5
- Date: 2026-12-21
- Tests: full suite on the head, 822 passed, 28 deselected (ENV=test).

## Findings

### S28-1x-1 (low) Seed revert keeps the erased device's fitted rectangle
`match_tracks/privacy.py:~199-207`, with `match_tracks/field_service.py:_weighted_average` and `merge_observation_into_field`.
Scenario: an imagery seed has `observation_count=0`. The first confirmation by device A replaces the seed's rect_center_lat/lon, length, width and heading outright (weight 0 on the old value). Erasing A then reverts the row, but the update does not set `rect_*` back, so the row keeps the rectangle fitted from A's outline or track. The row is within `rects_match_same_field` tolerance of the public seed, so this is a place that imagery already showed and the leak is small. It is still derived from the device's data.
Fix: either accept it and say so in the review record, or store the original seed rectangle (`seed_rect_*`) at creation and restore it in the revert.

### S28-1x-2 (info) Seeds confirmed before this change have no `seeded_origin`
Pitches seeded and confirmed before deploy have `seeded_origin` missing. Erasure by their sole confirmer therefore deletes them (the S28-3 behaviour). That is the privacy-safe direction, so no action is needed. If seeding is already live in prod and keeping those pitches matters, backfill is impossible (the origin is not recorded), so just note it.

## Checked, no finding
- **Filesystem paths from uuids.** Only `seeding.py` builds a path from a uuid. The read, write and delete paths all use `imagery_cache_path`. The other `os.path` and `open(` uses in `attest.py` and `entitlements.py` are config cert paths. Nothing uses `send_file`. Session and match uuids never reach a path.
- **Helper strength.** `is_valid_device_id` requires `str(UUID(x)) == x.lower()`. That rejects `../`, absolute paths, braces, urn: forms, hex without hyphens, Unicode digits and trailing whitespace or newlines. The lowercased result gives a single file per uuid, including on case-insensitive filesystems. The `realpath(dirname)` check also confirms the file sits directly inside the cache directory. A symlinked file inside the cache is not resolved, but that needs write access to the cache directory, so it is out of scope.
- **Legacy non-UUID field uuids.** The route resolves the field first, then `cache_path=None` is served uncached. Delete skips them (`continue`). Erasure still deletes the DB rows. Covered by tests.
- **Upload validation.** The check runs before `ingest_trained_field`, so the merge and alias branches only see canonical, lowercased uuids. Server-minted uuids from `_mint_missing_uuids` are `uuid4` strings and pass. Uppercase client uuids pass and are lowercased. The rejection response is `{uuid, reason: invalid_uuid}` and the field is not stored. Behaviour note: a client that retries rejected fields forever would see a permanent rejection (same as `outline_not_fittable`).
- **Other writers of `CommunityField`.** `ingest_track_observation` and seeding use server `uuid4`. Match and session `field_uuid` is only looked up by `resolve_field_uuid`, never used in a path.
- **JWS.** Header and payload must both be dicts, and the check runs before `_verify_jws_signature(header, ...)`. A non-str input raises AttributeError, which is caught. Invalid UTF-8 raises UnicodeDecodeError (a ValueError), which is caught. `signedTransactionInfo` and `signedRenewalInfo` both go through `decode_verified_jws`, so they are covered. Residual: in `receive_appstore_notification`, a truthy non-dict `data` in an already verified payload would raise AttributeError (500). That needs an Apple-signed payload, or dev unverified mode, so it is not reachable in prod.
- **Seed revert.** Reverts clear `outline`, `device_id`, `contributing_device_ids`, the counts, the trained flag and the source, and set `seeded=True` and the 0.25 confidence. The alias stubs the erased device created (`device_id` = A) are deleted, along with their cached images. Another device's alias is not touched, and cannot exist for a sole-contributor row. `name` is only ever written on alias stubs, never the canonical row, so there is no typed name left. Unconfirmed seeds are not matched by the `$or`, so they are untouched. Non-seeded sole-contributor fields still go through the delete branch (`seeded_origin__ne=True` includes missing). Multi-contributor seeds fall through to the shared decrement.
