/* APPEMBED: web apps (Spotify) shown inside Dourmouse, in the Browser pane or in their own window on a chosen
   display. Only works inside the desktop shell, which owns the windows; in a plain browser it says so.
   Signed in once and kept: this screen never reads, stores or types a password. */

import { html, setHtml } from '../../kit/html.js';

export default {
  id: 'APPEMBED',
  sub: 'web apps inside Dourmouse',
  css: true,
  thread: false,

  async mount(root) {
    root.dataset.state = 'populated';
    setHtml(root, html`<div class="card"><div class="lbl">Embedded apps</div><div id="appEmbed" data-region></div></div>`);
    const el = root.querySelector('#appEmbed');
    el.dataset.state = 'populated';
    const shellApps = (typeof window !== 'undefined' && window.dourmouseShell && window.dourmouseShell.webapps) || null;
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
