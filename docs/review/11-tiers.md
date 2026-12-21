# Review: s11 tiers (Plus/Team subscriptions, team gating, ASSN v2)

**Scope: line-reviewed — `git diff feature/claude_cli_s10-operator-team-moderation feature/claude_cli_s11-tiers`**

Files covered: `match_tracks/entitlements.py`, `match_tracks/models.py`,
`match_tracks/comments.py`, `match_tracks/events.py`, `match_tracks/formation.py`,
`match_tracks/live.py`, `match_tracks/teams.py`, `match_tracks/privacy.py`,
`match_tracks/rate_limit.py`, `scripts/migrate_entitlements_v4.py`,
`tests/conftest.py`, `tests/helpers.py`, `tests/test_entitlements_v4.py` (read for
intent), other test diffs skimmed. Route inventory checked across all of
`match_tracks/` at the branch for gating completeness. The s12 runbook text about
notifications (`docs/DEPLOY_RUNBOOK.md` §1d) is cited where it affects s11 code.

All line numbers are at `feature/claude_cli_s11-tiers`. "Confirmed" means it was
reproduced against an extracted copy of the branch with mongomock (scratch test,
not committed).

---

### T11-01 — x5c chain is not constrained to App Store signing certificates
- **Severity:** critical
- **Location:** `match_tracks/entitlements.py:219-285` (`_verify_jws_signature`), `:301-312`
- **What's wrong:** The chain check accepts *any* EC leaf that chains to a pinned
  root through certificates with `basicConstraints CA=true`. It does not check
  Apple's marker OIDs (leaf `1.2.840.113635.100.6.11.1`, intermediate
  `1.2.840.113635.100.6.2.1`), the chain length (exactly 3), that the leaf is not a
  CA, or the leaf's key usage. Apple's own App Store Server Library checks these
  OIDs. Apple Root CA - G3, the root the runbook pins, also issues intermediates
  for other developer-facing certificates.
- **Failure scenario:** Any Apple developer gets an ECC P-256 certificate whose key
  they hold and which chains to Apple Root CA - G3. The Apple Pay Payment
  Processing certificate (developer-generated ECC CSR, issued under the WWDR G2
  intermediate) is the obvious candidate. They sign their own JWS with
  `x5c=[their leaf, WWDR intermediate, root]`. Through `POST /devices/<id>/receipt`
  that gives a free, long-lived Team subscription: any `expiresDate`,
  `originalTransactionId` and product. Through the unauthenticated
  `POST /appstore/notifications` it can also forge `REFUND`/`REVOKE`/`EXPIRED` for
  someone else's `originalTransactionId` and cut off paying teams.
  *Unconfirmed end to end:* the code path is certain; that such a certificate can
  be obtained is from general knowledge of Apple PKI, not tested here.
- **Suggested fix:** Require `len(chain) == 3`, leaf OID `1.2.840.113635.100.6.11.1`,
  intermediate OID `1.2.840.113635.100.6.2.1`, leaf `basicConstraints` absent or
  `ca=False`, and pin only Apple Root CA - G3. Or call Apple's
  `app-store-server-library` `SignedDataVerifier`, which also takes bundle id,
  app Apple ID and environment, and can check OCSP.
- **clearly-wrong:** yes

### T11-02 — Sandbox/TestFlight transactions grant production Team features
- **Severity:** high
- **Location:** `match_tracks/entitlements.py:155-179`, `:559-598`, `:794-855`; runbook `docs/DEPLOY_RUNBOOK.md:121` (s12)
- **What's wrong:** `environment` is stored but never checked. Receipts and
  notifications from `Sandbox` (and `Xcode`, if its root were ever pinned) are
  applied to the production database the same as `Production` ones. The runbook
  also tells operators to point the Sandbox notification URL at the production
  endpoint.
- **Failure scenario:** Any TestFlight tester buys `team.yearly` in the TestFlight
  build. Sandbox purchases are free and Apple-signed. The app submits the JWS to
  prod, the row is `active`, and it auto-attaches to their team, so every member
  gets Team features without paying. Sandbox renewals are short, but the tester can
  resubscribe for free indefinitely. If the TestFlight link is public, anyone can do
  this.
