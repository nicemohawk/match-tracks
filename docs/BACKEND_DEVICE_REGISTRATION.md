# Device credential: what #15 ships, the gaps, and the migration (for the iOS session)

Goal: make a per-device secret the **only** credential for app traffic, retiring
the shared CloudKit API key (today an **admin** token that reads/writes any
team). This reconciles the design with the code already merged in #15 — we are
not designing from scratch.

## What #15 already has

- Model `DeviceSecret { device_id (pk), secret_hash, created_at }` —
  `match_tracks/models.py`. Only the SHA-256 hash is stored (`hash_device_secret`
  in `auth.py`); the plaintext is returned once and kept in the Keychain.
- `POST /devices/{id}/secret` (`memberships.py`, `issue_device_secret`): issues a
  `secrets.token_urlsafe(32)` once; `409 secret_already_issued` thereafter. Gated
  by `actor_denial(id)` (admin key, or the acting device via `X-Device-ID`).
- `require_device_secret(device_id)` (`auth.py`): requires a matching
  `X-Device-Secret` header; `401 device_secret_required` / `403 device_secret_invalid`.
  **Admin keys bypass it.**
- Enforced **only** on V3 §2–§6 team-management writes (`teams.py`, via
  `_acting_secret_denial`): lineup, next, members, roles, captain, code, name.

## Gaps before it can be the only credential

1. **Enforcement is partial.** The secret is required on team writes only. These
   device routes still accept just the API key (i.e. the shared key today):
   `POST /devices/{id}/sessions`, `/fields`, `/live`, `/receipt`, event
   annotation, and the device reads we just locked to `actor_denial`
   (`GET /devices/{id}/`, `/sessions`, `/fields`). → Require `X-Device-Secret`
   for every device-authenticated call, reads included, not just §2–§6.
2. **Admin bypass + shared key = hole.** `require_device_secret` lets any admin
   principal through, and the shared CloudKit key is currently an admin token, so
   the secret adds nothing for app traffic until the app stops sending an admin
   key. The app must authenticate as a *device*, never admin.
3. **Issuance is unprotected.** `POST /devices/{id}/secret` is gated only by
   `actor_denial`. With the shared admin key, anyone can mint a secret for **any**
   `device_id` — and because it is one-shot, an attacker can pre-claim or grief
   real device ids (claim the id first → the real device gets 409 forever). Needs
   proof the caller is a genuine install: **Apple App Attest** on issuance (verify
   the attestation chain to Apple's App Attest Root CA, rpId ==
   SHA-256(`<TEAMID>.com.nicemohawk.MatchTracker`), a server-issued one-time
   challenge, counter 0). Store `attest_key_id` + `attest_public_key` on
   `DeviceSecret` for later assertion checks.
4. **No rotation or revocation.** One-shot 409 means a lost/rotated Keychain
   entry can never get a new secret, and a leaked secret can't be killed. Add:
   - `POST /devices/{id}/secret/rotate` — authenticate with the current secret
     (or a fresh attestation) → new secret, old invalidated.
   - `DELETE /devices/{id}/secret` (admin) → `revoked_at`; device must re-attest.
     (The `DELETE /devices/{id}` cascade already clears `device_secrets`.)
   Add `rotated_at`, `revoked_at` to the model.

## Issuance flow to implement (extends `POST /devices/{id}/secret`)

1. `GET /devices/challenge` → one-time nonce, short TTL. Rate-limit 10/hr per
   device id, 60/hr per IP (reuse the invite-join limiter).
2. `POST /devices/{id}/secret` body gains `{key_id, attestation, challenge}`;
   server verifies App Attest (above) before issuing. Replayed challenge → 409.
   Keep the current actor/`X-Device-ID` check as a second factor.

Phase 2 (optional): App Attest **assertions** (app signs the request, server
verifies against the stored public key with a monotonic counter) on high-value
writes — `receipt`, annotation.

## Migration for installs that only have the shared key

1. **Demote the shared key now** from admin → a limited device-scoped principal
   (never in `API_TOKENS`). Urgent and independent of the rest: a leaked shared
   key must not read every team.
2. **Dual-accept window:** accept both the demoted shared key and
   `X-Device-Secret`. New builds call `GET /devices/challenge` + register on first
   launch and switch to the secret; old builds keep working on the demoted key.
   Existing installs with no secret bootstrap one via the attested issuance.
3. **Sunset:** once shared-key traffic ages out (watch request logs by build),
   stop accepting it. Track to a dated plan, not indefinitely.

## Needs Ben / ops
- Ship the **Apple App Attest Root CA** PEM in the deploy env (parallels the
  entitlement root-cert gap; `cryptography` is now in the Pipfile).
- Pick the shared-key sunset date.
