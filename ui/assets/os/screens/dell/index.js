/* DELL: the library on the home server (films, audiobooks, books, offline Wikipedia, files), inside the app.

   Each web service is shown in the shared native browser pane, not in an iframe: the pane is a real top level
   page, so the services' own sign-ins work and stay signed in. The owner signs in there; this screen never
   reads, stores or types a password. One pane tab per service, so switching keeps your place, and leaving the
   screen hides the pane and gives the Browser screen back the tab it had. Outside the Mac app there is no pane:
   the screen offers to open the service in the browser instead. */

import { states } from '../../kit/states.js';
import { isAbort } from '../../core/api.js';
import { viewBounds, sameBounds } from '../browser/helpers.js';
import { TABS, tabId, serviceFor, findPaneTab, statusLine, ownedTabs } from './helpers.js';

const POLL_MS = 15000;
const remembered = new Map(); /* service id to pane tab id, kept while the app is open */

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function button(label, onClick) {
  const b = el('button', 'os-btn', label);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}

export default {
  id: 'DELL',
  sub: 'films, books and files on the Dell',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const pane = ctx.host.pane || null;
    let current = tabId(ctx.params.get('tab'));
    let status = null;
    let ready = ''; /* the service whose pane tab is selected and may be shown */
    let paneError = '';
    let seq = 0;
    let shown = false;
    let last = null;
    let raf = 0;
    let gone = false;
    let ownerTab = null;

    const box = el('div', 'dl');
    const bar = el('div', 'dl-bar');
    const seg = el('div', 'segs');
    seg.setAttribute('role', 'tablist');
    seg.setAttribute('aria-label', 'Library');
    const dot = el('span', 'dl-dot');
    dot.setAttribute('aria-hidden', 'true');
    const line = el('span', 'dl-state');
    line.setAttribute('role', 'status');
    const tools = el('div', 'dl-tools');
    bar.append(seg, dot, line, tools);
    const stage = el('div', 'dl-stage');
    box.append(bar, stage);
    root.replaceChildren(box); /* drops the router's loading row */

    const safe = (p) => Promise.resolve(p).catch(() => {});
    const up = () => Boolean((serviceFor(status, current) || {}).up);

    function paintTabs() {
      seg.replaceChildren(...TABS.map((t) => {
        const b = el('button', 'seg', t.label);
        b.type = 'button';
        b.setAttribute('role', 'tab');
        b.setAttribute('aria-selected', String(t.id === current));
        b.addEventListener('click', () => select(t.id));
        return b;
      }));
    }

    function paintState() {
      line.textContent = statusLine(status, current);
      const ok = status && (current === 'files' ? status.files.up : up());
      dot.dataset.state = !status ? 'wait' : ok ? 'good' : 'bad';
    }

    function paintTools() {
      tools.replaceChildren();
      if (current === 'files' || !up()) {
        tools.append(button('Check again', () => load()));
        return;
      }
      if (pane) {
        tools.append(
          button('Back', () => safe(pane.nav('back'))),
          button('Reload', () => safe(pane.nav('reload'))),
          button('Home', () => safe(pane.navigate(serviceFor(status, current).url))),
        );
      }
    }

    function note(title, detail, action) {
      const n = el('div', 'dl-note');
      n.append(el('div', 'dl-note-t', title));
      if (detail) n.append(el('div', 'dl-note-d', detail));
      if (action) n.append(action);
      return n;
    }

    function paintFiles() {
      const list = el('div', 'card dl-files');
      status.files.shares.forEach((share) => {
        const row = el('div', 'os-row dl-row');
        const name = el('div', 'dl-share');
        name.append(el('div', '', share.name), el('div', 'dl-note-d', share.url));
        const open = button('Open in Finder', async () => {
          open.disabled = true;
          try {
            await ctx.api.post('/api/os/dell/open-share', { share: share.name });
          } catch (err) {
            if (!isAbort(err)) ctx.toasts.show({ level: 'error', title: 'Could not open ' + share.name, detail: err.message });
          }
          open.disabled = false;
        });
        open.disabled = !status.files.up;
        row.append(name, open);
        list.append(row);
      });
      stage.replaceChildren(list);
    }

    function paintStage() {
      if (!status) return;
      if (!status.reachable) {
        stage.replaceChildren(note('The Dell is not reachable', 'Check that it is on, unlocked and on Tailscale.'));
      } else if (current === 'files') {
        paintFiles();
      } else if (!up()) {
        stage.replaceChildren(note('This service is not running on the Dell', serviceFor(status, current).url));
      } else if (!pane) {
        const url = serviceFor(status, current).url;
        stage.replaceChildren(note('Playing inside the app needs the Mac app', url, button('Open in browser', () => ctx.host.openExternal(url))));
      } else {
        stage.replaceChildren(paneError ? note('Could not open the page', paneError) : note('', ''));
      }
    }

    function paint() {
      paintState();
      paintTools();
      paintStage();
      schedule();
    }

    /* put the pane tab of the current service in front */
    async function openService() {
      if (!pane || !status || current === 'files' || !up()) return;
      const want = current;
      const mine = ++seq;
      const base = serviceFor(status, want).url;
      try {
        const state = await pane.state();
        if (gone || mine !== seq) return;
        let id = findPaneTab(state, base, remembered.get(want));
        if (id === null) {
          const made = await pane.newTab(base);
          if (!made || !made.ok) throw new Error((made && made.error) || 'the browser did not open a tab');
          id = made.id;
        } else {
          await pane.selectTab(id);
        }
        remembered.set(want, id);
        ownedTabs.add(id);
        if (gone || mine !== seq) return;
        paneError = '';
        ready = want;
      } catch (err) {
        if (gone || mine !== seq) return;
        paneError = err && err.message ? err.message : String(err);
      }
      paintStage();
      schedule();
    }

    function place() {
      raf = 0;
      if (gone || !pane) return;
      const want = ready === current && current !== 'files' && up() && !paneError && !ctx.overlays.open();
      if (want) {
        const r = stage.getBoundingClientRect();
        const b = viewBounds(r, r);
        if (b && !sameBounds(b, last)) {
          last = b;
          safe(pane.bounds(b));
        }
        if (b && !shown) {
          shown = true;
          safe(pane.show());
        }
      } else if (shown) {
        shown = false;
        safe(pane.hide());
      }
    }
    function schedule() {
      if (!raf && !gone) raf = requestAnimationFrame(place);
    }

    function select(id) {
      if (id === current) return;
      current = id;
      ready = '';
      paneError = '';
      seq += 1;
      paintTabs();
      paint();
      openService();
    }

    async function load() {
      try {
        const next = await ctx.api.get('/api/os/dell/status');
        if (gone) return;
        const changed = JSON.stringify(next) !== JSON.stringify(status);
        status = next;
        root.dataset.state = 'ready';
        if (!changed) return;
        paint();
        if (ready !== current) await openService();
      } catch (err) {
        if (gone || isAbort(err) || status) return;
        root.dataset.state = 'error';
        states.error(stage, err, { title: 'Could not check the Dell', retry: () => load() });
      }
    }

    if (pane) {
      /* subscribed before any await so it is in place when the pane first changes */
      const ro = new ResizeObserver(schedule);
      ro.observe(stage);
      ctx.overlays.onChange(schedule);
      safe(Promise.resolve(pane.state()).then((s) => { ownerTab = s && s.activeTab; }));
      ctx.signal.addEventListener('abort', () => {
        gone = true;
        ro.disconnect();
        if (raf) cancelAnimationFrame(raf);
        if (shown) safe(pane.hide());
        shown = false;
        if (ownerTab && !Array.from(remembered.values()).includes(ownerTab)) safe(pane.selectTab(ownerTab));
      });
    } else {
      ctx.signal.addEventListener('abort', () => { gone = true; });
    }

    root.dataset.state = 'loading';
    paintTabs();
    paintState();
    ctx.every(POLL_MS, load);
    await load();
  },
};
