/* IPHONE: the conversation held from the paired iPhone, mirrored here as it happens.

   Same look as the phone's own page (ui/iphone.html): bubbles for the person and for Dourmouse, the Mac / OnePlus /
   Both label, and a "Waiting for you" box for approvals. Reads GET /api/phone/admin/transcript every 2 seconds (the
   server writes each turn as the phone sends it and as the reply streams in). Typing here goes into the SAME
   conversation: it posts /api/chat with the phone's tab id, and the Mac's own session token authorizes it; the phone's
   token never opens this route. Approving here answers through /api/confirm like the phone does. */

import { html, setHtml } from '../../kit/html.js';
import { states } from '../../kit/states.js';
import { agoLabel } from '../../kit/format.js';
import { isAbort } from '../../core/api.js';
import { entryText, timeOf, openApprovals, TARGETS } from './helpers.js';

const POLL_MS = 2000;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

export default {
  id: 'IPHONE',
  sub: 'chat from your iPhone',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const st = { phones: [], device: '', error: null, sig: '', target: '', busy: false, pinned: true };

    root.dataset.state = 'loading';
    setHtml(root, html`
      <div class="ip">
        <div class="ip-bar" id="ipBar" hidden></div>
        <div class="ip-wait card" id="ipWait" hidden><div class="lbl">Waiting for you</div><div id="ipWaitList"></div></div>
        <div class="ip-log" id="ipLog" data-region role="log" aria-live="polite"></div>
        <form class="ip-send" id="ipSend" hidden>
          <div class="ip-seg" id="ipTarget" role="group" aria-label="Which device"></div>
          <input class="ip-in" id="ipText" type="text" autocomplete="off" placeholder="Message" aria-label="Message">
          <button class="os-btn" id="ipGo" type="submit">Send</button>
        </form>
      </div>`);
    const $ = (id) => root.querySelector('#' + id);
    const barEl = $('ipBar'), waitEl = $('ipWait'), waitList = $('ipWaitList'), logEl = $('ipLog');
    const sendEl = $('ipSend'), textEl = $('ipText'), goEl = $('ipGo'), targetEl = $('ipTarget');

    const phone = () => st.phones.find((p) => p.device === st.device) || st.phones[0] || null;

    function paintBar() {
      barEl.hidden = st.phones.length < 2;
      barEl.replaceChildren();
      st.phones.forEach((p) => {
        const b = el('button', 'os-btn', p.name + (p.paired ? '' : ' (removed)'));
        b.type = 'button';
        b.setAttribute('aria-pressed', String(p.device === (phone() || {}).device));
        b.addEventListener('click', () => { st.device = p.device; st.sig = ''; paint(); });
        barEl.append(b);
      });
    }

    function paintTargets() {
      targetEl.replaceChildren();
      TARGETS.forEach(([label, value]) => {
        const b = el('button', 'ip-t' + (st.target === value ? ' on' : ''), label);
        b.type = 'button';
        b.addEventListener('click', () => { st.target = value; paintTargets(); });
        targetEl.append(b);
      });
    }

    function bubble(e) {
      const wrap = el('div', 'ip-row ' + (e.role === 'me' ? 'me' : 'ai'));
      const b = el('div', 'ip-b ' + (e.role === 'me' ? 'me' : 'ai'), entryText(e));
      wrap.append(b);
      const meta = [];
      if (e.role === 'me' && e.target && e.target !== 'Both') meta.push(e.target);
      else if (e.role === 'me' && e.target === 'Both') meta.push('Both');
      meta.push(timeOf(e.at));
      if (e.via === 'Mac' && e.role === 'me') meta.push('from this Mac');
      wrap.append(el('div', 'ip-meta', meta.join(' · ')));
      return wrap;
    }

    function paintLog() {
      const p = phone();
      const nearBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 80;
      logEl.replaceChildren();
      if (!p || !p.entries.length) {
        root.dataset.state = 'empty';
        states.empty(logEl, p ? 'Nothing has been said from ' + p.name + ' yet.' : 'No iPhone has talked to Dourmouse yet.', {
          hint: p ? 'Messages show here as they are sent.' : 'Pair the phone with python -m dourmouse.phone pair, then open its https address in Safari.',
        });
        sendEl.hidden = !p;
        return;
      }
      root.dataset.state = 'populated';
      let day = '';
      p.entries.forEach((e) => {
        const d = new Date(e.at * 1000).toDateString();
        if (d !== day) { day = d; logEl.append(el('div', 'ip-day', new Date(e.at * 1000).toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long' }))); }
        if (e.role === 'approval') {
          const row = el('div', 'ip-note', 'Asked: ' + e.text + (e.risk ? ' (' + e.risk + ' risk)' : '') + ' · ' + timeOf(e.at));
          logEl.append(row);
        } else if (e.role === 'answer') {
          logEl.append(el('div', 'ip-note', e.text + ' from ' + (e.via === 'Mac' ? 'this Mac' : 'the iPhone') + ' · ' + timeOf(e.at)));
        } else {
          logEl.append(bubble(e));
        }
      });
      if (nearBottom || st.pinned) logEl.scrollTop = logEl.scrollHeight;
      st.pinned = false;
    }

    function paintWaiting() {
      const p = phone();
      const open = p ? openApprovals(p.entries) : [];
      waitEl.hidden = !open.length;
      waitList.replaceChildren();
      open.forEach((a) => {
        const row = el('div', 'os-row ip-wrow');
        const t = el('div', 'ip-wtext');
        t.append(el('b', '', a.text), el('span', 'muted', a.risk ? a.risk + ' risk' : ''));
        const yes = el('button', 'os-btn', 'Approve'); yes.type = 'button';
        const no = el('button', 'os-btn', 'Deny'); no.type = 'button';
        const answer = async (approved) => {
          yes.disabled = no.disabled = true;
          try { await ctx.api.post('/api/confirm', { id: a.approval, approved, tab_id: 'iphone-' + p.device }); await load(); }
          catch (err) { if (!isAbort(err)) { yes.disabled = no.disabled = false; ctx.notify({ level: 'error', title: 'Could not answer', detail: err.message || '' }); } }
        };
        yes.addEventListener('click', () => answer(true));
        no.addEventListener('click', () => answer(false));
        row.append(t, yes, no);
        waitList.append(row);
      });
    }

    function paint() {
      paintBar();
      paintLog();
      paintWaiting();
      const p = phone();
      sendEl.hidden = !p || !p.paired;
      ctx.chrome.setSub(p ? p.name : '');
    }

    async function load() {
      try {
        const d = await ctx.api.get('/api/phone/admin/transcript');
        st.error = null;
        st.phones = (d && d.phones) || [];
        if (!st.phones.some((p) => p.device === st.device)) st.device = st.phones[0] ? st.phones[0].device : '';
        const sig = JSON.stringify(st.phones.map((p) => [p.device, p.name, p.entries.length, (p.entries[p.entries.length - 1] || {}).text, (p.entries[p.entries.length - 1] || {}).live]));
        if (sig !== st.sig) { st.sig = sig; paint(); }
      } catch (err) {
        if (isAbort(err)) return;
        st.error = err;
        root.dataset.state = 'error';
        states.error(logEl, err.message || 'Could not read the iPhone conversation.');
      }
    }

    /* Typing from the Mac: the same conversation, the same tab id as the phone's. */
    sendEl.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const p = phone();
      const text = textEl.value.trim();
      if (!p || !text || st.busy) return;
      st.busy = true; goEl.disabled = true; textEl.value = '';
      const prompt = st.target ? '(Use the ' + st.target + ' for this.) ' + text : text;
      try {
        await ctx.api.stream('/api/chat', { prompt, voice: true, tab_id: 'iphone-' + p.device, screen: 'HOME' }, () => {});
      } catch (err) { if (!isAbort(err)) ctx.notify({ level: 'error', title: 'Could not send', detail: err.message || '' }); }
      finally { st.busy = false; goEl.disabled = false; st.pinned = true; await load(); textEl.focus(); }
    });

    paintTargets();
    await load();
    ctx.every(POLL_MS, () => load());
    ctx.every(700, () => (st.busy ? load() : null)); /* faster while a message sent from here is being answered */
  },
};
