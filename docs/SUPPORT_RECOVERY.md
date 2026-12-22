# Support: a captain's old phone is gone

To the server a new phone is a new device. If the captain's old phone is lost, nobody
can hand over the captaincy, and on an approval team nobody can be let in. An operator
can make a member, or a phone waiting to join, the captain.

## If the old phone still opens, no support is needed
1. The new phone joins the team with the join code.
2. The old phone approves it (approval teams) and hands over with Make Captain.
3. The old phone leaves the team. Ownership passes to the new captain.

If the old phone paid for the Team plan, it is still the payer. Handing over and
leaving don't touch the subscription, so the team keeps its plan. **Don't use Delete
My Data on the old phone until the payer move (step 5) is done:** deleting detaches a
plan it pays for from the team.

## 1. The request
It arrives at the support address in the app's Settings with the team name, the
canonical team code and the waiting phone's `member_id`. Ask for nothing else: no
names, device ids, secrets or receipts.

The new phone must have asked to join. A join request lasts 14 days and is gone if the
captain declines it or changes the join code. Asking again gives a new `member_id`.

## 2. A second member confirms in the app
Ask the requester to have a current teammate confirm from inside the app. The teammate
must have been on the team before the new phone asked to join. Never act on email
alone. The captain's phone, if it still opens, shows the request and can object.

## 3. Wait 72 hours, then do a dry run
Always wait 72 hours from the first confirmation. The waiting phone and the dry run
(`recovery.earliest_action_at`) show when that is. Keep the operator key in a header
file (`DEPLOY_RUNBOOK.md`, section 4).

```
curl -s -X POST -H @"$HOME/.match-tracks-operator-header" -H 'Content-Type: application/json' \
  'https://<backend host>/operator/teams/<team code>/captain' \
  -d '{"member_id": "<member_id>", "reason": "<ticket number>", "dry_run": true}'
```

It writes nothing. Check that `team_name` matches the request, then read `refusals`:

| `refusals` | What to do |
|---|---|
| empty | Check `old_captain` (below), then go to step 4 |
| `no_confirmation` | Ask for a teammate's confirmation. One that has since left doesn't count |
| `confirmation_too_recent` | Wait until `earliest_action_at` |
| `captain_objected` | Stop. The captain has the phone and says no. No other recovery can open on that team until the captain declines the request or 14 days have passed |
| `captain_seen_since_request` | The old phone was used after the new one asked to join. If it still opens, the captain should use Make Captain on it |

`last_seen` is the time of the old phone's last request to the server, of any kind and
from any team. Until the first confirmation it is written at most once an hour; the
captain's first request after that is always recorded, so from then on
`captain_seen_since_request` is exact. `possibly_seen_since_request: true` means the
phone was seen in the hour before the new one asked to join, so it may also have been
used just after. That is not proof and refuses nothing: ask the requester when the old
phone was last used. `last_seen: "unknown"` means nothing was recorded. It does **not** mean the phone is
inactive: ask the requester what happened to it before going on. A phone that is
offline isn't seen at all, so an old time alone doesn't prove that it is gone.

**`"force": true` overrides every refusal.** Use it only when the old phone is truly
gone, for example if it was seen after the request but has since been lost or wiped.
Don't use it to skip the wait or an objection. It is audited with what it overrode,
so say why in `reason`.

## 4. Change the captain
Send the same command with `"dry_run": false`. The member becomes the only captain and
the owner; a waiting phone is let in first. The old captain stays on the team as a
player. If the call fails or times out, send it again: repeating it is harmless. If it
then answers `unknown_member`, the new phone has to ask to join again; use its new
`member_id`.

From the answer, note `new_captain.device_id`, and `original_transaction_id` and
`payer_is_new_captain` in `team_subscriptions`.

## 5. Move the payer, only after step 4
Skip this if `team_subscriptions` is empty or `payer_is_new_captain` is `true`.
**When a Team plan is involved, never do it before step 4:** the plan detaches from the
team when its new payer is neither captain nor owner.

First ask the requester to use Restore Purchases on the new phone. The server refuses
the purchase, because it belongs to the old phone, and records that. Then do a dry run:

```
curl -s -X POST -H @"$HOME/.match-tracks-operator-header" -H 'Content-Type: application/json' \
  'https://<backend host>/operator/entitlements/<original_transaction_id>/payer' \
  -d '{"device_id": "<new_captain.device_id>", "reason": "<ticket number>", "dry_run": true}'
```

Go on only if both hold, then send it with `"dry_run": false`:
- `refused_receipts` has an entry. It means the new phone sent Apple's signed receipt
  for this same subscription within the last 90 days. Without one, don't move the
  payer: someone else may be paying, and the team keeps its plan as it is.
- `detaches_team` is `false`.

The move changes which phone manages the plan here; Apple still bills the same Apple
account. The old phone can't take the subscription back by restoring purchases, so note
`previous_device_id` from the answer in the ticket. If a move was wrong, only another
payer move undoes it: the phone that lost the subscription uses Restore Purchases,
which records a refused receipt for it, and you repeat this step with that
`previous_device_id`.

## 6. Tell the requester
- They are now captain and can approve players.
- Their old phone is still listed as a player. They may remove that entry, but its
  matches then leave every team view (stats, formation, match history, events). The
  matches are not deleted, and not moved to the new phone: restoring the member brings
  them back. To keep the history in view, leave the entry.
- A removed phone can't rejoin until the captain restores it.

## What is checked by whom
| Check | By |
|---|---|
| A confirmation came from an active member's own phone, one on the team before the request, and not the waiting phone | Server |
| 72 hours have passed, the captain hasn't objected, and the captain's phone wasn't seen since the request | Server, unless forced |
| The `member_id` is an active member, or a join request under 14 days old, of an unarchived team | Server, always |
| The team ends with exactly one captain, and the change is audited (90 days) | Server, always |
| The team name matches | Operator |
| What an old or `unknown` `last_seen`, or a possible use, means, and whether the phone is truly gone before forcing | Operator |
| A receipt in `refused_receipts` was signed by Apple and came from that phone | Server |
| There is such a receipt, `detaches_team` is `false`, and the payer moves after the captain | Operator: the payer route shows this but does not refuse |