- **Suggested fix:** Add `ENTITLEMENT_ACCEPTED_ENVIRONMENTS` (prod default
  `{'Production'}`). App Review also purchases in Sandbox against the prod server,
  so either allow Sandbox behind a flag during review, or store Sandbox rows but
  have `team_features` ignore them unless the flag is set. Use a separate Sandbox
  notification URL, or drop Sandbox notifications in prod.
- **clearly-wrong:** no (Apple's App Review sandbox flow makes this a policy choice)

### T11-03 — Old unique `(device_id, product_id)` index breaks receipts and notifications until the migration runs
- **Severity:** high
- **Location:** `match_tracks/entitlements.py:539-550` and `:585-595`; `scripts/migrate_entitlements_v4.py:34-39`; runbook `docs/DEPLOY_RUNBOOK.md:131-133` (s12: "run … once after deploy")
- **What's wrong:** The new code inserts rows with no `device_id` (upsert by
  `original_transaction_id`) and later sets `device_id`. While the old unique index
  exists, every unlinked row of a product indexes as `(null, product)`. Also, a
  device that already has a legacy row for product P cannot get a second row with
  `(device, P)`.
- **Failure scenario (confirmed):** A legacy subscriber's app submits a receipt and
  the save raises `NotUniqueError`, so the request 500s. After the first unlinked
  row of `team.yearly` exists, every further notification that creates a new row
  for the same product (renewals for existing subscribers) also 500s. Apple
  retries and eventually gives up, and those renewals are lost. The runbook orders
  the migration *after* deploy, which opens exactly this window.
- **Suggested fix:** Run the migration's index drop before the new code serves
  traffic (move it to a pre-deploy step), or have the app drop
  `device_id_1_product_id_1` at startup. Update the runbook.
- **clearly-wrong:** yes

### T11-04 — A legacy row and the new otid row for the same Apple subscription can cover two teams
- **Severity:** medium
- **Location:** `match_tracks/entitlements.py:363-370` (`find_entitlement` legacy path), `:559-598` (`_apply_receipt`), `:666-699` (attach); `scripts/migrate_entitlements_v4.py:44-56`
- **What's wrong:** A legacy row (no `original_transaction_id`) is never merged with
  the row that the same device's next receipt creates for that subscription. Both
  are independent `team` entitlements.
- **Failure scenario (confirmed):** The payer captains teams X and Y. They attach
  `legacy-<id>` to X, then their app submits a receipt, which creates `otid-L`.
  They `PUT` `otid-L` onto Y. Both teams now have features from one subscription.
  The legacy row also never receives Apple notifications, so a refund or
  cancellation never reaches it. It stays active until its stored `expires_at`.
- **Suggested fix:** In `_apply_receipt`, when a device links an otid row of kind
  `team`, delete or retire that device's legacy rows of the same kind, moving the
  legacy `team_code` onto the otid row if the new row has none. The migration could
  also auto-attach legacy rows whose payer captains exactly one team (see T11-06).
- **clearly-wrong:** yes

### T11-05 — Any other device presenting the same signed transaction relinks the payer and detaches the team
- **Severity:** medium
- **Location:** `match_tracks/entitlements.py:585-591`
- **What's wrong:** Whoever last submitted a valid JWS becomes `device_id`. If that
  device does not captain the attached team, the subscription is detached at once.
  No `appAccountToken` or other binding exists.
- **Failure scenario (confirmed for the mechanism):** StoreKit syncs transactions
  to every device on the same Apple ID. Youth sports makes this common: a parent's
  account on the child's phone or iPad, or the coach's iPad. If the app submits
  receipts on launch (not verified in the app repo), the second device relinks the
  subscription and the team loses Team features. When the coach's phone submits
  again, `_auto_attach` restores the team only if the coach captains exactly one
  team; otherwise the team stays paywalled until a manual re-attach. The two devices
  can flip the link back and forth indefinitely. Deliberate theft needs the
  victim's JWS, which is not normally exposed, so the main impact is this
  self-inflicted loss of features, not theft.
- **Suggested fix:** Do not detach on relink. Keep `team_code` and only move
  `device_id`, or keep a set of linked payer devices. Setting `appAccountToken`
  at purchase to a stable per-user UUID that all of that user's devices know (not
  a per-device id) would let the server ignore foreign submissions without
  breaking restores. That needs app work and an identity the app does not have
  today.
- **clearly-wrong:** no (product/identity decision)

