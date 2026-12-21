# Review 22: StoreKit review findings (S20A-1, S20A-2, S20B-1, S20A-3)

- Branch: `fix/claude_cli_s22-storekit-review-findings` @ `2e3453af72483584ab2b75ef83dd4eb6dd54650b`
- Base: `fix/claude_cli_s21-auth-review-lows` @ `586416e`
- Reviewer: Claude Opus 5.5 (`claude-opus-5-5`), independent (did not write the change)
- Date: 2026-12-21
- Tests: head, `ENV=test pytest tests/ -q`: 734 passed, 26 deselected. S22-1 reproduced with a throwaway test in a detached worktree (since removed); with the fix suggested below the full suite plus that test passed.

Line numbers refer to `match_tracks/entitlements.py` at the head.

## Findings

### S22-1: Low. The "earlier transaction" rule also shields a refunded or revoked row, so a new purchase with a shorter first period is ignored
- Where: `_is_earlier_transaction` lines 1152-1166; used by `_apply_receipt` line 808 and `receive_appstore_notification` line 1268.
- Scenario: the rule compares only transaction id and expiry. It does not ask whether the stored transaction still grants anything. After a REFUND (or REVOKE), the row is `refunded`/`revoked` but keeps the refunded transaction's `expiresDate`, which for a yearly product is up to a year in the future. If the user then buys again in the same subscription group (same `originalTransactionId`), the first new transaction can expire before that date:
  - `team.yearly` refunded, then resubscribed through an offer code, win-back or promotional offer whose first period is 1 week to 3 months;
  - `plus.yearly` refunded, then `plus.monthly` bought (same group; with no active subscription it starts at once).
  Both the `SUBSCRIBED`/`RESUBSCRIBE` notification and the app's receipt are judged "earlier" and dropped (`earlier_transaction_ignored`). The row stays `refunded` with the old transaction. Each `DID_RENEW` is dropped too until a renewal's expiry passes the refunded date. For Team, the payer has paid or redeemed but the team has no Team features for the whole offer period. For Plus monthly, the row is wrong for up to 11 months (Plus is recorded only, so nothing is gated). Before this branch the receipt path applied it, and notifications other than REFUND applied it.
- Reproduced: receipt `t1` (expires +300 d), REFUND `t1`, then SUBSCRIBED/RESUBSCRIBE `t2` (expires +30 d, signed later) returned `{'status': 'earlier_transaction_ignored'}`. A later receipt for `t2` left the row `refunded`, `transaction_id='t1'`.
- Fix: only shield a row whose stored transaction still grants. Add `and entitlement.status not in (STATUS_REFUNDED, STATUS_REVOKED)` to `_is_earlier_transaction`. An expired row needs no extra condition, because its stored expiry is already in the past. Do not gate on `is_active`: that would let an old receipt regress a `billing_retry` row. With this change the full suite passed, along with the repro. Add the repro as a regression test.

## Each S20 finding
- **S20A-1 (closed).** REFUND_REVERSED and REVOKE of an earlier transaction now return `earlier_transaction_reversed`/`_revoked` and leave the row alone. The tests cover both.
- **S20A-2 (closed).** `_apply_receipt` skips the status, expiry, transaction, product and kind update for an earlier transaction, whether revoked or not. Binding, claim and absorb still run. The tests cover it, and a test checks that a newer or the current transaction still applies.
- **S20B-1 (closed).** Absorb is decided on `is_active` of the row. That row was either reloaded by `_save_if_newer` or freshly read by `_entitlement_for` (the stale and earlier paths do not write). The S14-5 lapsed case still keeps the legacy row, and the new test covers the notification-first order.
- **S20A-3 (closed).** The grant script exits 1 while `device_id_1_product_id_1` exists. That is the same name the migration drops. `run()` returns None on success, so `sys.exit` gives 0. The runbook now lists it as pre-deploy step 2.

## Checked against App Store Server Notifications V2 / StoreKit 2, no finding
- **Current-transaction notifications.** DID_CHANGE_RENEWAL_STATUS, DID_FAIL_TO_RENEW, EXPIRED, GRACE_PERIOD_EXPIRED and RENEWAL_EXTENDED carry the latest transaction, which is the stored one. The ids are equal, so the rule never fires on them. A refund or revocation of the current transaction still applies.
- **Upgrades and crossgrades.** A same-duration crossgrade starts a new period now, so its expiry is at or after the stored expiry. Downgrades, and crossgrades with a different duration, take effect at renewal. An immediate upgrade could give an earlier expiry only if a shorter plan ranked above a longer one in a group. In the current catalog (MatchTracker.storekit: Plus group with yearly at level 1 and monthly at level 2; Team group with yearly), yearly is always the higher level, so this cannot happen today. It is a latent hazard if the catalog changes. S22-1's fix would not cover it, because the stored row is active. If such a product is ever added, compare `purchaseDate` instead of expiry. A REFUND or REVOKE of the old product after an upgrade is correctly ignored as earlier.
- **Family Sharing REVOKE.** It carries `inAppOwnershipType=FAMILY_SHARED` and is never applied (`family_shared_not_supported`), so the purchaser's row is untouched.
- **Equal expiry.** `<` is strict, so a different transaction with the same expiry applies, which is the "when in doubt, apply" rule. A legacy or migrated row with no `transaction_id` never triggers the rule.
- **Missing `expiresDate`.** This is unchanged. `transaction_from_payload` and `submit_receipt` reject it before the rule is reached (already noted in review 20, and irrelevant while only subscriptions are sold).
- **Sandbox cap.** Both sides of the comparison are capped expiries. A refund or reversal of an earlier transaction still compares below the stored expiry. No regression.
