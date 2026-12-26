/* APPS: a plain grid of apps. Tap one to open it.

   The tiles are the web apps Dourmouse can show itself (Spotify), then the apps running on this Mac.
   Tapping a web app opens it in the Browser pane. Tapping a Mac app asks once, in a card, whether Dourmouse
   may use it; only APPROVE sends. After that Dourmouse can read and, with your approval, operate it when you
   ask in chat or by voice. STOP in the stage bar always works. The OnePlus switch stays as one small line. */

import { html, setHtml } from '../../kit/html.js';
import { confirmHere } from '../../kit/confirm-card.js';
import { isAbort } from '../../core/api.js';
import { switchView, runningRows, errorText, allowPrompt, resumePrompt, GRANTS, grantFor, trustView } from './helpers.js';
import { openPane, PERMISSIONS, readSeen, markSeen } from './walkthrough.js';

const reloaders = new WeakMap();

export default {
  id: 'APPS',
  sub: 'open your apps',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const st = { status: null, list: null, embed: [] };
    const shellApps = (typeof window !== 'undefined' && window.dourmouseShell && window.dourmouseShell.webapps) || null;
    root.dataset.state = 'loading';
    setHtml(root, html`
      <div class="apps-note" id="appsNote" role="status" hidden></div>
      <div id="appsConfirm"></div>
      <div class="apps-grid" id="appsGrid" data-region></div>
      <div class="apps-foot" id="appsFoot"></div>`);
    const $ = (id) => root.querySelector('#' + id);
    const noteEl = $('appsNote');
    const confirmEl = $('appsConfirm');
    const gridEl = $('appsGrid');
    const footEl = $('appsFoot');

    const note = (text, tone) => {
      noteEl.hidden = !text;
      noteEl.textContent = text || '';
      noteEl.dataset.tone = tone || '';
    };

    function paintActions() {
      const engaged = Boolean(st.status && st.status.kill && st.status.kill.engaged);
      ctx.chrome.setActions([{
        id: 'stop', label: 'STOP', kind: 'danger', disabled: engaged || !st.status,
        spec: 'Stops Dourmouse from using any app until you resume. Always safe.',
        onClick: () => stopDriving(),
      }]);
    }

    function tile(kind, key, name, sub, extra) {
      return html`<button type="button" class="apps-tile" data-kind="${kind}" data-key="${key}" aria-label="Open ${name}">
        <span class="apps-ico" aria-hidden="true">${(name || '?').slice(0, 1).toUpperCase()}</span>
        <span class="apps-name">${name}</span><span class="apps-sub">${sub}</span>${extra || ''}</button>`;
    }

    function paint() {
      const rows = runningRows(st.list && st.list.running);
      const tiles = [];
      st.embed.forEach((a) => tiles.push(tile('web', a.id, a.name, 'Opens here', '')));
      const seen = new Set();
      rows.forEach((r, i) => {
        if (r.denied || seen.has(r.name)) return;
        seen.add(r.name);
        tiles.push(tile('mac', String(i), r.name, r.allowed ? 'Ready' : 'Tap to allow', ''));
      });
      if (!tiles.length) {
        setHtml(gridEl, html`<div class="muted apps-empty">No apps to show yet. Open an app on this Mac and it appears here.</div>`);
      } else {
        setHtml(gridEl, html`${tiles}`);
      }
      const sw = switchView(st.status && st.status.kill);
      setHtml(footEl, html`${st.status ? html`<div class="apps-sw"><span>OnePlus</span><button type="button" class="os-switch" role="switch" aria-checked="${sw.on ? 'true' : 'false'}" aria-label="OnePlus control" data-oneplus-switch data-on="${sw.on ? '1' : '0'}" data-spec="Turns the OnePlus and all app control on or off. Your own click only."><i></i></button></div>` : ''}
        ${st.status && st.status.kill && st.status.kill.engaged ? html`<div class="apps-fix"><span>Apps are stopped.</span> <button type="button" class="os-btn" data-resume>Resume</button></div>` : ''}
        ${st.status && trustView(st.status).tone !== 'ok' ? html`<div class="apps-fix"><span>Dourmouse needs permission to control other apps.</span> <button type="button" class="os-btn" data-pane="accessibility">Open settings</button></div>` : ''}`);
      root.dataset.state = 'populated';
      paintActions();
    }

    async function load() {
      const [status, list] = await Promise.allSettled([ctx.api.get('/api/os/apps/status'), ctx.api.get('/api/os/apps/allowed')]);
      if (ctx.signal.aborted) return;
      if (status.status === 'fulfilled') st.status = status.value;
      if (list.status === 'fulfilled') st.list = list.value;
      if (shellApps) {
        try {
          st.embed = (await shellApps.list()).apps || [];
        } catch (_err) {
          st.embed = [];
        }
      }
      const failed = [status, list].find((r) => r.status === 'rejected' && !isAbort(r.reason));
      if (failed && !st.status && !st.list) note('I can\'t reach Dourmouse right now.', 'error');
      else note('');
      paint();
    }

    async function openWeb(id) {
      const res = shellApps ? await shellApps.open({ id, target: 'pane' }) : null;
      if (!res || !res.ok) note((res && res.error) || 'Open Dourmouse in the desktop app to use this.', 'error');
    }

    function openMac(i) {
      const row = runningRows(st.list && st.list.running)[i];
      if (!row) return;
      if (row.allowed) {
        note(row.name + ' is ready. Ask Dourmouse in chat or by voice what to do in it.', 'ok');
        return;
      }
      const grant = grantFor(GRANTS[0].id);
      confirmHere(confirmEl, allowPrompt(row, grant), async () => {
        try {
          await ctx.api.post('/api/os/apps/allow', { app: row.name, bundle_id: row.bundle_id || undefined, minutes: grant.minutes === null ? undefined : grant.minutes });
        } catch (err) {
          throw new Error(errorText(err));
        }
        note(row.name + ' is ready.', 'ok');
        await load();
      });
    }

    async function stopDriving() {
      try {
        await ctx.api.post('/api/os/apps/kill', { reason: 'Stopped from the Apps screen' });
        note('Stopped.', 'ok');
      } catch (err) {
        if (!isAbort(err)) note(errorText(err), 'error');
      }
      await load();
    }

    function resume() {
      confirmHere(confirmEl, resumePrompt(), async () => {
        try {
          await ctx.api.post('/api/os/apps/resume', {});
        } catch (err) {
          throw new Error(errorText(err));
        }
        note('Resumed.', 'ok');
        await load();
      });
    }

    async function toggleSwitch(on) {
      try {
        await ctx.api.post('/api/os/phone_driver/switch', { on });
      } catch (err) {
        note(errorText(err), 'error');
      }
      await load();
    }

    root.addEventListener('click', (e) => {
      const t = e.target.closest('.apps-tile');
      if (t) return t.dataset.kind === 'web' ? openWeb(t.dataset.key) : openMac(Number(t.dataset.key));
      if (e.target.closest('[data-pane]')) {
        const r = openPane(ctx, PERMISSIONS.find((p) => p.id === 'accessibility'));
        return note(r.text);
      }
      if (e.target.closest('[data-resume]')) return resume();
      const sw = e.target.closest('[data-oneplus-switch]');
      if (sw) return toggleSwitch(sw.dataset.on !== '1');
      return undefined;
    });

    ctx.events.on('app_driver_indicator', () => load());
    ctx.events.onResync(() => load());
    reloaders.set(ctx, load);
    paintActions();
    readSeen(ctx).then((seen) => (seen === false ? markSeen(ctx) : ''));
    await load();
  },

  async refresh(ctx, reason) {
    const fn = reloaders.get(ctx);
    if (fn && reason !== 'show') fn();
  },
};