### T11-06 — Rollout cliff: every existing team is paywalled at deploy
- **Severity:** medium
- **Location:** `match_tracks/live.py:79-82`, `:150-152`; `match_tracks/teams.py:542-543`; `match_tracks/entitlements.py:526-535`; `scripts/migrate_entitlements_v4.py`
- **What's wrong:** Live was free before ("V3 §0: live is free"). Now live,
  formation, events, comments and team matches return 402 unless a Team
  subscription is *attached*. At deploy no row is attached. Legacy rows have no
  `team_code`, the migration does not attach them, and `_auto_attach` only runs
  when a receipt is submitted. Old app builds also see a new 402 reason
  (`team_subscription_required` instead of `entitlement_required`) on endpoints
  that used to be free.
- **Failure scenario:** On deploy day every team loses live and formation,
  including teams whose coach paid under the old per-device model, until the coach
  opens a new build that submits a receipt (and only if they captain exactly one
  team) or explicitly attaches.
- **Suggested fix:** Have the migration auto-attach legacy team rows whose payer
  manages exactly one team. Consider a grace flag, for example
  `ENTITLEMENTS_ENFORCED=False` until a new app build ships, or "teams with any
  member holding an active legacy row pass". Confirm old builds handle a 402 on
  live.
- **clearly-wrong:** no

### T11-07 — `/teams/<code>/stats` (coach stats) is not gated
- **Severity:** medium
- **Location:** `match_tracks/routes.py:588-678` (`get_team_stats`)
- **What's wrong:** `GET /teams/<code>/matches` (per-match stats) is now gated, but
  `GET /teams/<code>/stats` returns per-player aggregates of the same matches
  (minutes, distance, sprints, goals, assists) with only a membership check. Lineup
  and next (`teams.py` `/lineup`, `/next`) are also ungated. That may be intended.
- **Failure scenario:** A team with no subscription keeps all per-player coach
  stats through `/stats`, so the per-match gate does little.
- **Suggested fix:** If coach stats are a Team feature, add
  `or entitlements.require_team_features(canonical)` after `require_member` in
  `get_team_stats`. Otherwise document `/stats` as free.
- **clearly-wrong:** no (depends on the tier spec, which is not in the repo)

### T11-08 — Receipt/notification apply is a non-atomic read-modify-write
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:553-598`, `:832-850`
- **What's wrong:** `_is_stale` reads `last_signed_at`, then `save()` writes
  unconditionally. A concurrent receipt (older `signedDate`) and notification
  (newer) can both pass the guard, and the older write can land last.
- **Failure scenario:** A `REFUND` notification arrives while the app submits its
  pre-refund transaction (future expiry, no `revocationDate`). Both read the old
  `last_signed_at`, and the receipt saves last. The row is back to `active` with
  the older `last_signed_at`, and the refunded payer keeps Team features until
  expiry.
- **Suggested fix:** Make the write conditional:
  `update_one(original_transaction_id=..., last_signed_at__lt=signed_at, ...)`, or
  include `last_signed_at` in a compare-and-set.
- **clearly-wrong:** yes

### T11-09 — Stale receipts still overwrite `product_id`/`kind`
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:592-593`
- **What's wrong:** `kind` and `product_id` are set outside the `_is_stale` block, so
  an older cached transaction rewrites the product after a newer notification
  changed it, for example monthly to yearly. If Plus and Team ever share a
  subscription group, a stale Plus receipt would flip a Team row to `plus` and
  remove the team's features.
- **Suggested fix:** Move those two assignments inside the non-stale branch.
- **clearly-wrong:** yes

### T11-10 — Upgrades via `DID_CHANGE_RENEWAL_PREF`/`OFFER_REDEEMED` subtype `UPGRADE` are ignored
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:723-726`
- **What's wrong:** Apple applies an upgrade immediately and reports it as
  `DID_CHANGE_RENEWAL_PREF` (subtype `UPGRADE`), or `OFFER_REDEEMED`/`UPGRADE`,
  with the new transaction. Neither is handled, so `expires_at` keeps the old
  product's end date.
- **Failure scenario:** A legacy `team.monthly` subscriber upgrades to
  `team.yearly`, the obvious path now that monthly is no longer sold. The old
  monthly `expires_at` passes, `is_active` turns false and the team is paywalled
  until the app happens to submit a fresh receipt. The next `DID_RENEW` is a year
  away.
- **Suggested fix:** Treat `DID_CHANGE_RENEWAL_PREF`/`UPGRADE` and
  `OFFER_REDEEMED`/`UPGRADE` like `DID_RENEW` (apply the transaction as active).
- **clearly-wrong:** yes

### T11-11 — `REFUND` of an earlier period marks the whole subscription refunded
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:753-757`
- **What's wrong:** Apple can refund a past renewal transaction. The code marks the
  row `refunded` and sets `expires_at` to that old transaction's expiry no matter
  which transaction was refunded. *Unconfirmed* how often Apple refunds a past
  period of a still-active auto-renewable subscription.
