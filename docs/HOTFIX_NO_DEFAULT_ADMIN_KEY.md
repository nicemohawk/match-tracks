# Hotfix: retire the built-in `hi-bob` admin key (Ben deploys)

Branch `fix/claude_cli_no-default-admin-key`, cut from deployed 30c7e11. With
`ENV=prod`, the app now reads `API_TOKENS` (JSON) from the environment and
refuses to boot without it. Nothing else changes. This order keeps current
installs working throughout:

```
KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
ssh dokku@service.nicemohawk.com config:set --no-restart match-tracks API_TOKENS="{\"$KEY\":\"operator\",\"hi-bob\":\"legacy\"}"
git push dokku fix/claude_cli_no-default-admin-key:refs/heads/main   # deploy; both keys work
# CloudKit dashboard → public DB → apiKey record → set to $KEY; wait for installs to refetch
ssh dokku@service.nicemohawk.com config:set match-tracks API_TOKENS="{\"$KEY\":\"operator\"}"   # drops hi-bob, restarts
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: APIKey hi-bob' -H 'Content-Type: application/json' -d '{}' http://match-tracks.service.nicemohawk.com/devices/   # expect 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: APIKey $KEY" -H 'Content-Type: application/json' -d '{}' http://match-tracks.service.nicemohawk.com/devices/   # expect 400 (authenticated)
```
If the app crash-loops after deploy, `dokku logs match-tracks` shows
`ENV=prod requires API_TOKENS`: run the first `config:set` again without `--no-restart`.
