# Review: `feature/claude_cli_s07-attest-dev-aaguid`

**Scope: line-reviewed — `git diff feature/claude_cli_s06-ugc-moderation feature/claude_cli_s07-attest-dev-aaguid`**

Files covered: `docs/DEPLOY_RUNBOOK.md`, `match_tracks/attest.py`, `tests/test_device_credentials.py`.

The change does what it says. `appattestdevelop` is rejected with
`development_attestation_not_allowed` unless `ATTEST_ALLOW_DEVELOPMENT` is truthy. Any
AAGUID other than production or development is still `aaguid_invalid`. The check runs
after chain and nonce verification, so a development attestation is still fully verified
when admitted. The runbook is accurate: TestFlight and App Store distribution always
attests in Apple's production environment, while development-signed builds default to the
development environment. The synthetic tests now default to the production AAGUID, which
closes the s02 gap where the production value was never tested.

---

### S07-1 — `ATTEST_ALLOW_DEVELOPMENT` isn't hard-disabled under `ENV=prod`
- **Severity:** low
- **Location:** `match_tracks/attest.py:62-73`
- **What's wrong:** The repo's other non-production bypasses (`DEV_ACCEPT_ANY_API_KEY`, `ATTEST_ALLOW_UNVERIFIED`, `ENTITLEMENT_ALLOW_UNVERIFIED`) are forced off when `ENV=prod`. This flag is honoured in prod from either app config or the raw env. Development builds still need the team's signing identity, which limits the exposure. But a stray `ATTEST_ALLOW_DEVELOPMENT=1` on the prod app (for example, copied from staging config) silently admits debuggable `get-task-allow` builds. Nothing is logged.
- **Failure scenario:** Ops copies the staging `config:set` line to prod. Development-signed, instrumentable builds can now mint production device secrets.
- **Suggested fix:** Either ignore it under `ENV=prod` like the other bypasses, or keep it allowed but log a warning at boot and on each development attestation accepted in prod. Choose deliberately: there may be a reason to allow it (internal dev builds against prod).
- **clearly-wrong:** no (deliberate choice; the runbook says "Leave unset in prod").

### S07-2 — Two config sources with a silent precedence rule
- **Severity:** low
- **Location:** `match_tracks/attest.py:68-72`; `config.py` (no `ATTEST_ALLOW_DEVELOPMENT` key)
- **What's wrong:** Any non-`None` value in app config (for example, `False` in `instance/config.py`) silently overrides the env var. The env value is re-read from `os.environ` on every request, unlike every other setting, which is fixed at boot through `config.py`. The truthy set (`1/true/yes`, case-insensitive) also differs from `DEVICE_SECRET_DUAL_ACCEPT` (`1/true/True`). An operator who sets `ATTEST_ALLOW_DEVELOPMENT=yes` on one flag and `DEVICE_SECRET_DUAL_ACCEPT=yes` on the other gets different outcomes.
- **Suggested fix:** Add `ATTEST_ALLOW_DEVELOPMENT` to `Config` in `config.py`, parsed once from the env like the others, and use the same truthy parser for both flags.
- **clearly-wrong:** no.

### S07-3 — Test-config leak: the flag isn't reset by the `app` fixture
- **Severity:** low (test-only)
- **Location:** `tests/test_device_credentials.py:313-320` (sets `True`); `tests/conftest.py` `app` fixture (doesn't reset it)
- **What's wrong:** `test_development_attestation_accepted_when_flag_on` and `test_production_attestation_accepted_with_development_flag_on` leave `ATTEST_ALLOW_DEVELOPMENT=True` on the shared `flask_app.config`. `pinned_app` resets it, so current tests aren't affected. A later test that verifies without `pinned_app` would inherit `True` and pass a "development rejected" assertion vacuously or fail depending on order. The env-var path (`os.environ` fallback) and string parsing aren't tested.
- **Suggested fix:** Reset `ATTEST_ALLOW_DEVELOPMENT` (along with `ATTEST_APP_ID` and `ATTEST_APPLE_ROOT_CERTS_PATH`) in the `app` fixture. Add one `monkeypatch.setenv` test for the env fallback.
- **clearly-wrong:** no.

### S07-4 — The runbook claim about the watch app and widgets can't be checked from this repo
- **Severity:** info
- **Location:** `docs/DEPLOY_RUNBOOK.md:54-55`
- **What's wrong:** "Only the iOS app registers; the watch app and widgets never call the server" is a claim about the separate app repo (`nicemohawk/MatchTracker`). If the watch app ever calls device routes directly, it will 401 once dual-accept is off. App Attest isn't available on watchOS.
- **Suggested fix:** Confirm in the app repo, or note it as an assumption.
- **clearly-wrong:** no.

Not fixed by this branch but relevant to the same verifier (see `02-device-attest.md`): rotating or issuing via attestation isn't bound to the device id (S02-1, S02-4), and dual-accept skips the secret even for migrated devices (S02-2).

---

**Count by severity:** critical 0 · high 0 · medium 0 · low 3 · info 1

## Resolution (as of 47b9a53)
| ID | Severity | Status | Where / why |
|---|---|---|---|
| S07-1 | low | fixed in s14c-1 (pending) | `attest_development_allowed()` (`attest.py:62`) still honours the flag under `ENV=prod`; the prod force-off is part of s14c-1. |
| S07-2 | low | fixed | 1db1940: `ATTEST_ALLOW_DEVELOPMENT` is now parsed once in `config.py:51`, so the env fallback in `attest.py:70` never fires in practice; no dedicated parsing test. |
| S07-3 | low | deferred | Test-only, still open: `tests/conftest.py` `app` fixture does not reset the flag (`pinned_app` does, `test_device_credentials.py:315`); no env-fallback test. |
| S07-4 | info | deferred | Claim about the watch app/widgets lives in `docs/DEPLOY_RUNBOOK.md:64` and can only be confirmed in the `MatchTracker` repo; left as a documented assumption. |
