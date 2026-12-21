# Review: S28 StoreKit and erasure hardening

- Branch: `origin/fix/claude_cli_s28-storekit-erasure-hardening`
- Base: `origin/master` (ce44dcfdf174ec02bb879fc3c0ce2428b93cfa93)
- Head: d70f5720dfdaf1f4ce747c9663436bcd3a56f91d
- Reviewer: Claude Opus 5.5 (claude-opus-5-5), an independent reviewer that did not write the change
- Date: 2026-12-21
- Tests: `ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/ -q` → **812 passed, 28 deselected** (the integration tests were deselected; no local mongod, so `tests/integration` was not run on real Mongo here)

## Findings

### S28-5: Medium. Erasure deletes any `*.png` the server can write, through a client-chosen field uuid
- `match_tracks/seeding.py:104-116` (`_imagery_cache_path` / `delete_cached_imagery`), called from `match_tracks/privacy.py:198`. Source: `match_tracks/routes.py:648` → `field_service.ingest_trained_field`.
- The `uuid` of a trained field upload is a free string (`_EmbeddedSchema.uuid = fields.String`, with only a length cap). It is stored as the `CommunityField` primary key after being lowercased. `delete_cached_imagery` calls `os.remove(os.path.join(cache_dir, f'{uuid}.png'))` on each uuid that erasure deleted. `os.path.join` with an absolute second part, or with `../`, leaves the cache directory.
- Scenario (reproduced in a throwaway test, then deleted): a device uploads `POST /devices/<id>/fields/` with `uuid` = `/abs/path/victim` and a fittable outline. It is the sole contributor, so `DELETE /devices/<id>` deletes the field, and then `/abs/path/victim.png` is removed. The same works with `../../static/logo`. The attacker controls which `.png` file is deleted: static assets, or other fields' cached images. The GET route cannot be used, because its default converter blocks `/`. The erasure path takes the uuid from the database, so that block does not apply. This branch introduced the issue: before it, nothing deleted files by uuid.
- Fix: in `_imagery_cache_path`, refuse any uuid that is not a canonical UUID (`auth.is_valid_device_id`-style check), or resolve the real path and require that it sits inside the cache directory. Skip refused uuids in `delete_cached_imagery`. Separately, validate `uuid` on field and session upload as a UUID. Add a regression test that uses a `../` uuid.

### S28-6: Low (pre-existing; item 1). A JWS header that is not an object returns 500 on the unauthenticated notification endpoint
- `match_tracks/entitlements.py:174` parses the header with `json.loads` without a type check. `_verify_jws_signature` then calls `header.get('alg')` at `:300`. If the header is a JSON list, this raises `AttributeError` outside both `try` blocks. `receive_appstore_notification` (`:1238-1241`) catches only `VerifierUnavailable` and `InvalidReceipt`, so the request returns 500.
- Reproduced: `POST /appstore/notifications` with `signedPayload` = `b64(["ES256"]).b64({"a":1}).AAAA` in strict mode → **500**. The receipt endpoint catches `Exception` and returns 400 there. The cost is error-log noise and 5xx alerting that unauthenticated callers can trigger. It is not a bypass.
- Fix: in `decode_verified_jws`, raise `InvalidReceipt` when `header` is not a `dict` (alongside the payload check). Add a test that a list header returns 400.

### S28-7: Low. A satellite-seeded pitch that only the erased device confirmed is deleted for everyone
- `match_tracks/privacy.py:189-198` together with `field_service.merge_observation_into_field` (`:151-157`).
- A seeded field starts with `contributing_device_ids=[]` and `device_id=None`. The first real observation adds that device and sets `seeded=False`. If that device is later erased, the row matches `{contributing_device_ids: X}` and `$not $elemMatch $ne X`, so the public, imagery-derived pitch is deleted. Other devices then lose it in `/fields/nearby`, and their matches' `field_uuid` stops resolving. The docs line "Satellite-seeded fields nobody observed are untouched" is accurate, but a seeded field that someone observed was not private to begin with. No test covers this case.
- Fix (choose one): keep a durable `seeded_origin` flag, and revert such fields to `seeded=True` with seed geometry or counts instead of deleting them; or exclude rows whose `device_id` is None and whose `source` came from seeding. Alternatively, state the behaviour in the docs as intended.

