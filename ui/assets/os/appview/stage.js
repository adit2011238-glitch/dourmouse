/* The live view of one Mac app window, with input. The page captures the window itself (getUserMedia on its own
   source id), so it is a live picture; clicks, scrolls and keys on the picture are sent to the app through the
   server (/api/os/appview/input). The Apps screen and the pop-out window both use this one module. */

/* Where a click on the picture lands inside the app window, as fractions 0 to 1 from the top left, or null when
   the click is in the black bars around a picture that is letterboxed (object-fit: contain). */
export function frameFraction(box, videoW, videoH, clientX, clientY) {
  if (!videoW || !videoH || !box.width || !box.height) return null;
  const scale = Math.min(box.width / videoW, box.height / videoH);
  const w = videoW * scale;
  const h = videoH * scale;
  const left = box.left + (box.width - w) / 2;
  const top = box.top + (box.height - h) / 2;
  const x = (clientX - left) / w;
  const y = (clientY - top) / h;
  if (x < 0 || x > 1 || y < 0 || y > 1) return null;
  return { x, y };
}

const NAMED = {
  Enter: 'enter', Tab: 'tab', Backspace: 'backspace', Delete: 'delete', Escape: 'escape',
  ArrowLeft: 'left', ArrowRight: 'right', ArrowUp: 'up', ArrowDown: 'down', Home: 'home', End: 'end',
  PageUp: 'pageup', PageDown: 'pagedown', ' ': 'space',
};

function modsOf(e) {
  const m = [];
  if (e.shiftKey) m.push('shift');
  if (e.ctrlKey) m.push('control');
  if (e.altKey) m.push('alt');
  if (e.metaKey) m.push('meta');
  return m;
}

/* A keydown to the request the server wants, or null for a key that does nothing alone (Shift, Meta...).
   Plain printable characters go as text (any layout, any language); named keys and shortcuts go as keys. */
export function keyRequest(e) {
  if (['Shift', 'Control', 'Alt', 'Meta', 'CapsLock', 'Dead', 'Process'].includes(e.key)) return null;
  const mods = modsOf(e);
  const named = NAMED[e.key];
  if (named) return { kind: 'key', key: named, modifiers: mods };
  if (e.key.length !== 1) return null;
  if (e.metaKey || e.ctrlKey) return { kind: 'key', key: e.key.toLowerCase(), modifiers: mods };
  return { kind: 'text', text: e.key };
}

/* DOM wheel deltas (pixels, down is positive) to the scroll the server wants (up is positive). */
export function wheelRequest(e, pos) {
  const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
  return { kind: 'scroll', x: pos.x, y: pos.y, dx: -Math.round(e.deltaX * unit), dy: -Math.round(e.deltaY * unit) };
}

/* mountStage(host, {api, pid, onGone, onNote}) draws a focusable live picture in host; returns {stop, focus}. */
export function mountStage(host, { api, pid, onGone, onNote }) {
  const box = document.createElement('div');
  box.className = 'av-stage';
  box.tabIndex = 0;
  const video = document.createElement('video');
  video.autoplay = true;
  video.muted = true;
  video.playsInline = true;
  box.appendChild(video);
  host.replaceChildren(box);

  let stopped = false;
  let windowId = 0;
  let stream = null;
  let queue = Promise.resolve();
  let pollTimer = 0;
  let lastMove = 0;
  let down = false;

  const note = (text) => { if (onNote) onNote(text || ''); };

  function send(req) {
    queue = queue.then(() => api.post('/api/os/appview/input', { ...req, pid })).then(() => note(''), (err) => note(err.message));
    return queue;
  }

  async function capture(id) {
    if (stream) stream.getTracks().forEach((t) => t.stop());
    stream = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: { mandatory: { chromeMediaSource: 'desktop', chromeMediaSourceId: 'window:' + id + ':0', maxFrameRate: 30 } },
    });
    video.srcObject = stream;
    windowId = id;
  }

  async function poll() {
    if (stopped) return;
    try {
      const r = await api.get('/api/os/appview/window?pid=' + pid);
      if (r.window.window_id !== windowId) await capture(r.window.window_id);
      note('');
    } catch (err) {
      if (err.status === 409 || err.status === 404) { if (onGone) onGone(err.message); return; }
      note(err.message);
    }
    if (!stopped) pollTimer = setTimeout(poll, 1500);
  }

  const pos = (e) => frameFraction(video.getBoundingClientRect(), video.videoWidth, video.videoHeight, e.clientX, e.clientY);

  box.addEventListener('pointerdown', (e) => {
    box.focus();
    const p = pos(e);
    if (!p) return;
    e.preventDefault();
    box.setPointerCapture(e.pointerId);
    down = true;
    send({ kind: 'down', x: p.x, y: p.y, button: e.button === 2 ? 'right' : 'left', count: e.detail >= 2 ? 2 : 1, modifiers: modsOf(e) });
  });
  box.addEventListener('pointermove', (e) => {
    if (!down || Date.now() - lastMove < 40) return;
    const p = pos(e);
    if (!p) return;
    lastMove = Date.now();
    send({ kind: 'drag', x: p.x, y: p.y, modifiers: modsOf(e) });
  });
  box.addEventListener('pointerup', (e) => {
    if (!down) return;
    down = false;
    const p = pos(e) || { x: 0.5, y: 0.5 };
    send({ kind: 'up', x: p.x, y: p.y, button: e.button === 2 ? 'right' : 'left', modifiers: modsOf(e) });
  });
  box.addEventListener('contextmenu', (e) => e.preventDefault());
  box.addEventListener('wheel', (e) => {
    const p = pos(e);
    if (!p) return;
    e.preventDefault();
    send(wheelRequest(e, p));
  }, { passive: false });
  box.addEventListener('keydown', (e) => {
    const req = keyRequest(e);
    if (!req) return;
    e.preventDefault();
    send(req);
  });

  poll();
  return {
    stop() {
      stopped = true;
      clearTimeout(pollTimer);
      if (stream) stream.getTracks().forEach((t) => t.stop());
    },
    focus() { box.focus(); },
  };
}
