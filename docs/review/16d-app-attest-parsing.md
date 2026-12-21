# Review: fix/claude_cli_s16d-app-attest-parsing

- Branch: `fix/claude_cli_s16d-app-attest-parsing`
- Base: `feature/claude_cli_s16b-join-codes-report-cap-erasure-count` (27df989)
- Head SHA: 5765f622c8f13bad7c07eaab42afe9be2bc67c2e
- Reviewer model: Claude Opus 5.5 (claude-opus-5-5), independent reviewer, not the author
- Date: 2026-12-21

## Checked against Apple's validation steps

The steps in "Validating apps that connect to your server" are: (1) x5c chain to the App Attest root, (2–4) nonce = SHA256(authData ‖ SHA256(challenge)) equals the credCert 1.2.840.113635.100.8.2 value, (5) SHA256(credCert public key) equals keyId, (6) rpIdHash = SHA256(appId), (7) counter == 0, (8) AAGUID is `appattestdevelop` or `appattest`+7×0x00, (9) credentialId equals keyId. `_verify_attestation` (attest.py:345-440) does all nine before it returns success. The order is sound: the chain and nonce are checked before authData is parsed, so the CBOR parser only sees authData signed by Apple. Any exception that is not an AttestationError becomes `attestation_unverifiable` (attest.py:341), so malformed CBOR cannot pass, and that includes deep nesting (RecursionError) and a non-EC key at X962 export. Input is capped at 64 KiB before decoding. The AT flag is required, and anything after the extensions map is rejected.

The test-only `client_data_hash` override can't be reached from a route. The only caller, memberships.py `_verified_attestation`, calls `verify_attestation(key_id, attestation, challenge, app_id)` without it. Neither a grep of the routes nor the scripts finds another call.

`ATTEST_ALLOW_DEVELOPMENT` is not hard-disabled under ENV=prod. That is acceptable: development attestations are still fully chained to Apple's root, and the team-ID-bound rpIdHash still applies.

Migration (unique sparse `attest_key_id`, `null=True` dropped): rows the old code wrote with an explicit `attest_key_id: null` are indexed by a sparse index, and they would collide when the index is built. The s16e runbook (step 3) unsets them first and checks for duplicates. New code omits None, so new rows are fine. That covers it, as long as s16d does not deploy without the s16e runbook.

Tests: 673 passed at the s16e head (includes s16d).

## Findings

### S16D-1: Low. The unique `attest_key_id` can be sidestepped with a different base64 spelling of the same key
- File: match_tracks/memberships.py:502, 548, 593 (with attest.py:107-115)
- Scenario: `_decode_base64` accepts the key id in several spellings: standard or URL-safe alphabet, with or without `=` padding, with surrounding whitespace. All decode to the same 32 bytes and pass `credential_id == key_id`. The route stores the raw client string, though, and the unique index compares strings. Suppose a client can produce a second valid attestation for an already-registered key, say a jailbroken or instrumented device re-running attestKey against a new device id's challenge. It can then register that key under another device id by sending `abc…=`, `abc…`, or `abc…-` in place of `abc…+`. That defeats the stated "one attested key backs only one device id" rule. The impact is limited because genuine iOS refuses to attest a key twice, so this is defence-in-depth.
- Fix: store a canonical form, `base64.b64encode(decoded_key_id).decode()` (or hex), which `verify_attestation` returns along with the result. Use the same canonical form in the unverified dev path.

No other findings that can be shown with a concrete failure.
