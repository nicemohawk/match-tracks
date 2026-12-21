# Hotfix: retire the built-in `hi-bob` admin key (Ben deploys)

Branch `fix/claude_cli_no-default-admin-key`, cut from deployed 30c7e11. With
`ENV=prod`, the app now reads `API_TOKENS` (JSON) from the environment and
refuses to boot without it. That is commit 1, deployable on its own.
Commit 2 (optional, separate) closes the device read routes: `GET /devices/`
is removed, and `GET /devices/<uuid>/`, `/sessions/` and `/fields/` need an API
key and answer only to that device or an admin. No app build calls these GETs.
Checked against MatchTracker `Backend.swift` (`feature/claude_cli_build-18-baseline`,
`launch-p0`, `tiers-and-captain`) and the 2019 `APIRouter.swift`: they only POST
to `/sessions` and `/fields`. So commit 2 breaks no installs. Note the
admin key is the app's shared CloudKit key, so anyone who extracts it can still
read a device's GETs. Commit 2 stops anonymous scraping; the stacked branches
replace the shared key entirely.

To deploy commit 1 only, push `a4f2984` instead of the branch tip. This order
keeps current installs working throughout:

```
KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
ssh dokku@service.nicemohawk.com config:set --no-restart match-tracks API_TOKENS="{\"$KEY\":\"operator\",\"hi-bob\":\"legacy\"}"
git push dokku fix/claude_cli_no-default-admin-key:refs/heads/main   # deploy; both keys work
# CloudKit dashboard → public DB → apiKey record → set to $KEY; wait for installs to refetch
ssh dokku@service.nicemohawk.com config:set match-tracks API_TOKENS="{\"$KEY\":\"operator\"}"   # drops hi-bob, restarts
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: APIKey hi-bob' -H 'Content-Type: application/json' -d '{}' http://match-tracks.service.nicemohawk.com/devices/   # expect 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: APIKey $KEY" -H 'Content-Type: application/json' -d '{}' http://match-tracks.service.nicemohawk.com/devices/   # expect 400 (authenticated)
curl -s -o /dev/null -w '%{http_code}\n' http://match-tracks.service.nicemohawk.com/devices/   # with commit 2: expect 405 (was 200 with every device)
```
If the app crash-loops after deploy, `dokku logs match-tracks` shows
`ENV=prod requires API_TOKENS`: run the first `config:set` again without `--no-restart`.
