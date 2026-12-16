/* SETTINGS: how Dourmouse is set up on this Mac. Every value is a real read of
   /api/os/settings/summary (the socket the server is bound to, the config
   file, the loaded models) and of the orchestrator-model route. A section
   that cannot be read says so in its own words; nothing is filled in.

   Nothing changes with one click. A switch, the shell choice, the librarian
   folders, RESET and above all AUTO APPROVE each open a card that says what
   will happen and what it does not touch; only APPROVE saves. Background
   switches take effect at the next launch and say so. Reduced motion has no
   override in the shell yet, so it shows what the OS says and nothing more.
   TEST ALL checks keys and reachability and sends no prompt. */

import { html, setHtml } from '../../kit/html.js';
import { states } from '../../kit/states.js';
import { confirmHere } from '../../kit/confirm-card.js';
import { isAbort } from '../../core/api.js';
import { TEXT_SIZES } from '../../core/prefs.js';
import { wallpaperRows } from './wallpaper.js';
import { mountAskPanel } from './ask-panel.js';
import {
  groupFeatures, featurePrompt, choicePrompt, foldersPrompt, parseFolders, togglePrompt, shellPrompt, resetPrompt, shellChoices,
  keyTag, tokenTag, bindLine, orchestratorSource, localModelRow, backendRow, osReducedMotion, SHELL_WORD,
  CONSENT_CHOICES, consentPrompt, privateModePrompt, providerPrompt, providerTag,
} from './helpers.js';

const reloaders = new WeakMap();

