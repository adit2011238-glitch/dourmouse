<!-- claude-projects-attribution: {"github_login":"adit2011238-glitch"} -->
_Requested by **Adit** · [project thread](https://claude.ai/code/project/chan_015UmL1Bnd9jg1ByDw8GmVup?thread=cmsg_015UmL1Bnd9jg1ByDw8GmVupAqSVejHkxnhBznHm8ewqeY)_

## What was wrong with the signed-in Chrome embed
- "New tab" in the mirror never worked: Chrome 111+ only accepts `PUT /json/new`; we sent GET (405). Reproduced against a real Chrome and fixed.
- The "Use signed-in Chrome here" button only appeared after a separate "Connect the AI" step, and the panel silently did nothing unless the native pane was healthy and showing a page. It now connects in one click and opens regardless of pane state.
- Screenshots now use `fromSurface` so frames come from the compositor.

## Added
- Mirror tabs get a close button.
- Browser pane: "Open tab in its own window" (same profile and logins) and a full-screen toggle. Tabs new/close/switch already existed in the pane.

## Test
`pytest dourmouse/tests/test_chrome_mirror.py test_browser_tabs_shell.py test_browser_tabs_wiring.py` pass (75). Not run in the real app window: click Browser, then "Use signed-in Chrome here" in the top actions.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
