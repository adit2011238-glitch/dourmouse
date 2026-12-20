/* The experimental local browser model in the chat column. When it is on in Settings, a typed line goes to the
   small model on this Mac first; it shows each step, and hands the task to the usual model when it should. */

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

export function handoverText(state) {
  const steps = state.steps.length ? ' It already did: ' + state.steps.join('; ') + '.' : '';
  return state.goal + '\n\n(A small local model started this in the open tab and handed over because ' + (state.reason || 'the owner asked') + '.' + steps + ' Check the page, finish the task if needed, then answer.)';
}

export function createLocalRun({ ctx, handover, wait = (ms) => new Promise((r) => setTimeout(r, ms)) }) {
  const root = el('div', 'bw-local');
  root.hidden = true;
  root.setAttribute('role', 'status');
  let disposed = false;
  let running = false;

  function paint(state) {
    const head = state.running ? 'Local model (experimental) is working…' : state.outcome === 'done' ? 'Local model (experimental) says it reached the page.' : state.outcome === 'stopped' ? 'Local model stopped.' : 'Local model handed over: ' + state.reason + '.';
    const list = el('ol');
    for (const s of state.steps) list.append(el('li', null, s));
    const nodes = [el('b', null, head), el('div', null, 'You asked: ' + state.goal), list];
    const button = (label, act) => {
      const b = el('button', 'os-btn', label);
      b.type = 'button';
      b.addEventListener('click', act);
      nodes.push(b);
    };
    if (state.running) button('Stop', () => ctx.api.post('/api/os/browser/local/stop', {}));
    else if (state.outcome === 'done') button('Ask the usual model to check and answer', () => handover(handoverText({ ...state, reason: 'it says the page is reached' })));
    root.replaceChildren(...nodes);
    root.hidden = false;
  }

  async function follow() {
    try {
      for (;;) {
        const state = await ctx.api.get('/api/os/browser/local');
        if (disposed) return;
        paint(state);
        if (!state.running) {
          if (state.outcome === 'handover') await handover(handoverText(state));
          return;
        }
        await wait(700);
      }
    } finally {
      running = false;
    }
  }

  return {
    root,
    /* true when the local model took the line; false sends it the usual way */
    async take(text) {
      if (running) return false;
      let state;
      try {
        state = await ctx.api.get('/api/os/browser/local');
      } catch (_) {
        return false;
      }
      if (!state || !state.enabled || state.unavailable) {
        root.hidden = true;
        return false;
      }
      running = true;
      try {
        await ctx.api.post('/api/os/browser/local/run', { goal: text });
      } catch (_) {
        running = false;
        return false;
      }
      follow().catch((err) => ctx.notify({ level: 'error', title: 'Local model', detail: err && err.message }));
      return true;
    },
    dispose() {
      disposed = true;
    },
  };
}
