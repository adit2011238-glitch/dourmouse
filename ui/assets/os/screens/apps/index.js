/* APPS: every app installed on this Mac, shown live inside Dourmouse.
   A grid of all apps with search. Clicking one opens it (launching it if it is closed) in its own tab, like a
   browser tab: the live window with real clicks and keys. A tab can be sent to its own window on the laptop
   screen or an external monitor. A switch lets the AI use that app (the Apps access screen's allow list). */

import { mountStage } from '../../appview/stage.js';
import { filterApps, screenCard, isAllowed, initial } from './grid.js';
import { paneUrl, switchView, errorText, trustView, resumePrompt, allowPrompt, GRANTS, grantFor } from './helpers.js';
import { confirmHere } from '../../kit/confirm-card.js';
import { PERMISSIONS, openPane, readSeen, markSeen } from './walkthrough.js';

const open = []; /* open tabs, kept while Dourmouse is open: {pid, name, path, bundle_id, icon, popout} */
const view = { active: 'grid', query: '', apps: null, icons: {} };

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function button(label, onClick, cls = 'os-btn') {
  const b = el('button', cls, label);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}

function iconNode(app, icons) {
  const url = icons[app.path];
  if (url) { const i = el('img', 'av-icon'); i.src = url; i.alt = ''; return i; }
  return el('div', 'av-icon av-icon-none', initial(app.name));
}

