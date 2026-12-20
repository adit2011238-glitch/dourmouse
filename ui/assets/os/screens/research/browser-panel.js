/* RESEARCH BROWSER: the pages opened from the Research screen, shown inside it.

   The panel owns its own tab of the native browser pane, so it never mirrors the page the owner has on the
   BROWSER screen (and that screen leaves this tab out). Nothing is shown until a source is opened here. The view
   is composited ABOVE this page's DOM, so this panel only places it over its stage (bounds follow resize, scroll
   and layout), hides it when a panel or toast is drawn over the stage, when the panel is collapsed, and always
   when the screen is left. Outside Electron there is no pane bridge: sources open in the system browser. */

import { paneModel, viewBounds, sameBounds, hostOf } from '../browser/helpers.js';
import { ownedTabs } from '../dell/helpers.js';

let mine = null; /* this screen's pane tab id, kept while the app is open */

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
  toggle.dataset.spec = 'Hides or shows the pages opened from Research. They are separate from the Browser screen.';
  head.append(lbl, addr, toggle);
  const stage = el('div', 'rs-bstage');
  const empty = el('div', 'rs-bempty muted');
  stage.append(empty);
  host.append(head, stage);

  let collapsed = false;
  /* only this screen's own tab is ever modelled or shown */
  const own = (s) => {
    const tab = ((s && s.tabs) || []).find((t) => t.id === mine);
    return tab ? paneModel(s.activeTab === mine ? s : { ...tab, tabs: [] }) : paneModel(null);
  };
  let front = false; /* this screen's tab is the pane's active one */
  let ownerTab = null;
  let model = paneModel(null);
  const apply = (s) => { front = Boolean(s) && mine !== null && s.activeTab === mine; model = own(s); paint(); schedule(); };
  let shown = false;
  let last = null;
  let raf = 0;
  let gone = false;
  const safe = (p) => { try { Promise.resolve(p).catch(() => {}); } catch (err) { /* the window is going away */ } };

  function paint() {
    if (!pane) {
      empty.textContent = 'Sources open in your system browser outside the Mac app.';
    } else {
      empty.textContent = model.url ? '' : 'Sources you open from Research appear here.';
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
    const want = Boolean(b) && front && Boolean(model.url) && !model.error && !ctx.overlays.open();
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
    ctx.host.onPaneState(apply);
    safe(Promise.resolve(pane.state()).then(async (s) => {
      ownerTab = s && s.activeTab;
      if (((s && s.tabs) || []).some((t) => t.id === mine)) {
        await pane.selectTab(mine);
        s = await pane.state();
      }
      if (!gone) apply(s);
    }));
    ctx.signal.addEventListener('abort', () => {
      gone = true;
      ro.disconnect();
      sp.removeEventListener('scroll', schedule);
      if (raf) cancelAnimationFrame(raf);
      if (shown) safe(pane.hide());
      shown = false;
      if (ownerTab && !ownedTabs.has(ownerTab)) safe(pane.selectTab(ownerTab));
    });
  }
  paint();
  schedule();

  return {
    async open(url) {
      if (!pane) { ctx.host.openExternal(url); return; }
      try {
        const s = await pane.state();
        if (((s && s.tabs) || []).some((t) => t.id === mine)) {
          await pane.selectTab(mine);
          await pane.navigate(url);
        } else {
          const made = await pane.newTab(url);
          if (!made || !made.ok) throw new Error((made && made.error) || 'the browser did not open a tab');
          mine = made.id;
          ownedTabs.add(mine);
        }
        apply(await pane.state());
        collapsed = false;
        stage.hidden = false;
        toggle.textContent = 'Hide';
        host.scrollIntoView({ block: 'nearest' });
      } catch (err) {
        ctx.toasts.show({ level: 'error', title: 'Could not open the source', detail: (err && err.message) || String(err) });
      }
    },
  };
}
