---
name: t212-monitor
description: Watch the owner's Trading 212 account (read only): portfolio, dividends, alerts. Never trades.
keywords: trading 212, t212, portfolio, holdings, dividend, stocks, isa, invest, account value
---
# Trading 212 monitor (read only)

Rules that never change: this only looks and tells. Never place, change or cancel an order, never move money, never give
investment advice. The owner makes the API key in the Trading 212 app (read permissions only) and saves it himself with
`python scripts/t212_save_key.py`. Never ask for the key or secret in chat and never type it.

## Tools (skill `t212_monitor`)
- `t212_monitor_status`: is a key saved and does it work, plus alert settings.
- `t212_monitor_portfolio`: total, cash, profit/loss, every holding with weight and gain/loss. The same data is on the Portfolio page (/portfolio).
- `t212_monitor_dividends`: newest dividend payments.
- `t212_monitor_check`: one alert pass, no AI cost. Posts to Home. Schedule it every 15 minutes as an automation (tool `t212_monitor_check`).
- `t212_monitor_settings`: change thresholds.

## Alert defaults (all plain number checks, no model calls)
- A holding moves 5% or more since the first look of the day (again at each next 5% step).
- The whole account moves 3% or more since the first look of the day.
- A new dividend appears.
- One daily summary after 21:30 local time.

## When something fails
- NOT CONFIGURED: tell the owner to make a read-only key and run the save script. Do not try another way.
- 401: key or secret wrong. 403: the key lacks that read permission. 429: too many requests, wait for the next check.
- Limits: summary once per 5s, positions once per 1s, dividends 20 per minute. The API is beta and covers Invest and ISA accounts only.
- Say numbers with their time. If a tool did not return it, do not claim it.
