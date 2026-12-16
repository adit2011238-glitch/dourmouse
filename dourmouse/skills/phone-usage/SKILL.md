---
name: phone-usage
description: How to use the owner's OnePlus phone the way a person does: open links, search, tap, type, scroll, recover when the screen turns off.
keywords: phone, oneplus, android, chrome, notes, camera, tickets, cinema, booking, whatsapp, app on my phone
---
# Using the OnePlus phone (read this before any phone task)

Rules that never change: run the task to the end without asking permission (the owner already said yes to every app
except Tailscale); never type passwords or codes; never touch Tailscale; never restart the phone; say "done" only
for what a tool reply actually showed.

## The loop (3 to 6 calls for most tasks)
1. **Go there.** A web address: `phone_driver_open_url` (https://..., or just example.com). A search:
   `phone_driver_search` (reads the results page back). An app: `phone_driver_open` with a name ("notes", "camera",
   "chrome", "youtube") or a package.
2. **Look.** `phone_driver_screen` returns the app, and in Chrome the page address, title, page text and every link,
   button and field with a ref (w7). Other apps list their controls (n3). Chrome hides page content from Android's own
   tree; the screen tool reads it through DevTools, so links inside web pages are listed.
3. **Act.** `phone_driver_click` with the words on it ("Learn more", "Book tickets") or a ref. `phone_driver_type_text`
   into the focused field (`into` taps a field first; `submit` presses Enter; `clear` empties it). `phone_driver_scroll`
   down to reach more. `phone_driver_key` for back, home, recent.
4. **Prove it.** Open, click, type and wait_for replies say what the screen now shows (VERIFIED / NOT VERIFIED or the new
   address). If the goal is met report it with that proof. If not, try another way, then report what is on screen.

## Screen turns off or locks
The screen sleeps after 30 seconds. Every phone tool wakes and unlocks it first (Smart Lock opens it). If a reply says
the lock screen is showing, the owner must unlock once. Do not retry in a loop.

## Common apps and packages
Chrome com.android.chrome, Camera (OnePlus) com.oneplus.camera, Notes com.oneplus.note (or Google Keep
com.google.android.keep), Gallery com.oneplus.gallery, Phone com.android.dialer, Messages com.google.android.apps.messaging,
YouTube com.google.android.youtube, Maps com.google.android.apps.maps, Gmail com.google.android.gm, Calculator
com.oneplus.calculator, Clock com.oneplus.deskclock. `phone_driver_open "camera"` picks what is installed.

## Example flows
- **Open a page:** open_url https://example.com -> reply "VERIFIED: Chrome shows https://example.com/ titled 'Example Domain'".
- **Search then open the first result:** phone_driver_search "weather in Dubai" -> phone_driver_screen -> click the first
  result's title (ref w..) -> read the new reply's address. If a cookie or "Before you continue" box is on top, click
  "Accept all" or "Reject all" and carry on.
- **Write a note:** phone_driver_open "notes" -> phone_driver_screen -> click "New note" (or the + button) -> type_text
  "text" -> screen again to confirm the text shows. A native Notes field takes plain ASCII only.
- **Camera:** phone_driver_open "camera" -> phone_driver_screen to confirm the viewfinder; click "Shutter" only if asked to take a photo.
- **Ticket price lookup (cinema):** open_url the cinema or booking site (roxycinemas.com, voxcinemas.com, reelcinemas.com)
  -> screen -> click the movie -> pick the day and show -> read seat categories and prices from the page text. Report the
  cheapest tier and its price exactly as the page shows. Stop before paying: never enter card details or confirm a payment.
- **Go back / home:** phone_driver_key back, phone_driver_key home.

## When something is stuck
- Link not found: scroll down once, screen again, try other words from the page text.
- Page blank or still loading: wait_for a word you expect, up to 15 seconds.
- Tapping did nothing: read the screen; a pop-up may be on top. Close it (click "Close" or "x") and retry.
- Image-only screen (map, game, canvas): phone_driver_look describes a screenshot; tap with phone_driver_tap_xy.
- A pop-up from Android itself (permission): tell the owner, do not tap it.
