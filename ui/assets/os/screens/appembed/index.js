/* APPEMBED: web apps (Spotify) shown inside Dourmouse, in the Browser pane or in their own window on a chosen
   display. Only works inside the desktop shell, which owns the windows; in a plain browser it says so.
   Signed in once and kept: this screen never reads, stores or types a password. */

import { html, setHtml } from '../../kit/html.js';

/* Any Mac app: pick a window and mirror it into a Dourmouse window on the laptop or the monitor. The AI drives
   an app only through the Apps screen's allow list; this shows which listed apps it may drive. */
async function paintMirror(el, shellApps, ctx) {
  el.dataset.state = 'populated';
  if (!shellApps || !shellApps.mirrorList) { setHtml(el, html`<div class="muted ae-help">Open Dourmouse in the desktop app to mirror Mac apps.</div>`); return; }
  let res = { windows: [] };
  try { res = await shellApps.mirrorList(); } catch (err) { res = { ok: false, windows: [], error: String(err && err.message || err) }; }
  let allowed = [];
  try { const a = await ctx.api.get('/api/os/apps/allowed'); allowed = (a.allowed || []).map((x) => String(x.name || x.app || '').toLowerCase()); } catch (_) { /* the list still shows */ }
  const card = res.permission ? html`<div class="ae-perm" role="alert"><b>${res.permission.title}</b><div>${res.permission.help}</div></div>` : '';
  const err = res.error ? html`<div class="ae-perm" role="alert">${res.error}</div>` : '';
  const rows = (res.windows || []).map((w) => html`<div class="ae-btns" data-src="${w.id}"><b>${w.app}</b><span class="muted ae-title">${w.title}</span>
      <span class="muted">${allowed.includes(w.app.toLowerCase()) ? 'AI may drive' : 'AI view only'}</span>
      <button type="button" class="os-btn" data-d="laptop">ON LAPTOP</button>
      <button type="button" class="os-btn" data-d="external">ON MONITOR</button></div>`);
  setHtml(el, html`${card}${err}<div class="muted ae-help">${rows.length ? 'Pick a window to show it in its own Dourmouse window.' : (res.permission ? '' : 'No windows found.')}</div>${rows}
    <button type="button" class="os-btn ae-refresh">REFRESH</button><div class="ae-note muted" id="appMirrorNote" role="status"></div>`);
  el.querySelector('.ae-refresh').addEventListener('click', () => paintMirror(el, shellApps, ctx));
  el.querySelectorAll('[data-src] button').forEach((b) => b.addEventListener('click', async () => {
    const r = await shellApps.mirrorOpen({ source: b.closest('[data-src]').dataset.src, display: b.dataset.d });
    el.querySelector('#appMirrorNote').textContent = r && r.ok ? 'Opened.' : (r && r.error) || 'Could not open it.';
  }));
}

export default {
  id: 'APPEMBED',
  sub: 'web apps inside Dourmouse',
  css: true,
  thread: false,

  async mount(root, ctx) {
    root.dataset.state = 'populated';
    setHtml(root, html`<div class="card"><div class="lbl">Web apps</div><div id="appEmbed" data-region></div></div>
      <div class="card ae-gap"><div class="lbl">Any Mac app</div><div id="appMirror" data-region></div></div>`);
    const el = root.querySelector('#appEmbed');
    el.dataset.state = 'populated';
    const shellApps = (typeof window !== 'undefined' && window.dourmouseShell && window.dourmouseShell.webapps) || null;
    paintMirror(root.querySelector('#appMirror'), shellApps, ctx);
    if (!shellApps) { setHtml(el, html`<div class="muted ae-help">Open Dourmouse in the desktop app to use embedded apps.</div>`); return; }
    let info = { apps: [], displays: [] };
    try { info = await shellApps.list(); } catch (_) { /* shown as no apps */ }
    const monitors = info.displays.length;
    setHtml(el, html`<div class="muted ae-help">Opens the real web app inside Dourmouse, signed in once and kept. ${monitors > 1 ? monitors + ' screens found.' : 'One screen found.'}</div>
      ${info.apps.map((a) => html`<div class="ae-btns" data-embed="${a.id}"><b>${a.name}</b>
        <button type="button" class="os-btn" data-t="pane">IN BROWSER PANE</button>
        <button type="button" class="os-btn" data-t="window" data-d="laptop">WINDOW ON LAPTOP</button>
        <button type="button" class="os-btn" data-t="window" data-d="external" ${monitors > 1 ? '' : 'disabled'}>WINDOW ON MONITOR</button></div>`)}
      <div class="ae-note muted" id="appEmbedNote" role="status"></div>`);
    el.querySelectorAll('[data-embed] button').forEach((b) => b.addEventListener('click', async () => {
      const res = await shellApps.open({ id: b.closest('[data-embed]').dataset.embed, target: b.dataset.t, display: b.dataset.d });
      el.querySelector('#appEmbedNote').textContent = res && res.ok ? 'Opened.' : (res && res.error) || 'Could not open it.';
    }));
  },
};