- **Suggested fix:** Only revoke when the refunded `transactionId` equals the row's
  current `transaction_id`, or when the refunded transaction's `expires_at` is not
  older than the stored one.
- **clearly-wrong:** no

### T11-12 — Family Sharing not considered
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:155-179`, `:666-699`
- **What's wrong:** `inAppOwnershipType` is ignored. If Family Sharing is turned on
  for `team.yearly` in App Store Connect, each family member's device gets a
  verifiable transaction, so one purchase could be attached to up to six teams.
  *Unconfirmed:* whether family members' transactions carry a distinct
  `originalTransactionId`. If they share one, the family's devices flip the link
  back and forth as in T11-05.
- **Suggested fix:** Decide whether Team is shareable. If not, reject or skip
  `FAMILY_SHARED` for `kind == 'team'` and keep Family Sharing off for that product.
- **clearly-wrong:** no

### T11-13 — Summary notifications rejected with 400 (Apple retries)
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:810-811`
- **What's wrong:** `RENEWAL_EXTENSION` with subtype `SUMMARY` carries `summary`
  (with its own `bundleId`), not `data`. With `data == {}` and type `!= 'TEST'`
  the handler returns `400 wrong_bundle`, so Apple retries it on its schedule and
  marks delivery failed.
- **Suggested fix:** Read `bundleId` from `data` or `summary` (or
  `externalPurchaseToken`). Record and 200 any type that is not handled.
- **clearly-wrong:** yes

### T11-14 — Attach allows archived teams and unlimited moves
- **Severity:** low
- **Location:** `match_tracks/entitlements.py:666-699`
- **What's wrong:** `attach_team_subscription` does not check `team.archived`
  (`_manageable_teams` does). A payer who captains several teams can move one
  subscription between them as often as the write rate limit allows, for example
  before each team's match.
- **Suggested fix:** Refuse archived teams. If moves should be rare, add a move
  cooldown (for example once per 24 h), which the audit log already makes easy to
  check.
- **clearly-wrong:** no

### T11-15 — `ENTITLEMENT_ALLOW_UNVERIFIED` is not hard-disabled in prod, and now governs an unauthenticated endpoint
- **Severity:** info
- **Location:** `match_tracks/entitlements.py:133-152`
- **What's wrong:** `ATTEST_ALLOW_UNVERIFIED` and `DEV_ACCEPT_ANY_API_KEY` are
  ignored under `ENV=prod`; this flag is not. Set by mistake (for example in
  `instance/config.py`), anyone can POST forged `/appstore/notifications`, which
  needs no auth.
- **Suggested fix:** Ignore it when `ENV == 'prod'`, as `attest.py` does.
- **clearly-wrong:** no

### T11-16 — `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` is not read from the environment (pre-existing, unconfirmed)
- **Severity:** info
- **Location:** `config.py` (absent); runbook `docs/DEPLOY_RUNBOOK.md:54,98`
- **What's wrong:** The runbook sets it with `dokku config:set`, but nothing maps
  the env var into `app.config`. It only works through `instance/config.py`.
  Unconfirmed: the prod instance config may set it. If not, receipts and
  notifications 503, which fails closed, and with s11 gating every team is
  paywalled with no way to pay.
- **Suggested fix:** `ENTITLEMENT_APPLE_ROOT_CERTS_PATH = os.environ.get(...)` in
  `Config`, like `ATTEST_APPLE_ROOT_CERTS_PATH`.
- **clearly-wrong:** no (pre-existing; may be configured out of band)

### T11-17 — Minor notes
- **Severity:** info
- `is_active` treats `status=active` with `expires_at=None` as active forever
  (`entitlements.py:342-343`). No current write path produces that. Old rows
  always had `expires_at`, because the old verifier required `expiresDate`. Still,
  failing closed would be safer.
