/* The signed-in Dourmouse Chrome, shown and driven inside the Browser page.

   Google refuses sign-in in an embedded browser, so the signed-in session lives in a real Chrome. This panel mirrors
   that Chrome: it asks the backend for a frame a few times a second and sends the owner's mouse, wheel and keyboard
   back (/api/os/browser/mirror). Nothing here reads the page; it only shows the picture and forwards input. */

const FRAME_GAP_MS = 140;
const MOVE_GAP_MS = 40;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

/* Where a click on the picture lands in the page: the picture is scaled to fit, the page is in CSS pixels. */
export function toPagePoint(rect, page, clientX, clientY) {
  if (!rect || !page || !rect.width || !rect.height || !page.width || !page.height) return null;
  const x = ((clientX - rect.left) / rect.width) * page.width;
  const y = ((clientY - rect.top) / rect.height) * page.height;
  if (x < 0 || y < 0 || x > page.width || y > page.height) return null;
  return { x: Math.round(x), y: Math.round(y) };
}

export function keyMessage(type, e) {
  return {
    kind: 'key', type, key: e.key, code: e.code, keyCode: e.keyCode || 0,
    text: type === 'down' && e.key && e.key.length === 1 ? e.key : (type === 'down' && e.key === 'Enter' ? '\r' : ''),
    alt: e.altKey, ctrl: e.ctrlKey, meta: e.metaKey, shift: e.shiftKey,
  };
}

export const panels = {
  chrome(root, { head, button, close, api }) {
    let disposed = false;
    let timer = 0;
    let page = { width: 0, height: 0 };
    let target = '';
    let tabs = [];
    let lastMove = 0;
    let queue = Promise.resolve();

    const status = el('div', 'bw-mirror-status');
    const tabsEl = el('div', 'bw-mirror-tabs');
    tabsEl.style.cssText = 'display:flex;gap:2px;overflow-x:auto;';
    const addr = el('input', 'bw-search');
    addr.type = 'text';
    addr.placeholder = 'Address';
    addr.setAttribute('aria-label', 'Address in the signed-in Chrome');
    const img = el('img', 'bw-mirror-img');
    img.alt = 'The signed-in Chrome';
    img.tabIndex = 0;
    img.draggable = false;
    img.style.cssText = 'width:100%;height:auto;max-height:100%;object-fit:contain;display:block;outline:none;user-select:none;cursor:default;';
    const stage = el('div', 'bw-mirror-stage');
    stage.style.cssText = 'flex:1;min-height:0;overflow:hidden;display:flex;align-items:flex-start;justify-content:center;';
    stage.append(img);

    const nav = (action) => send({ kind: 'nav', action });
    const back = button('‹', () => nav('back'), 'Goes back one page in the signed-in Chrome.');
    const fwd = button('›', () => nav('forward'), 'Goes forward one page in the signed-in Chrome.');
    const reload = button('↻', () => nav('reload'), 'Reloads the page in the signed-in Chrome.');
    const newTab = button('+', () => tabAct({ action: 'new' }), 'Opens a new tab in the signed-in Chrome.');
    const bar = el('div', 'bw-mirror-bar');
    bar.style.cssText = 'display:flex;gap:8px;align-items:center;';
    bar.append(back, fwd, reload, addr, newTab);

    root.style.cssText += ';display:flex;flex-direction:column;height:100%;';
    close.textContent = '×';
    close.setAttribute('aria-label', 'Back to the page');
    bar.append(close);
    root.replaceChildren(bar, tabsEl, status, stage);

    function say(text) {
      status.textContent = text || '';
      status.hidden = !text;
    }

    function send(msg) {
      /* in order, one at a time, so a click never overtakes the move before it */
      queue = queue.then(() => api.post('/api/os/browser/mirror/input', { ...msg, target })).catch((err) => {
        say((err && err.message) || 'The signed-in Chrome did not answer.');
      });
      return queue;
    }

    function tabAct(msg) {
      return send({ kind: 'tab', ...msg }).then(() => poll(true));
    }

    function paintTabs() {
      tabsEl.replaceChildren(...tabs.map((t) => {
        const b = el('button', 'os-btn', (t.title || t.url || 'New tab').slice(0, 28));
        b.type = 'button';
        b.setAttribute('aria-pressed', String(t.active));
        b.addEventListener('click', () => tabAct({ action: 'activate', id: t.id }));
        const x = el('button', 'os-btn', '×');
        x.type = 'button';
        x.setAttribute('aria-label', 'Close tab');
        x.addEventListener('click', () => tabAct({ action: 'close', id: t.id }));
        const wrap = el('span', 'bw-mirror-tab');
        wrap.append(b, x);
        return wrap;
      }));
    }

    async function poll(now) {
      if (disposed) return;
      clearTimeout(timer);
      try {
        const d = await api.get('/api/os/browser/mirror' + (target ? '?target=' + encodeURIComponent(target) : ''));
        if (disposed) return;
        say('');
        page = { width: d.width, height: d.height };
        target = d.target || target;
        tabs = d.tabs || [];
        paintTabs();
        const active = tabs.find((t) => t.active);
        if (active && document.activeElement !== addr) addr.value = active.url;
        img.src = 'data:image/jpeg;base64,' + d.image;
      } catch (err) {
        if (disposed) return;
        say((err && err.message) || 'The signed-in Chrome did not answer. Use Connect the AI, then open this again.');
      }
      if (!disposed) timer = setTimeout(() => poll(false), document.hidden ? 1500 : FRAME_GAP_MS);
    }

    function point(e) {
      return toPagePoint(img.getBoundingClientRect(), page, e.clientX, e.clientY);
    }

    img.addEventListener('mousedown', (e) => {
      img.focus();
      const p = point(e);
      if (p) send({ kind: 'mouse', type: 'down', button: e.button, ...p });
      e.preventDefault();
    });
    img.addEventListener('mouseup', (e) => {
      const p = point(e);
      if (p) send({ kind: 'mouse', type: 'up', button: e.button, ...p });
      e.preventDefault();
    });
    img.addEventListener('mousemove', (e) => {
      const now = Date.now();
      if (now - lastMove < MOVE_GAP_MS) return;
      lastMove = now;
      const p = point(e);
      if (p) send({ kind: 'mouse', type: 'move', button: 0, ...p });
    });
    img.addEventListener('contextmenu', (e) => e.preventDefault());
    img.addEventListener('wheel', (e) => {
      const p = point(e);
      if (p) send({ kind: 'wheel', dx: e.deltaX, dy: e.deltaY, ...p });
      e.preventDefault();
    }, { passive: false });
    img.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') return; /* Escape still closes this panel */
      send(keyMessage('down', e));
      e.preventDefault();
    });
    img.addEventListener('keyup', (e) => {
      if (e.key === 'Escape') return;
      send(keyMessage('up', e));
      e.preventDefault();
    });
    img.addEventListener('paste', (e) => {
      const text = e.clipboardData ? e.clipboardData.getData('text') : '';
      if (text) send({ kind: 'text', text });
      e.preventDefault();
    });
    addr.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      let url = addr.value.trim();
      if (!url) return;
      if (!/^https?:\/\//i.test(url)) url = 'https://' + url;
      send({ kind: 'nav', action: 'url', url });
      img.focus();
    });

    poll(true);
    return {
      dispose() {
        disposed = true;
        clearTimeout(timer);
      },
    };
  },
};