## Checked, no finding

1. **x5c cap.** The cap (list of 2–3 strings, each ≤ 8192 chars) runs before any `b64decode` or `load_der_x509_certificate`. Before the cap, only the header and payload JSON are parsed. The global `MAX_CONTENT_LENGTH` (2 MiB) bounds them, and their cost is linear. Nested `signedTransactionInfo` and `signedRenewalInfo` are decoded only after the outer JWS has been verified, and each passes through the same `decode_verified_jws`, so each gets the same cap. Real Apple chains fit easily: Apple Root CA G3, the WWDR intermediate and the leaf are each roughly 0.6–1.3 KB of DER, which is under about 1.8 KB of base64, and Apple sends 3 entries. The cap also duplicates `_require_app_store_chain_shape`'s 2/3 check, which is harmless.
2. **Entitlement erasure.**
   - Every writer of `app_account_token` respects `device_erased_at`:
     - `_apply_receipt` at `:844`.
     - The notification path at `:1287`.
     - `_entitlement_for` sets the token only on insert, and erased rows already exist.
   - Transfer requires `device_id == from_device`. Attach and detach require the caller to be the payer. `_absorb_legacy_rows` is keyed by `device_id`. None of these can reach an unlinked row.
   - Operator reassignment can relink a row. That is an explicit admin action, so I accept it.
   - The binding rules still let the reinstalled device with the same id restore: the transaction's token equals the device id, and the payer is None. A different device is refused with `account_token_mismatch`. A token-less purchase goes to the first device that submits it, which is the same as the old delete-and-recreate behaviour.
   - After a restore, `device_erased_at` stays set while `device_id` is relinked. This is harmless: the row never stores a token again, and binding still uses the token inside each transaction. It would be clearer to clear the flag on restore or to document that it stays set. This is not a finding.
   - Team gating queries `team_code`, which erasure nulls. Rows whose token was X but whose payer is Y keep Y's team, which is correct.
   - The export and `GET entitlements` both query by `device_id`, so another device cannot see the unlinked rows.
   - The erasure update sets `device_id` and the erased mark in one atomic statement, so a concurrent notification cannot store the token.
   - My view on transaction ids: `original_transaction_id` and `transaction_id` are pseudonymous Apple purchase identifiers. On their own they do not identify the device or the person, and keeping them is needed both to stop re-linking and for refunds and accounting. They should appear in the privacy policy's retention section. One caveat: `AuditLog` rows deliberately keep device ids, and some (`subscription_transferred`, `subscription_payer_reassigned`) record `original_transaction_id` together with `subject_device_id`. The audit trail can therefore still link an erased device to its retained row. This follows from the existing decision to keep audit logs, so it is noted rather than raised as a finding.
3. **Field deletion query.**
   - On real MongoDB, `{arr: {$not: {$elemMatch: {$ne: X}}}}` matches a missing field, a null, an empty array, or an array whose elements are all X.
   - Combined with the `$or`, this deletes legacy rows the device uploaded that record no contributors, and rows where X is the only contributor.
   - It keeps rows that X uploaded and Y observed.
   - It does not touch seeded rows that nobody observed (no `$or` branch matches them), apart from S28-7.
   - `contributing_device_ids` has existed since the model was introduced (47021c0), so legacy rows with no contributors that other devices still observed should not exist.
   - Alias stubs always point directly at a canonical field: `merged_into` is assigned only at creation, so no alias chains form, and the stubs are deleted.
   - Another device's `Match.field_uuid` is only stored and echoed back. Nothing dereferences it, apart from `resolve_field_uuid` on re-upload, which handles None, so it cannot cause a 500.
   - The integration test now seeds a field with X as the only contributor and asserts that one shared field remains. It does not exercise the legacy no-contributors branch or alias deletion on real Mongo; the mongomock unit test covers those.
4. **Imagery.**
   - `GET /fields/<uuid>/imagery` resolves the field before reading the cache, so it returns 404 `unknown_field` for a deleted field or a dangling alias, even when a cached image remains.
   - The GET route cannot escape the cache directory: its converter blocks `/`, and the uuid must already exist as a field.
   - Erasure deletes the cached images of deleted canonical fields and of their aliases (the cache is keyed by the requested uuid).
   - The only traversal is on the deletion side; see S28-5.