export default {
  id: 'APPS',
  sub: 'open your apps',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const shell = (typeof window !== 'undefined' && window.dourmouseShell && window.dourmouseShell.appview) || null;
    const st = { info: { screenAccess: 'granted', displays: [] }, allowed: [], stage: null, offPopout: null, note: '', status: null };
    root.dataset.state = 'populated';
    const tabs = el('div', 'av-tabs');
    const body = el('div', 'av-body');
    root.replaceChildren(el('div', 'av', ''));
    const wrap = root.firstChild;
    wrap.append(tabs, body);

    if (shell) {
      try { st.info = (await shell.info()) || st.info; } catch (_) { /* granted is assumed */ }
      st.offPopout = shell.onPopoutClosed((key) => {
        const t = open.find((x) => String(x.pid) === String(key));
        if (t) { t.popout = null; paint(); }
      });
    }
    try { st.allowed = (await ctx.api.get('/api/os/apps/allowed')).allowed || []; } catch (_) { /* the switch shows off */ }
    const confirmEl = el('div', 'av-confirm');

    async function loadStatus() {
      try { st.status = await ctx.api.get('/api/os/apps/status'); } catch (_) { st.status = null; }
      paintActions();
      if (view.active === 'grid') paintFoot();
    }

    function paintActions() {
      const engaged = Boolean(st.status && st.status.kill && st.status.kill.engaged);
      ctx.chrome.setActions([{
        id: 'stop', label: 'STOP', kind: 'danger', disabled: engaged || !st.status,
        spec: 'Stops Dourmouse from using any app until you resume. Always safe.',
        onClick: async () => {
          try { await ctx.api.post('/api/os/apps/kill', { reason: 'Stopped from the Apps screen' }); st.note = 'Stopped.'; } catch (err) { st.note = errorText(err); }
          await loadStatus();
        },
      }]);
    }

    /* The small line under the grid: OnePlus switch, resume after a stop, and the one permission that is missing. */
    const foot = el('div', 'av-foot');
    function paintFoot() {
      foot.replaceChildren();
      if (!st.status) return;
      const sw = switchView(st.status.kill);
      const row = el('div', 'av-foot-row');
      row.append(el('span', '', 'OnePlus'));
      const s = el('button', 'os-switch');
      s.type = 'button';
      s.setAttribute('role', 'switch');
      s.setAttribute('aria-checked', sw.on ? 'true' : 'false');
      s.setAttribute('aria-label', 'OnePlus control');
      s.dataset.oneplusSwitch = '';
      s.dataset.on = sw.on ? '1' : '0';
      s.append(document.createElement('i'));
      s.addEventListener('click', async () => {
        try { await ctx.api.post('/api/os/phone_driver/switch', { on: !sw.on }); } catch (err) { st.note = errorText(err); paintGrid(); return; }
        loadStatus();
      });
      row.append(s);
      foot.append(row);
      if (st.status.kill && st.status.kill.engaged) {
        const r = el('div', 'av-foot-row');
        r.append(el('span', '', 'Apps are stopped.'), button('Resume', () => confirmHere(confirmEl, resumePrompt(), async () => {
          try { await ctx.api.post('/api/os/apps/resume', {}); } catch (err) { throw new Error(errorText(err)); }
          await loadStatus();
        })));
        foot.append(r);
      }
      if (trustView(st.status).tone !== 'ok') {
        const r = el('div', 'av-foot-row');
        r.append(el('span', '', 'Dourmouse needs permission to control other apps.'), button('Open settings', () => {
          const o = openPane(ctx, PERMISSIONS.find((p) => p.id === 'accessibility'));
          st.note = o.text; paintGrid();
        }));
        foot.append(r);
      }
    }

    function stopStage() { if (st.stage) { st.stage.stop(); st.stage = null; } }

    function paintTabs() {
      tabs.replaceChildren();
      const grid = button('Apps', () => go('grid'), 'av-tab' + (view.active === 'grid' ? ' on' : ''));
      tabs.appendChild(grid);
      for (const t of open) {
        const tab = el('div', 'av-tab' + (view.active === t.pid ? ' on' : ''));
        tab.appendChild(iconNode(t, view.icons));
        tab.firstChild.classList.add('av-tab-icon');
        const name = button(t.name, () => go(t.pid), 'av-tab-name');
        const x = button('\u00d7', () => closeTab(t), 'av-tab-x');
        x.title = 'Close tab';
        tab.append(name, x);
        tabs.appendChild(tab);
      }
    }

    function go(where) { view.active = where; paint(); }

    function closeTab(t) {
      if (t.popout && shell) shell.closePopout(t.popout);
      open.splice(open.indexOf(t), 1);
      if (view.active === t.pid) view.active = 'grid';
      paint();
    }

    async function loadApps() {
      if (view.apps) return;
      try { view.apps = (await ctx.api.get('/api/os/appview/apps')).apps || []; }
      catch (err) { view.apps = []; st.note = err.message; }
      if (view.apps.length) {
        for (let i = 0; i < view.apps.length; i += 20) {
          const chunk = view.apps.slice(i, i + 20).map((a) => a.path);
          try { Object.assign(view.icons, (await ctx.api.post('/api/os/appview/icons', { paths: chunk })).icons); } catch (_) { /* letters stand in */ }
          if (ctx.signal.aborted) return;
          if (view.active === 'grid') paintGrid();
          paintTabs();
        }
      }
    }

    async function launch(app) {
      const known = open.find((t) => t.path === app.path);
      if (known) { go(known.pid); return; }
      st.note = 'Opening ' + app.name + '\u2026';
      paint();
      try {
        const r = await ctx.api.post('/api/os/appview/open', { path: app.path });
        const dup = open.find((t) => t.pid === r.pid);
        if (!dup) open.push({ pid: r.pid, name: app.name, path: app.path, bundle_id: app.bundle_id, popout: null });
        st.note = '';
        go(r.pid);
      } catch (err) {
        st.note = err.message;
        paint();
      }
    }

    function paintGrid() {
      const box = el('div', 'av-grid-wrap');
      const search = el('input', 'av-search');
      search.type = 'search';
      search.placeholder = 'Search apps';
      search.value = view.query;
      search.setAttribute('aria-label', 'Search apps');
      const grid = el('div', 'av-grid');
      const fill = () => {
        grid.replaceChildren();
        for (const a of filterApps(view.apps || [], view.query)) {
          const tile = button('', () => launch(a), 'av-tile');
          tile.append(iconNode(a, view.icons), el('span', 'av-name', a.name));
          grid.appendChild(tile);
        }
      };
      search.addEventListener('input', () => { view.query = search.value; fill(); });
      fill();
      box.append(search);
      if (st.note) box.append(el('div', 'av-note', st.note));
      box.append(view.apps ? grid : el('div', 'av-note', 'Reading your apps\u2026'));
      paintFoot();
      box.append(foot, confirmEl);
      body.replaceChildren(box);
      if (!view.query) search.focus();
    }

    function paintApp(t) {
      const bar = el('div', 'av-bar');
      bar.append(el('b', 'av-title', t.name));
      const seg = el('div', 'av-seg');
      seg.append(el('span', 'av-seg-l', 'Show on'));
      const monitors = st.info.displays.filter((d) => !d.internal).length;
      for (const [label, spec] of [['Laptop', 'laptop'], ['Monitor', 'monitor']]) {
        const b = button(label, () => popout(t, spec), 'av-seg-b');
        if (spec === 'monitor' && !monitors) { b.disabled = true; b.title = 'No external monitor found'; }
        if (!shell) b.disabled = true;
        seg.appendChild(b);
      }
      bar.append(seg);
      const ai = el('label', 'av-ai');
      const sw = el('input');
      sw.type = 'checkbox';
      sw.checked = isAllowed(st.allowed, t);
      sw.addEventListener('change', async () => {
        const on = sw.checked;
        sw.checked = !on; /* it flips only once the server has said yes */
        if (!on) {
          try { await ctx.api.post('/api/os/apps/deny', { app: t.name, bundle_id: t.bundle_id }); st.allowed = (await ctx.api.get('/api/os/apps/allowed')).allowed || []; sw.checked = false; } catch (err) { paintNote(errorText(err)); }
          return;
        }
        const grant = grantFor(GRANTS[0].id);
        const row = { name: t.name, bundle_id: t.bundle_id };
        confirmHere(confirmEl, allowPrompt(row, grant), async () => {
          try { await ctx.api.post('/api/os/apps/allow', { app: t.name, bundle_id: t.bundle_id || undefined, minutes: grant.minutes === null ? undefined : grant.minutes }); } catch (err) { throw new Error(errorText(err)); }
          st.allowed = (await ctx.api.get('/api/os/apps/allowed')).allowed || [];
          sw.checked = true;
        });
      });
      ai.append(sw, el('span', '', 'Let the AI use this app'));
      bar.append(ai);
      const area = el('div', 'av-area');
      const noteEl = el('div', 'av-note', '');
      noteEl.setAttribute('role', 'status');
      body.replaceChildren(bar, area, noteEl, confirmEl);
      const card = screenCard(st.info.screenAccess);
      if (card) {
        const c = el('div', 'av-card');
        c.setAttribute('role', 'alert');
        c.append(el('b', '', card.title), el('div', '', card.steps));
        c.append(button('Open Screen Recording settings', () => {
          if (!ctx.host.openExternal(paneUrl('Privacy_ScreenCapture'))) paintNote('Open System Settings yourself, then Privacy & Security, then Screen Recording.');
        }));
        area.replaceChildren(c);
        return;
      }
      if (t.popout) {
        const c = el('div', 'av-card');
        c.append(el('b', '', t.name + ' is showing in its own window'));
        c.append(button('Bring it back here', () => { shell.closePopout(t.popout); t.popout = null; paint(); }));
        area.replaceChildren(c);
        return;
      }
      st.stage = mountStage(area, {
        api: ctx.api, pid: t.pid,
        onNote: (text) => paintNote(text),
        onGone: () => { closeTab(t); st.note = t.name + ' was closed.'; paint(); },
      });
      st.stage.focus();
    }

    function paintNote(text) {
      const n = body.querySelector('.av-note');
      if (n) n.textContent = text === undefined ? st.note : text;
    }

    async function popout(t, display) {
      const r = await shell.popout({ pid: t.pid, title: t.name, display });
      if (r && r.ok) { t.popout = r.key; paint(); } else paintNote((r && r.error) || 'Could not open the window.');
    }

    function paint() {
      stopStage();
      paintTabs();
      const t = open.find((x) => x.pid === view.active);
      if (!t) { view.active = 'grid'; paintGrid(); } else paintApp(t);
    }

    ctx.events.on('app_driver_indicator', () => loadStatus());
    ctx.events.onResync(() => loadStatus());
    ctx.signal.addEventListener('abort', () => { stopStage(); if (st.offPopout) st.offPopout(); });
    paint();
    loadStatus();
    readSeen(ctx).then((seen) => (seen === false ? markSeen(ctx) : ''));
    loadApps().then(() => { if (view.active === 'grid') paintGrid(); });
  },
};