- Team matches' comments are gated (`comments.py:64-66`), so a player cannot read
  comments on *their own* match once the team lapses. This is a product call.
- The notification dedupe (`:824`) is check-then-insert. Concurrent duplicate
  deliveries both apply, which is harmless because the changes are the same.
- `/appstore/notifications` checks three x5c chains per request, at 600/min per IP,
  with no auth. That is a CPU cost to watch, not a bug.

---

**Count by severity:** critical 1 · high 2 · medium 4 · low 7 · info 3

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| T11-01 | critical | fixed | 6d6e34d: `entitlements._require_app_store_chain_shape` (leaf/intermediate marker OIDs, leaf not CA, 3-cert chain); `test_non_app_store_chains_are_rejected`, `test_receipt_endpoint_rejects_a_chain_lacking_the_leaf_oid` (tests/test_entitlements_chain.py). |
| T11-02 | high | fixed | be0b754: `allowed_environments()` + `_notification_environment_outcome` refuse/skip other envs, never cross-apply; `tests/test_entitlements_environments.py`. Default still allows Sandbox for App Review (config.py, documented; set to Production after review). |
| T11-03 | high | fixed in s14c-1 (pending) | Migration drops the index (`scripts/migrate_entitlements_v4.py`, `tests/integration/test_entitlement_migration.py`), but runbook §1d still says run it "after deploy"; the migration-before-deploy note is in s14c-1. |
| T11-04 | medium | fixed | d0beeae: `_absorb_legacy_rows` called in `_apply_receipt`; `test_receipt_absorbs_the_payers_legacy_row_and_carries_its_team` (+ `..._keeps_its_own_team_...`). |
| T11-05 | medium | superseded | By purchase binding 6a38065: `_receipt_binding_denial` returns 403 for a foreign device (appAccountToken = device id; legacy first claimer wins); `test_replay_of_another_devices_transaction_keeps_payer_and_team`, `test_legacy_first_claim_wins_and_second_device_gets_403`. |
| T11-06 | medium | open | No fix found: migration still doesn't auto-attach legacy rows (scripts/migrate_entitlements_v4.py); only the `ENTITLEMENTS_ENFORCED` switch (pre-existing, runbook §1d) and receipt-time absorb/auto-attach. Checked entitlements.py `_auto_attach`, migration script, runbook. |
| T11-07 | medium | deferred | Product call (per-player stats gating); runbook now lists "per-match coach stats" as gated, `/stats` left ungated. |
| T11-08 | low | open | No fix found: `_apply_receipt` and notification path still `_is_stale` check then unconditional `save()` (entitlements.py `_apply_receipt`, `receive_appstore_notification`); integration test covers only duplicate rows, not stale ordering. |
| T11-09 | low | open | No fix found: `entitlement.kind`/`product_id` still assigned outside the `_is_stale` block in `_apply_receipt`. |
| T11-10 | low | open | No fix found: `HANDLED_NOTIFICATION_TYPES` has no `DID_CHANGE_RENEWAL_PREF`/`OFFER_REDEEMED`. |
| T11-11 | low | open | No fix found: `REFUND` branch in `_apply_notification` unchanged (no transactionId comparison). |
| T11-12 | low | open | No fix found: grep for `FAMILY_SHARED`/`inAppOwnershipType` in match_tracks/ is empty. |
| T11-13 | low | open | No fix found: `receive_appstore_notification` still returns 400 `wrong_bundle` when `data` is empty and type != TEST (summary notifications). |
| T11-14 | low | open | No fix found: `attach_team_subscription` checks `_caller_manages` only, no `team.archived` check or move cooldown (only `_manageable_teams` filters archived). |
| T11-15 | info | fixed in s14c-1 (pending) | `ENTITLEMENT_ALLOW_UNVERIFIED` not yet ignored under prod (entitlements.py `decode_verified_jws` reads it directly); config guard is in s14c-1. |
| T11-16 | info | fixed in s14c-1 (pending) | config.py still has no `ENTITLEMENT_APPLE_ROOT_CERTS_PATH` env mapping; s14c-1 adds it with the prod boot guard. |
| T11-17 | info | not a bug | Minor notes, no defects: `is_active` still treats `expires_at=None` as active (no write path produces it), comment gating is a product call, dedupe/CPU notes are watch items. |
