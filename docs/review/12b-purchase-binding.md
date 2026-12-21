# Review: feature/claude_cli_s12b-purchase-binding vs feature/claude_cli_s12-captain-approved-joins, head 6a38065a0fb8029900d5c9c0476bc31e05227268, reviewer claude-opus-5-5, 2026-12-21

Scope: StoreKit appAccountToken binding, device-to-device transfer route, operator payer route.
Verification: read the full diff and the surrounding code. Ran the suite in a scratch worktree: 530 passed, ruff clean. Ran a throwaway probe test for S12B-1, which passed and so confirmed the scenario; the probe was deleted afterwards.

## S12B-1 (medium): the old device takes a transferred subscription straight back, and the new device is then locked out
- Where: `match_tracks/entitlements.py:595`, `_receipt_binding_denial` (`if payer == device_id or binding_token == device_id: return None`), with `_apply_receipt` reassigning at `:646`. Still present on s14.
- Scenario: a user moves to a new phone and transfers with `POST /devices/<new>/entitlements/<otid>/transfer` and the old secret. The row's `device_id` becomes the new phone, and `app_account_token` stays the old id (the docs say to keep it). If the old device still has its Keychain (an iPad, or a phone kept or handed down without an erase), its next launch posts `currentEntitlements`. The token equals the old id, so the claim-back branch accepts it and the payer flips back to the old device. `_detach_if_payer_cannot_manage` may also detach the team. After that, every receipt from the new phone gets `403 account_token_mismatch`, because the token is the old id and the payer is the old device. The transfer is undone silently, the old device keeps getting it back, and the user cannot fix this themselves.
- Probe result: old device receipt → transfer to new (200) → old device resubmits (200, payer back to old) → new device resubmits with the original token (403).
- Fix: claim-back by token should apply only to an operator move, if at all. Record the move on the row, for example `payer_moved_by = 'transfer' | 'operator'` or a `released_token` flag. In `_receipt_binding_denial`, when the token equals the device but the row was transferred away by proof, return `account_token_mismatch` (or a distinct `subscription_transferred`). Also consider revoking or rotating the old device's secret as part of the transfer. Add a regression test for the sequence above.

## S12B-2 (low): the transfer route reveals whether an originalTransactionId exists before checking any proof
- Where: `match_tracks/entitlements.py:791` (404 `unknown_entitlement`) runs before the proof check at `:806`. The comment there says the proof comes first.
- Scenario: any authenticated device can probe `/devices/<self>/entitlements/<otid>/transfer` with junk proof. It gets 404 for unknown ids and 403 `transfer_proof_invalid` for known ones, which gives an oracle for which transaction ids this backend knows.
- Fix: check the proof (and `not_payer`) first, then answer 403 `transfer_proof_invalid` for unknown entitlements as well. Alternatively, return the same status for both cases.

## S12B-3 (low): the "first submitter wins" rule for legacy, token-less purchases is racy
- Where: `match_tracks/entitlements.py:581-600` (the check against `existing`) and then `:641-651` (save).
- Scenario: two devices submit the same token-less transaction at the same time. Both read `existing is None` (or `payer is None`), both pass, and both save `device_id`. The last write wins, yet both got 200. The first submitter can end up not being the payer, and `claimed_without_token` is set either way.
- Fix: claim with a conditional update, `Entitlement.objects(original_transaction_id=..., device_id=None).update_one(set__device_id=device_id)`. Treat a 0-row result as `subscription_claimed`. Only assign `device_id` in `_apply_receipt` through that conditional path.

## Checked, no finding
- A token-less replay cannot open a claim when a token is stored, because `binding_token = token or stored_token`.
- On a 409 token conflict or a 403 mismatch, nothing is written: the denial happens before the upsert.
- A notification never changes the payer. It sets the token only while the row is unclaimed.
- The operator route accepts only admin principals: device credentials go through `auth.login_required` → `verify_token`, which takes admin keys only. `reason` is length-capped by `payload_limits`.
- Transfer proof: comparison is constant-time, a revoked secret is refused, `same_device` is refused, and `actor_denial` binds the caller to the path device.
