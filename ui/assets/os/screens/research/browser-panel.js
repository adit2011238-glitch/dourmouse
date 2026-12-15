/* RESEARCH BROWSER: the shared browser pane, shown inside the Research screen so the owner can watch the
   research agent read its sources.

   This is NOT a second browser. Inside the Electron app the page is the one native BrowserView the BROWSER
   screen shows and the browser agent drives over CDP. The research tools (web_search, fetch_url) open each
   search page and each page they read in that same view. The view is composited ABOVE this page's DOM, so this
   panel only places it over its stage (bounds follow resize, scroll and layout), hides it when a panel or toast
   is drawn over the stage, when the panel is collapsed, and always when the screen is left. Outside Electron
   there is no pane bridge: the panel says so and shows nothing. Nothing here needs a sign-in. */

import { paneModel, viewBounds, sameBounds, hostOf } from '../browser/helpers.js';

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function scrollParent(node) {
  for (let p = node.parentElement; p; p = p.parentElement) {
    const o = getComputedStyle(p).overflowY;
    if (o === 'auto' || o === 'scroll') return p;
  }
  return document.documentElement;
}

export function mountBrowserPanel(host, ctx) {
  const pane = ctx.host.pane || null;
  host.className = 'card rs-browser';
  const head = el('div', 'rs-bhead');
  const lbl = el('div', 'lbl', 'Browser');
  const addr = el('div', 'rs-baddr muted', '');
  const toggle = el('button', 'os-btn', 'Hide');
  toggle.type = 'button';
  toggle.dataset.spec = 'Hides or shows the browser the research agent reads its sources in. It is the same browser as the Browser screen.';
  const open = el('button', 'os-btn', 'Open in Browser');
  open.type = 'button';
  open.dataset.spec = 'Goes to the Browser screen, where you can also tell the AI what to do and take control.';
  open.addEventListener('click', () => { window.location.hash = '#/browser'; });
  head.append(lbl, addr, toggle, open);
  const stage = el('div', 'rs-bstage');
  const empty = el('div', 'rs-bempty muted');
  stage.append(empty);
  host.append(head, stage);

  let collapsed = false;
  let model = paneModel(ctx.host.paneState ? ctx.host.paneState() : null);
  let shown = false;
  let last = null;
  let raf = 0;
  let gone = false;
  const safe = (p) => { try { Promise.resolve(p).catch(() => {}); } catch (err) { /* the window is going away */ } };

  function paint() {
    if (!pane) {
      empty.textContent = 'The embedded browser only exists in the Mac app.';
    } else {
      empty.textContent = model.url ? '' : 'Pages the research agent reads appear here.';
      addr.textContent = model.url ? (model.loading ? 'Loading ' : '') + hostOf(model.url) + (model.title ? ' · ' + model.title : '') : '';
    }
    stage.dataset.empty = empty.textContent ? '1' : '0';
  }

  function place() {
    raf = 0;
    if (gone || !pane) return;
    const sr = stage.getBoundingClientRect();
    const sp = scrollParent(stage).getBoundingClientRect();
    const b = host.isConnected && host.offsetParent !== null && !collapsed ? viewBounds(sr, sp) : null;
    if (b && !sameBounds(b, last)) {
      last = b;
      safe(pane.bounds(b));
    }
    const want = Boolean(b) && Boolean(model.url) && !model.error && !ctx.overlays.open();
    if (want && !shown) {
      shown = true;
      safe(pane.show());
    } else if (!want && shown) {
      shown = false;
      safe(pane.hide());
    }
  }
  const schedule = () => { if (!raf && !gone) raf = requestAnimationFrame(place); };

  toggle.addEventListener('click', () => {
    collapsed = !collapsed;
    stage.hidden = collapsed;
    toggle.textContent = collapsed ? 'Show' : 'Hide';
    schedule();
  });

  if (pane) {
    const ro = new ResizeObserver(schedule);
    ro.observe(stage);
    const sp = scrollParent(stage);
    sp.addEventListener('scroll', schedule, { passive: true });
    ro.observe(sp); /* a window resize changes the scroll area, so this follows it */
    ctx.overlays.onChange(schedule);
    ctx.host.onPaneState((s) => { model = paneModel(s); paint(); schedule(); });
    safe(Promise.resolve(pane.state()).then((s) => { model = paneModel(s); paint(); schedule(); }));
    ctx.signal.addEventListener('abort', () => {
      gone = true;
      ro.disconnect();
      sp.removeEventListener('scroll', schedule);
      if (raf) cancelAnimationFrame(raf);
      if (shown) safe(pane.hide());
      shown = false;
    });
  }
  paint();
  schedule();
}
