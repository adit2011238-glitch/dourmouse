---
name: phone-playbook-chrome
description: Playbook for Chrome on the OnePlus: open an address, search, read a page through DevTools, click page links, fill fields, stop before payment.
keywords: chrome, browser, website, web, search, google, url, page, tab
---
# Chrome on the phone (com.android.chrome)

Chrome keeps web content out of Android's control tree, so the fast routes go through Chrome DevTools: refs like `w7`
are page links and fields, `n3` are Chrome's own controls (address bar, tabs). Status: the open, search, screen, click and
type routes are live-tested (see phone-usage); the form and consent routes below are not yet confirmed per site.

## Routes
1. **Open an address:** `phone_driver_open_url` (one intent, reuses one tab, replies VERIFIED with the address and title).
2. **Search:** `phone_driver_search "query"` opens Google results and returns the page text. Never type into the address bar.
3. **Read:** `phone_driver_screen` lists page links and fields with refs plus the page text.
4. **Click:** `phone_driver_click "words on it"` or a ref. It scrolls the element into view and says whether the page changed.
5. **Fill:** `phone_driver_type_text` with `into` (words on the field or a ref). Any characters work in a page field.
6. **Verify:** `phone_driver_wait_for "a word you expect"` after anything that loads.

## Hard stops
- Password fields are never typed into. Sign-in pages: tell the owner, they type it.
- Payment pages: stop before card details or a confirm-purchase button. Report price and what is in the basket.
- Cookie banners: pick reject or necessary-only. "Before you continue" boxes on Google: click Reject all.
- Pages that ask to install an app or allow notifications: dismiss, do not accept.

## Traps
- Sticky bars covering a button ("Quick Book"): scroll the target to the middle first; a covered click is refused, not blind.
- A link that opens a new tab has no readable address for a second: the click reply waits for it.
- Image-only pages (maps, canvases): `phone_driver_look` then `phone_driver_tap_xy`.

## Data
Traces keep the page host and element roles; page text, link labels that are not UI words, and typed values are masked.
