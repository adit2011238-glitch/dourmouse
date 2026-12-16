/* The signed-in Dourmouse Chrome, shown in the Browser pane (finding 255).

   Pictures come from POST /api/os/browser/mirror/frame (a long poll), and mouse, wheel, key and paste go back through
   POST /api/os/browser/mirror/input as fractions of the picture, so any pane size maps onto the page. The server
   refuses keys and pasted text on Google's sign-in page and in password fields (it says why, and this view shows it).
   Nothing here reads a cookie or a password. Own tab strip: select, close, new. Address, back, forward and reload
   are driven from the Browser toolbar through navigate() and nav(). */

const TAB_POLL_MS = 1000;
const MOVE_GAP_MS = 40;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

export function createChromeView({ api, onInfo, notify }) {
  const root = el('div', 'bw-mirror');
  const tabsEl = el('div', 'bw-mirror-tabs');
  tabsEl.setAttribute('role', 'tablist');
  const stage = el('div', 'bw-mirror-stage');
  const canvas = el('canvas', 'bw-mirror-canvas');
  canvas.tabIndex = 0;
  canvas.setAttribute('aria-label', 'Signed-in Chrome page');
  const msg = el('div', 'bw-mirror-msg');
  msg.hidden = true;
  stage.append(canvas);
  root.append(tabsEl, stage, msg);
  const g = canvas.getContext('2d');

  let running = false;
  let seq = 0;
  let infoTimer = 0;
  let lastMove = 0;
  let msgTimer = 0;
  let tabsSig = '';
  let info = { url: '', title: '', back: false, fwd: false, tabs: [], signin: false };

  function say(text) {
    msg.textContent = text;
    msg.hidden = !text;
    clearTimeout(msgTimer);
    if (text) msgTimer = setTimeout(() => { msg.hidden = true; }, 6000);
  }

  function draw(b64) {
    const img = new Image();
    img.onload = () => {
      if (canvas.width !== img.width || canvas.height !== img.height) {
        canvas.width = img.width;
        canvas.height = img.height;
      }
      g.drawImage(img, 0, 0);
    };
    img.src = 'data:image/jpeg;base64,' + b64;
  }

  async function frameLoop() {
    let fails = 0;
    while (running) {
      try {
        const r = await api.post('/api/os/browser/mirror/frame', { since: seq });
        fails = 0;
        if (!running) return;
        if (r && r.data) {
          seq = r.seq;
          draw(r.data);
        } else if (r && typeof r.seq === 'number') {
          seq = Math.max(seq, r.seq);
        }
      } catch (err) {
        if (!running) return;
        fails += 1;
        if (fails === 3) say('The signed-in Chrome is not answering.');
        await new Promise((res) => setTimeout(res, Math.min(4000, 400 * fails)));
      }
    }
  }

  function paintTabs() {
    const sig = JSON.stringify(info.tabs);
    if (sig === tabsSig) return;
    tabsSig = sig;
    const nodes = info.tabs.map((t) => {
      const wrap = el('div', 'bw-mirror-tab' + (t.active ? ' on' : ''));
      wrap.dataset.tab = String(t.id);
      const pick = el('button', 'bw-mirror-pick', t.title || t.url.replace(/^https?:\/\//, '') || 'New tab');
      pick.type = 'button';
      pick.setAttribute('role', 'tab');
      pick.setAttribute('aria-selected', String(Boolean(t.active)));
      pick.title = t.url;
      pick.addEventListener('click', () => tab('select', t.id));
      const close = el('button', 'bw-mirror-x', '×');
      close.type = 'button';
      close.setAttribute('aria-label', 'Close tab');
      close.addEventListener('click', () => tab('close', t.id));
      wrap.append(pick, close);
      return wrap;
    });
    const add = el('button', 'bw-mirror-new', '+');
    add.type = 'button';
    add.setAttribute('aria-label', 'New tab');
    add.addEventListener('click', () => tab('new', 0));
    tabsEl.replaceChildren(...nodes, add);
  }

  function setInfo(r) {
    if (!r || r.ok === false) return;
    info = { url: r.url || '', title: r.title || '', back: Boolean(r.back), fwd: Boolean(r.forward), tabs: r.tabs || [], signin: Boolean(r.signin) };
    paintTabs();
    if (onInfo) onInfo(info);
  }

  async function pollInfo() {
    if (!running) return;
    try {
      setInfo(await api.post('/api/os/browser/mirror/info', {}));
    } catch (err) { /* the frame loop reports a dead Chrome */ }
    if (running) infoTimer = setTimeout(pollInfo, TAB_POLL_MS);
  }

  async function send(event) {
    try {
      const r = await api.post('/api/os/browser/mirror/input', event);
      if (r && r.blocked) say(r.blocked);
    } catch (err) {
      say('That did not reach Chrome: ' + ((err && err.message) || 'no answer'));
    }
  }

  async function tab(action, id) {
    try {
      setInfo(await api.post('/api/os/browser/mirror/tab', { action, id }));
    } catch (err) {
      say((err && err.message) || 'The tab did not change.');
    }
  }

  async function nav(action, url) {
    try {
      setInfo(await api.post('/api/os/browser/mirror/nav', { action, url: url || '' }));
    } catch (err) {
      notify({ level: 'warn', title: 'Browser', detail: (err && err.message) || 'Chrome did not navigate.' });
    }
  }

  function pos(e) {
    const r = canvas.getBoundingClientRect();
    return { fx: (e.clientX - r.left) / Math.max(1, r.width), fy: (e.clientY - r.top) / Math.max(1, r.height) };
  }

  function mods(e) {
    const m = [];
    if (e.altKey) m.push('alt');
    if (e.ctrlKey) m.push('ctrl');
    if (e.metaKey) m.push('meta');
    if (e.shiftKey) m.push('shift');
    return m;
  }

  canvas.addEventListener('mousedown', (e) => {
    canvas.focus();
    e.preventDefault();
    send({ kind: 'mouse', type: 'down', button: e.button, clicks: e.detail || 1, modifiers: mods(e), ...pos(e) });
  });
  canvas.addEventListener('mouseup', (e) => {
    e.preventDefault();
    send({ kind: 'mouse', type: 'up', button: e.button, clicks: e.detail || 1, modifiers: mods(e), ...pos(e) });
  });
  canvas.addEventListener('mousemove', (e) => {
    const now = performance.now();
    if (now - lastMove < MOVE_GAP_MS) return;
    lastMove = now;
    send({ kind: 'mouse', type: 'move', modifiers: mods(e), ...pos(e) });
  });
  canvas.addEventListener('contextmenu', (e) => e.preventDefault());
  canvas.addEventListener('wheel', (e) => {
    e.preventDefault();
    send({ kind: 'wheel', dx: e.deltaX, dy: e.deltaY, modifiers: mods(e), ...pos(e) });
  }, { passive: false });
  canvas.addEventListener('keydown', (e) => {
    /* the shell's own shortcuts (Cmd or Ctrl plus a key) stay the shell's, except paste, which arrives as a paste event */
    if (e.metaKey || e.ctrlKey) return;
    e.preventDefault();
    send({ kind: 'key', type: 'keyDown', key: e.key, code: e.code, modifiers: mods(e) });
  });
  canvas.addEventListener('keyup', (e) => {
    if (e.metaKey || e.ctrlKey) return;
    e.preventDefault();
    send({ kind: 'key', type: 'keyUp', key: e.key, code: e.code, modifiers: mods(e) });
  });
  canvas.addEventListener('paste', (e) => {
    e.preventDefault();
    const text = e.clipboardData ? e.clipboardData.getData('text/plain') : '';
    if (text) send({ kind: 'paste', text });
  });

  return {
    root,
    info: () => info,
    start() {
      if (running) return;
      running = true;
      seq = 0;
      frameLoop();
      pollInfo();
    },
    stop() {
      running = false;
      clearTimeout(infoTimer);
      clearTimeout(msgTimer);
    },
    navigate: (url) => nav('goto', url),
    nav: (action) => nav(action, ''),
    focus: () => canvas.focus(),
  };
}
