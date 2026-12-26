# ntfy alerts and approvals for the iPhone

Dourmouse can push "needs you" alerts and approval requests to a self-hosted ntfy server (the Dell, reached over
Tailscale). An approval can be answered from the notification. Code: `dourmouse/phone/ntfy_notify.py`, route
`dourmouse/os_api/phone_ntfy.py`. Nothing is sent until you set it up. No ntfy.sh upstream relay is configured or used.

## What was touched outside the new files
- `dourmouse/webui.py`: the confirmation gate gets a `tab_id`, calls `ntfy_notify.approval_requested` and `approval_settled`,
  and `/api/phone/ntfy/answer` is let through before the login check (same as `/api/phone/pair/finish`).
- `dourmouse/attention.py`: a new "needs you" item (not an approval) also goes to ntfy, only when the feed's own native
  setting and quiet hours allow it, using the feed's own lock screen text.

## How the buttons stay safe
- The Approve and Deny buttons do not carry the phone's device token: the Mac stores only its hash, and a token in the
  notification would sit on the ntfy server. Each button carries an answer signed by the Mac (HMAC-SHA256, key derived from
  that phone's stored hash) for one approval, one decision, five minutes, one use. It works only while the phone is paired
  and not revoked. Five refused answers lock the route for a minute.
- A trading step (trade, order, broker, Trading 212, buy, sell, stocks) gets Deny and Open only. The server also refuses an
  approve for it.
- `DOURMOUSE_NTFY_HIDE_TEXT=1` shows no step text and then offers no Approve. `DOURMOUSE_NTFY_APPROVE=low|off` narrows Approve.
- Only an iPhone's own chat tab is announced, not the Mac's.

## What you do by hand
1. In ntfy on the Dell, create a user and an access token that can publish and read the topic (deny-all by default).
2. `python -m dourmouse.phone.ntfy_notify setup --url http://100.73.24.117:8095 --phone-url https://<mac>.<tailnet>.ts.net`
   prints the new random topic in your terminal and saves it in your Dourmouse config file (mode 600).
3. In that same file add `DOURMOUSE_NTFY_TOKEN=<token>` (or `DOURMOUSE_NTFY_USER` and `DOURMOUSE_NTFY_PASSWORD`). Without a login nothing is sent.
4. In the ntfy iPhone app add the server (log in) and subscribe to the topic. Restart Dourmouse.
5. `python -m dourmouse.phone.ntfy_notify status`, then `... test`.

## Limits, honestly
- ntfy's docs list the `http` action with no platform restriction (`broadcast` is Android only). I could not confirm on an
  iPhone that the button works; try one.
- Self-hosted ntfy on iOS gets instant delivery only through ntfy.sh's upstream relay (`upstream-base-url`), which sends only
  a message id to wake the phone. You have not agreed to it, so it is off. Without it, iOS delivery can be delayed, sometimes
  by a long time, and the Approve button helps only if the alert arrives in time (an approval times out after 5 minutes).
- The Approve button needs the phone to reach the Mac over Tailscale https (`DOURMOUSE_PHONE_URL`).
- Tapping the notification opens `/iphone`, the existing web app, where the waiting approval is listed.