export default {
  id: 'SETTINGS',
  sub: 'preferences',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const st = { wp: null, wpThumbs: {}, sum: null, sumError: null, staleMsg: '', orch: null, orchError: null, orchLoading: true, test: null, testing: false, priv: null };

    root.dataset.state = 'loading';
    setHtml(root, html`
      <div class="set-note" id="setNote" role="status" hidden></div>
      <div id="setConfirm"></div>
      <div class="grid2">
        <div class="card"><div class="lbl">Shell</div><div id="setShell" data-region></div></div>
        <div class="card"><div class="lbl">Models</div><div id="setModels" data-region></div></div>
      </div>
      <div class="card set-gap"><div class="lbl">Privacy</div><div id="setPrivacy" data-region></div></div>
      <div class="card set-gap"><div class="lbl">Appearance</div><div id="setLook" data-region></div></div>
      <div class="card set-gap"><div class="lbl">Ask panel</div><div id="setAskPanel" data-region></div></div>
      <div class="card set-gap"><div class="lbl">Remote access</div><div id="setAccess" data-region></div></div>
      <div class="card set-gap"><div class="lbl">Background</div><div id="setFeatures" data-region></div></div>
      <div class="card set-gap"><div class="lbl">Behaviour</div><div id="setBehaviour" data-region></div></div>`);
    const $ = (id) => root.querySelector('#' + id);
    const noteEl = $('setNote');
    const confirmEl = $('setConfirm');
    const shellEl = $('setShell');
    const modelsEl = $('setModels');
    const lookEl = $('setLook');
    const accessEl = $('setAccess');
    const featEl = $('setFeatures');
    const behEl = $('setBehaviour');
    const privEl = $('setPrivacy');
    mountAskPanel($('setAskPanel'), ctx);
    const regions = [shellEl, modelsEl, accessEl, featEl, behEl];

    const note = (text, tone) => {
      noteEl.hidden = !text;
      noteEl.textContent = text || '';
      noteEl.dataset.tone = tone || '';
    };

    /* ---------------- privacy (PRIV-5) ---------------- */
    async function loadPrivacy() {
      try {
        const d = await ctx.api.get('/api/os/settings/privacy');
        if (ctx.signal.aborted) return;
        st.priv = d;
        paintPrivacy();
      } catch (err) {
        if (isAbort(err)) return;
        states.error(privEl, err, { title: 'Could not read the privacy settings', retry: () => loadPrivacy() });
      }
    }

    function paintPrivacy() {
      const p = st.priv;
      if (!p) return;
      const sources = Array.isArray(p.sources) ? p.sources : [];
      const providers = Array.isArray(p.providers) ? p.providers : [];
      privEl.dataset.state = 'populated';
      setHtml(privEl, html`<div class="muted set-help">Never sent in any mode: passwords, Keychain items, .env files, keys, cookies, tokens, card numbers.</div>
        ${p.note ? html`<div class="muted set-err">${p.note}</div>` : ''}
        <div class="kv set-tg"><span>Private mode for every chat${p.private_mode ? html` <span class="tag ok">on</span>` : ''}</span>
          ${sw('data-privmode', 'all', p.private_mode, 'Private mode for every chat', 'When on, no sensitive source is sent to a cloud model from any chat and the tools that read them are hidden. Each chat also has its own Private switch in its toolbar.', false)}</div>
        <div class="lbl set-sec">Sources</div>
        ${sources.map((src) => html`<div class="os-row set-priv"><span class="rt"><b>${src.label}</b><span class="muted set-block">${src.what}${src.note ? '. ' + src.note : ''}</span></span>
          <span class="os-seg" role="group" aria-label="${src.label}">${CONSENT_CHOICES.map((c) => html`<button type="button" aria-selected="${String(c.id === src.decision)}" data-consent="${src.id}" data-decision="${c.id}" data-spec="${c.spec}">${c.label}</button>`)}</span></div>`)}
        <div class="lbl set-sec">Providers</div>
        ${providers.map((pr) => {
          const t = providerTag(pr);
          return html`<div class="os-row set-priv set-prov"><span class="rt"><b>${pr.label}</b><span class="muted set-block">${pr.company}${pr.region ? ', ' + pr.region : ''}</span></span>
            <span class="tag ${t.tone}">${t.word}</span>
            <input type="checkbox" aria-label="I checked ${pr.label}'s retention and training settings" data-provider="${pr.id}" ${pr.verified ? 'checked' : ''} data-spec="Tick after you checked this account's retention and training settings yourself. Asks first."></div>`;
        })}`);
    }

    function chooseConsent(sourceId, decision) {
      const src = ((st.priv && st.priv.sources) || []).find((x) => x.id === sourceId);
      if (!src || src.decision === decision) return;
      ask(consentPrompt(src, decision), () => ctx.api.post('/api/os/settings/privacy/consent', { source: sourceId, decision }),
        src.label + ': ' + (decision === 'allow' ? 'allowed' : decision === 'deny' ? 'never sent' : 'asks next time') + '.', loadPrivacy);
    }

    function flipPrivateMode() {
      if (!st.priv) return;
      const next = !st.priv.private_mode;
      ask(privateModePrompt(next), () => ctx.api.post('/api/os/settings/privacy/private_mode', { enabled: next }),
        'Private mode for every chat is now ' + (next ? 'on' : 'off') + '.', loadPrivacy);
    }

    function markProvider(id, box) {
      const pr = ((st.priv && st.priv.providers) || []).find((x) => x.id === id);
      if (!pr) return;
      const next = !pr.verified;
      box.checked = pr.verified; /* the box changes only after APPROVE */
      ask(providerPrompt(pr, next), () => ctx.api.post('/api/os/settings/privacy/provider', { id, verified: next }),
        pr.label + (next ? ' is marked as checked.' : ' is no longer marked as checked.'), loadPrivacy);
    }

    /* ---------------- appearance (S2: Text size) ---------------- */
    function paintLook() {
      const cur = ctx.appearance.textSize();
      lookEl.dataset.state = 'populated';
      setHtml(lookEl, html`<div class="kv"><span>Text size</span><span class="os-seg" role="group" aria-label="Text size">${TEXT_SIZES.map((t) => html`<button type="button" aria-selected="${String(t.id === cur)}" data-textsize="${t.id}" data-spec="Sets the size of the text across the whole app to ${t.name.toLowerCase()}. It applies at once and is remembered.">${t.name}</button>`)}</span></div>${wallpaperRows(st.wp, st.wpThumbs)}`);
    }

    /* ---------------- wallpaper (plan 1.2) ---------------- */
    async function loadThumbs() {
      const sum = st.wp;
      st.wpThumbs = {};
      if (!sum) return;
      for (const slot of ['light', 'dark']) {
        if (!sum[slot]) continue;
        try {
          st.wpThumbs[slot] = await ctx.wallpaper.preview(slot);
        } catch (_err) {
          st.wpThumbs[slot] = null;
        }
        if (ctx.signal.aborted) return;
      }
    }

    async function wpDo(fn, okText) {
      try {
        st.wp = await fn();
        await loadThumbs();
        if (okText) note(okText, 'ok');
      } catch (err) {
        if (isAbort(err)) return;
        note('Wallpaper not changed: ' + (err && err.message ? err.message : String(err)), 'error');
      }
      if (!ctx.signal.aborted) paintLook();
    }

    function pickPhotos(slot) {
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = 'image/jpeg,image/png,image/webp';
      input.multiple = slot === 'rotation';
      input.addEventListener('change', async () => {
        const files = Array.from(input.files || []);
        for (const file of files) {
          await wpDo(() => ctx.wallpaper.upload(slot, file), files.length > 1 ? '' : 'Wallpaper set.');
        }
      });
      input.click();
    }

    async function chooseTextSize(sizeId) {
      if (sizeId === ctx.appearance.textSize()) return;
      const r = await ctx.appearance.setTextSize(sizeId);
      paintLook();
      const name = (TEXT_SIZES.find((t) => t.id === sizeId) || {}).name || sizeId;
      if (r && r.ok) note('Text size is now ' + name.toLowerCase() + '.', 'ok');
      else note('Text size is now ' + name.toLowerCase() + ' on this device. The server copy could not be saved: ' + ((r && r.error) || 'no answer') + '.', 'info');
    }

    /* ---------------- stage bar ---------------- */
    function paintActions() {
      const items = st.sum && st.sum.features && Array.isArray(st.sum.features.items) ? st.sum.features.items : null;
      ctx.chrome.setActions([
        {
          id: 'reset', label: 'Reset', kind: 'danger', disabled: !items,
          spec: 'Puts the background switches back to their defaults, after asking. It does not touch API keys, the model choice, auto approve or the shell.',
          onClick: () => resetSwitches(items),
        },
      ]);
    }

    /* ---------------- reads ---------------- */
    async function loadSummary() {
      try {
        const data = await ctx.api.get('/api/os/settings/summary');
        if (ctx.signal.aborted) return;
        st.sum = data;
        st.staleMsg = ctx.api.isStale(data) ? 'Showing the last copy this window kept. The server did not answer.' : '';
        st.sumError = null;
      } catch (err) {
        if (isAbort(err)) return;
        st.sumError = err;
      }
      paint();
    }

    async function loadOrch() {
      st.orchLoading = true;
      try {
        const data = await ctx.api.get('/api/settings/orchestrator-model');
        if (ctx.signal.aborted) return null;
        if (data && data.error) throw Object.assign(new Error(String(data.error)), { status: 200, path: '/api/settings/orchestrator-model' });
        st.orch = data;
        st.orchError = null;
      } catch (err) {
        if (isAbort(err)) return null;
        st.orchError = err;
      }
      st.orchLoading = false;
      paintModels();
      return st.orch;
    }

    /* ---------------- painting ---------------- */
    function sectionError(sec) {
      return sec && typeof sec.error === 'string' ? sec.error : '';
    }

    function paint() {
      if (!st.sum) {
        if (!st.sumError) return;
        root.dataset.state = st.sumError.offline ? 'unavailable' : 'error';
        regions.forEach((el, i) => states.error(el, st.sumError, { title: 'Could not read the settings', retry: i === 0 ? () => reload() : null }));
        paintActions();
        return;
      }
      paintShell();
      paintModels();
      paintAccess();
      paintFeatures();
      paintBehaviour();
      paintActions();
      if (st.sumError) {
        states.stale(root, 'Could not refresh: ' + st.sumError.message + ' The values below are from the last read.');
      } else if (st.staleMsg) {
        states.stale(root, st.staleMsg);
      } else {
        root.querySelectorAll(':scope > .st-stale').forEach((n) => n.remove());
        root.dataset.state = 'populated';
      }
    }

    function sw(attr, key, on, label, spec, disabled) {
      return html`<button type="button" class="os-switch" role="switch" aria-checked="${String(Boolean(on))}" aria-label="${label}" ${attr}="${key}" ${disabled ? 'disabled' : ''} data-spec="${spec}"></button>`;
    }

    function toggleRow(t) {
      const disabled = t.value === null || t.value === undefined;
      return html`<div class="kv set-tg"><span>${t.label}${t.value ? html` <span class="tag ${t.danger ? 'bad' : 'ok'}">on</span>` : ''}${disabled ? html` <span class="tag warn">unreadable</span>` : ''}</span>
        ${sw('data-toggle', t.id, t.value, t.label, t.help, disabled)}</div>${disabled && t.error ? html`<div class="muted set-help">${t.error}</div>` : ''}`;
    }

    function paintShell() {
      const sh = st.sum.shell;
      const tg = st.sum.toggles;
      const err = sectionError(sh);
      const tgErr = sectionError(tg);
      if (err && tgErr) {
        states.error(shellEl, new Error(err), { title: 'Could not read the shell settings', retry: () => reload() });
        return;
      }
      const parts = [];
      if (err) {
        parts.push(html`<div class="muted set-err">Shell choice unavailable: ${err}</div>`);
      } else {
        const choices = shellChoices(sh);
        const running = ctx.host && ctx.host.kind ? ctx.host.kind : 'browser';
        parts.push(html`<div class="kv"><span>Native shell</span><span class="os-seg" role="group" aria-label="Native shell">${choices.map((c) => html`<button type="button" aria-selected="${String(c.selected)}" data-shell="${c.value}" ${c.disabled ? 'disabled' : ''} data-spec="${c.reason || (c.value === 'auto' ? 'Electron when it is installed, pywebview otherwise. Read at the next launch, after asking.' : c.value === 'electron' ? 'The Electron shell with the browser pane. Read at the next launch, after asking.' : 'The older pywebview window. Always available. Read at the next launch, after asking.')}">${c.label}</button>`)}</span></div>
          <div class="muted set-help">Next launch: ${SHELL_WORD[sh.effective_next_launch] || sh.effective_next_launch}.${running === 'browser' ? ' Running in a browser.' : ''}${sh.invalid_value ? ' The saved value ' + sh.invalid_value + ' is not one of auto, electron or pywebview, so it is read as auto.' : ''}${sh.electron_available === false ? ' Electron is not installed in this checkout.' : ''}</div>`);
      }
      const rm = osReducedMotion(globalThis);
      parts.push(html`<div class="kv"><span>Reduced motion</span><span class="tag" data-spec="This window follows the operating system's reduced-motion setting. A forced override is not available yet: the shell stylesheet has no switch for it.">${rm === null ? 'Unknown' : rm ? 'On (System Settings)' : 'Off (System Settings)'}</span></div>`);
      if (tgErr) {
        parts.push(html`<div class="muted set-err">Auto approve unavailable: ${tgErr}</div>`);
      } else {
        const auto = tg.items.find((t) => t.id === 'auto_approve');
        if (auto) parts.push(toggleRow(auto));
      }
      shellEl.dataset.state = 'populated';
      setHtml(shellEl, html`${parts}`);
    }

    function paintModels() {
      const m = st.sum ? st.sum.models : null;
      const k = st.sum ? st.sum.keys : null;
      if (!st.sum) return;
      const mErr = sectionError(m);
      const kErr = sectionError(k);
      const rows = [];
      if (st.orchError) {
        rows.push(html`<div class="kv"><span>Orchestrator brain</span><b><span class="tag warn">unreadable</span></b></div><div class="muted set-err">${st.orchError.message}</div>`);
      } else if (st.orch && st.orch.current) {
        const src = orchestratorSource(st.orch.source);
        rows.push(html`<div class="kv"><span>Orchestrator brain</span><b><span class="tag ok">${st.orch.current}</span></b></div>${src ? html`<div class="muted set-help">${src}</div>` : ''}`);
      } else if (st.orchLoading) {
        rows.push(html`<div class="kv"><span>Orchestrator brain</span><b class="muted">reading</b></div>`);
      } else {
        rows.push(html`<div class="kv"><span>Orchestrator brain</span><b><span class="tag warn">none chosen</span></b></div>`);
      }
      if (mErr) {
        rows.push(html`<div class="muted set-err">Backend and researcher unavailable: ${mErr}</div>`);
      } else {
        rows.push(html`<div class="kv"><span>Backend in use</span><b>${m.backend || 'none'}${m.base_url ? html` <span class="muted mono">${m.base_url}</span>` : ''}</b></div>`);
        rows.push(html`<div class="kv"><span>Researcher</span><b><span class="tag ok">${m.researcher.model}</span></b></div>`);
      }
      if (kErr) {
        rows.push(html`<div class="muted set-err">Keys unavailable: ${kErr}</div>`);
      } else {
        const o = keyTag(k.OLLAMA_API_KEY);
        const g = keyTag(k.GEMINI_API_KEY);
        rows.push(html`<div class="kv"><span>Ollama Cloud</span><b><span class="tag ${o.tone}">${o.word}</span>${o.where ? html` <span class="muted">${o.where}</span>` : ''}</b></div>`);
        rows.push(html`<div class="kv"><span>Gemini</span><b><span class="tag ${g.tone}">${g.word}</span>${g.where ? html` <span class="muted">${g.where}</span>` : ''}</b></div>`);
      }
      if (!mErr) {
        const lm = localModelRow(m);
        rows.push(html`<div class="kv"><span>Local / small models</span><b><span class="tag ${lm.tone}">${lm.word}</span></b></div><div class="muted set-help">${lm.text}</div>`);
      }
      const tests = st.test;
      const testBlock = st.testing
        ? html`<div class="muted set-help" role="status">Checking every backend.</div>`
        : tests && tests.error
          ? html`<div class="muted set-err">${tests.error}</div>`
          : tests
            ? html`<div class="set-test"><div class="muted set-help">Checked ${tests.at}. Keys and reachability only.</div>${tests.rows.map((r) => html`<div class="kv"><span>${r.name}${r.model ? html` <span class="muted mono">${r.model}</span>` : ''}</span><b><span class="tag ${r.tone}">${r.word}</span></b></div>${r.detail ? html`<div class="muted set-help">${r.detail}</div>` : ''}`)}</div>`
            : '';
      modelsEl.dataset.state = 'populated';
      setHtml(modelsEl, html`${rows}<div class="set-btns"><button type="button" class="os-btn" data-testall ${st.testing ? 'disabled' : ''} data-spec="Checks that each backend has its key or is reachable, and shows the real reason when it is not. It sends no prompt to any model, so it costs nothing and does not prove a model will answer.">${st.testing ? 'Testing' : 'Test all'}</button></div>${testBlock}`);
    }

    function paintAccess() {
      const a = st.sum.access;
      const err = sectionError(a);
      if (err) {
        states.error(accessEl, new Error(err), { title: 'Could not read the access settings', retry: () => reload() });
        return;
      }
      const tk = tokenTag(a);
      accessEl.dataset.state = 'populated';
      setHtml(accessEl, html`
        <div class="kv"><span>Bind host</span><b class="mono">${bindLine(a)}</b></div>
        <div class="kv"><span>Access token</span><b><span class="tag ${tk.tone}">${tk.word}</span></b></div>
        ${a.insecure_override ? html`<div class="muted set-err">Insecure-bind override is on: the server may start beyond this Mac without a token.</div>` : ''}`);
    }

    function featureRow(f) {
      if (f.kind === 'choice') {
        return html`<div class="os-row set-feat"><span class="rt"><b>${f.label}</b><span class="muted set-block">${f.help}</span></span><span class="set-btns">${(f.choices || []).map((c) => html`<button type="button" class="os-btn" aria-pressed="${String(f.value === c.value)}" data-choice-key="${f.key}" data-choice="${c.value}" data-spec="${f.help} Asks first.">${c.label}</button>`)}</span></div>`;
      }
      const on = f.value;
      return html`<div class="os-row set-feat"><span class="rt"><b>${f.label}</b><span class="muted set-block">${f.help}</span></span>${sw('data-feature', f.key, on, f.label, f.help + ' Applies at the next launch, after asking.', typeof on !== 'boolean')}</div>`;
    }

    function paintFeatures() {
      const sec = st.sum.features;
      const err = sectionError(sec);
      if (err) {
        states.error(featEl, new Error(err), { title: 'Could not read the background switches', retry: () => reload() });
        return;
      }
      const groups = groupFeatures(sec.items);
      if (!groups.length) {
        states.empty(featEl, 'The server listed no background switches.');
        return;
      }
      featEl.dataset.state = 'populated';
      setHtml(featEl, html`<div class="muted set-help">Applied at next launch.</div>
        ${groups.map((g) => html`<div class="lbl set-sec">${g.title}</div>${g.switches.map(featureRow)}${g.folders.map((f) => html`<div class="set-folders"><label for="setFolders"><b>${f.label}</b><span class="muted set-block">${f.help}</span></label>
          <textarea id="setFolders" rows="3" data-folders="${f.key}" spellcheck="false" data-spec="One full folder path per line. Empty means Documents, Desktop and Downloads.">${(f.value || []).join('\n')}</textarea>
          <div class="set-btns"><button type="button" class="os-btn" data-folders-save="${f.key}" data-spec="Saves this list of folders for the librarian after asking. Each must be a real folder on this Mac. Applies at the next launch.">SAVE FOLDERS</button></div></div>`)}`)}`);
    }

    function paintBehaviour() {
      const tg = st.sum.toggles;
      const err = sectionError(tg);
      if (err) {
        states.error(behEl, new Error(err), { title: 'Could not read these settings', retry: () => reload() });
        return;
      }
      const rest = tg.items.filter((t) => t.id !== 'auto_approve');
      behEl.dataset.state = 'populated';
      setHtml(behEl, html`${rest.map((t) => html`${toggleRow(t)}<div class="muted set-help">${t.help}</div>`)}`);
    }

    /* ---------------- actions ---------------- */
    async function reload() {
      regions.forEach((el) => states.loading(el, 'Reading the settings'));
      await Promise.all([loadSummary(), loadOrch(), loadPrivacy()]);
    }

    /* the owner's click plus a card that says what will happen; the write runs only after APPROVE */
    function ask(prompt, run, doneText, after) {
      confirmHere(confirmEl, prompt, async () => {
        await run();
        note(doneText, 'ok');
        await (after || loadSummary)();
      });
    }

    function flipToggle(id) {
      const items = st.sum && st.sum.toggles ? st.sum.toggles.items : [];
      const t = items.find((x) => x.id === id);
      if (!t || typeof t.value !== 'boolean') return;
      const next = !t.value;
      ask(togglePrompt(t, next), () => ctx.api.post('/api/os/settings/toggle', { id, enabled: next }),
        t.label + ' is now ' + (next ? 'on' : 'off') + '.');
    }

    function flipFeature(key) {
      const items = st.sum && st.sum.features ? st.sum.features.items : [];
      const f = items.find((x) => x.key === key);
      if (!f || typeof f.value !== 'boolean') return;
      const next = !f.value;
      ask(featurePrompt(f, next), () => ctx.api.post('/api/os/settings/feature', { key, value: next }),
        f.label + ' is saved as ' + (next ? 'on' : 'off') + '. It applies at the next launch.');
    }

    function chooseFeature(key, value) {
      const items = st.sum && st.sum.features ? st.sum.features.items : [];
      const f = items.find((x) => x.key === key);
      if (!f || f.value === value) return;
      ask(choicePrompt(f, value), () => ctx.api.post('/api/os/settings/feature', { key, value }),
        f.label + ' is now ' + value + '.');
    }

    function saveFolders(key) {
      const items = st.sum && st.sum.features ? st.sum.features.items : [];
      const f = items.find((x) => x.key === key);
      const ta = root.querySelector('textarea[data-folders]');
      if (!f || !ta) return;
      const lines = parseFolders(ta.value);
      ask(foldersPrompt(f, lines), () => ctx.api.post('/api/os/settings/feature', { key, value: lines }),
        'The librarian folders are saved. They apply at the next launch.');
    }

    function chooseShell(value) {
      const sh = st.sum && st.sum.shell;
      if (!sh || sh.requested === value || !shellChoices(sh).some((c) => c.value === value)) return;
      ask(shellPrompt(value, sh), () => ctx.api.post('/api/os/settings/shell', { value }),
        'The shell is saved as ' + (SHELL_WORD[value] || value) + '. It applies at the next launch.');
    }

    function resetSwitches(items) {
      if (!items) return;
      confirmHere(confirmEl, resetPrompt(items), async () => {
        const r = await ctx.api.post('/api/os/settings/reset', { scope: 'features' });
        const stuck = Array.isArray(r.still_overridden) ? r.still_overridden : [];
        note('Reset done: ' + (r.cleared || []).length + ' saved values cleared. It applies at the next launch.' +
          (stuck.length ? ' ' + stuck.length + ' switch' + (stuck.length === 1 ? ' is' : 'es are') + ' also set by the environment and stay as they are: ' + stuck.join(', ') + '.' : ''), stuck.length ? 'info' : 'ok');
        await loadSummary();
      });
    }

    async function testAll() {
      st.testing = true;
      st.test = null;
      paintModels();
      try {
        const data = await ctx.api.get('/api/settings/orchestrator-model');
        if (ctx.signal.aborted) return;
        if (data && data.error) throw new Error(String(data.error));
        st.orch = data;
        st.orchError = null;
        st.test = { at: new Date().toLocaleTimeString(), rows: (Array.isArray(data.backends) ? data.backends : []).map(backendRow) };
      } catch (err) {
        if (isAbort(err)) return;
        st.test = { error: 'Could not check the backends: ' + err.message };
      } finally {
        st.testing = false;
        if (!ctx.signal.aborted) paintModels();
      }
    }

    root.addEventListener('click', (e) => {
      const t = e.target.closest('[data-toggle]');
      if (t) return flipToggle(t.dataset.toggle);
      const f = e.target.closest('[data-feature]');
      if (f) return flipFeature(f.dataset.feature);
      const ch = e.target.closest('button[data-choice]');
      if (ch) return chooseFeature(ch.dataset.choiceKey, ch.dataset.choice);
      /* a button only: the page's own <html data-shell="os"> also matches [data-shell], so any stray click
         used to ask to set the native shell to "os" (B-036) */
      const s = e.target.closest('button[data-shell]');
      if (s && root.contains(s)) return chooseShell(s.dataset.shell);
      const wm = e.target.closest('[data-wp-mode]');
      if (wm) return wpDo(() => ctx.wallpaper.setMode(wm.dataset.wpMode));
      const wk = e.target.closest('[data-wp-pick]');
      if (wk) return pickPhotos(wk.dataset.wpPick);
      const wr = e.target.closest('[data-wp-remove]');
      if (wr) return wpDo(() => ctx.wallpaper.remove(wr.dataset.wpRemove), 'Photo removed.');
      const ts = e.target.closest('[data-textsize]');
      if (ts) return chooseTextSize(ts.dataset.textsize);
      const fs = e.target.closest('[data-folders-save]');
      if (fs) return saveFolders(fs.dataset.foldersSave);
      if (e.target.closest('[data-testall]')) return testAll();
      const cs = e.target.closest('[data-consent]');
      if (cs) return chooseConsent(cs.dataset.consent, cs.dataset.decision);
      if (e.target.closest('[data-privmode]')) return flipPrivateMode();
      const pv = e.target.closest('[data-provider]');
      if (pv) return markProvider(pv.dataset.provider, pv);
      return undefined;
    });

    root.addEventListener('change', (e) => {
      const pl = e.target.closest('[data-wp-place]');
      if (!pl || !st.wp) return;
      const on = new Set(st.wp.config.places);
      if (pl.checked) on.add(pl.dataset.wpPlace);
      else on.delete(pl.dataset.wpPlace);
      wpDo(() => ctx.wallpaper.setPlaces(Array.from(on)));
    });

    reloaders.set(ctx, reload);
    paintLook();
    if (ctx.wallpaper) {
      st.wp = ctx.wallpaper.summary();
      if (st.wp) loadThumbs().then(() => { if (!ctx.signal.aborted) paintLook(); });
      else ctx.wallpaper.load().then((s) => { st.wp = s; return loadThumbs(); }).then(() => { if (!ctx.signal.aborted) paintLook(); }, () => {});
    }
    paintActions();
    regions.forEach((el) => states.loading(el, 'Reading the settings'));
    states.loading(privEl, 'Reading the privacy settings');
    loadSummary();
    loadPrivacy();
    await loadOrch();
  },

  async refresh(ctx, reason) {
    const fn = reloaders.get(ctx);
    if (fn && reason !== 'show') fn();
  },
};
