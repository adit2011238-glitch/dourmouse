/* VOICE: speech and typed commands in, through the server's own command parser.

   Every utterance, typed or spoken, goes to POST /api/voice/command. That parser
   is deterministic and performs nothing; this screen carries out its answer:
   open a screen, or hand a message to the companion on HOME (where every
   mail send still stops at the approval gate). Text the parser does not
   recognise is NOT sent anywhere: the log says "Nothing was sent", and the owner
   may send that text to HOME with the SEND TO HOME button, which is opt-in
   because a chat turn spends model credit.

   Capture is honest about its engine: server Whisper when it is configured and
   this window can record, else the window's own speech recognition, else typed
   only. The wake-word card is one read of what the server reports. */

import { html, setHtml } from '../../kit/html.js';
import { states } from '../../kit/states.js';
import { ring } from '../../core/ring.js';
import { clock } from '../../kit/format.js';
import { isAbort } from '../../core/api.js';
import { SCREENS } from '../../core/registry.js';
import { planFor, chooseEngine, wakewordTag, stripDataUrl, MAX_RECORD_S, LOG_CAP, PTT_KEYS, pttKeyCode, isHoldKey, typingTarget, holdWasReal, speakableReply, turnNote } from './helpers.js';

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

export default {
  id: 'VOICE',
  sub: 'voice commands',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const st = { voice: null, info: null, engine: null, recording: false, secs: 0, stopTimer: null, recorder: null, stream: null, sr: null, busy: false, holding: false, holdAt: 0, releasedEarly: false, audio: null, speakCtl: null, pttKey: 'AltRight' };
    const log = ring(LOG_CAP);

    /* ---------------- skeleton ---------------- */
    setHtml(root, html`
      <div class="card"><div class="lbl">Capture</div><div id="voiCap" data-region></div>
        <div class="voi-row"><button class="os-btn" id="voiHold" type="button" data-spec="Push to talk. Hold this button (or Space while it is focused, or the hold key chosen here anywhere on this screen), speak, and let go. The recording is transcribed on this Mac, sent to the companion like typed text, and the reply is read aloud. Pressing again while it speaks stops the voice.">HOLD TO TALK</button><label class="muted">Hold key <select class="os-field" id="voiKey" aria-label="Hold key" data-spec="The key to hold anywhere on this screen to talk. It is kept on this device. Typing in a field never starts a recording."></select></label></div>
        <div class="voi-note" id="voiNote" role="status" hidden></div></div>
      <div class="card" style="margin-top:12px"><div class="lbl">Voice commands</div>
        <div id="voiCmds" data-region></div>
        <div class="voi-row"><input class="os-field" id="voiText" type="text" autocomplete="off" spellcheck="false" placeholder="type a command" aria-label="Type a command" data-spec="Same parser as speech, typed. Useful for testing a phrase without speaking. Press Enter or RUN."><button class="os-btn" id="voiRun" type="button" data-spec="Sends the text to the server's command parser and carries out its answer. Text that is not a command is refused with a message and is not sent to the model; its row then offers SEND TO HOME if you do want the companion to answer.">RUN</button></div>
        <div id="voiLog" class="voi-log" data-region></div></div>
      <div class="card" style="margin-top:12px"><div class="lbl">Wakeword</div><div id="voiWake" data-region></div></div>`);
    const $ = (id) => root.querySelector('#' + id);
    /* Orb screen: Dourmouse moves to the external monitor, the orb fills the Mac's own screen. */
    const orbCard = el('div', 'card');
    orbCard.style.marginBottom = '12px';
    orbCard.append(el('div', 'lbl', 'Orb screen'));
    const orbBtn = el('button', 'os-btn', 'OPEN ORB');
    orbBtn.type = 'button';
    orbBtn.addEventListener('click', () => {
      const v = window.dourmouseShell && window.dourmouseShell.voice;
      if (v) v.orbOpen(); else window.open('/voice.html#orb', '_blank');
    });
    orbCard.append(orbBtn);
    root.prepend(orbCard);
    const capEl = $('voiCap');
    const noteEl = $('voiNote');
    const cmdsEl = $('voiCmds');
    const textEl = $('voiText');
    const runBtn = $('voiRun');
    const logEl = $('voiLog');
    const wakeEl = $('voiWake');
    const holdBtn = $('voiHold');
    const keyEl = $('voiKey');
    st.pttKey = pttKeyCode(ctx.prefs.get('pttKey'));
    PTT_KEYS.forEach((k) => {
      const o = el('option', '', k.label);
      o.value = k.code;
      keyEl.append(o);
    });
    keyEl.value = st.pttKey;
    root.dataset.state = 'loading';

    const note = (text, tone) => {
      noteEl.hidden = !text;
      noteEl.textContent = text || '';
      noteEl.dataset.tone = tone || '';
    };

    /* ---------------- stage bar ---------------- */
    function paintActions() {
      const eng = st.engine;
      ctx.chrome.setActions([{
        id: 'listen',
        label: st.recording ? 'STOP (' + st.secs + 's)' : st.busy ? 'WORKING' : 'LISTEN',
        kind: 'primary',
        disabled: !eng || !eng.ok || st.busy,
        pressed: st.recording,
        spec: 'Starts capture from the microphone and stops it on the next press, or after ' + MAX_RECORD_S + ' seconds. The wakeword is separate and reported below.',
        onClick: () => (st.recording ? stopListening() : startListening()),
      }]);
    }

    /* ---------------- reads ---------------- */
    async function load() {
      const [voice, info] = await Promise.allSettled([ctx.api.get('/api/voice'), ctx.api.get('/api/os/voice/info')]);
      if (ctx.signal.aborted) return;
      if (voice.status === 'fulfilled') st.voice = voice.value;
      if (info.status === 'fulfilled') st.info = info.value;
      const failure = [voice, info].find((r) => r.status === 'rejected' && !isAbort(r.reason));
      st.engine = chooseEngine(st.voice, {
        speechRecognition: Boolean(window.SpeechRecognition || window.webkitSpeechRecognition),
        mic: Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder),
      });
      paintCapture(failure && failure.reason);
      paintCommands(failure && failure.reason);
      paintWake(failure && failure.reason);
      paintLog();
      paintActions();
      root.dataset.state = st.info ? 'populated' : failure ? 'error' : 'loading';
    }

    function paintCapture(err) {
      if (!st.voice && err) {
        states.error(capEl, err, { title: 'Could not read the voice status', retry: () => load() });
        return;
      }
      const v = st.voice || {};
      const e = st.engine;
      capEl.dataset.state = e.ok ? 'populated' : 'unavailable';
      setHtml(capEl, html`
        <div class="kv"><span>Engine in use</span><span class="tag ${e.ok ? 'ok' : 'warn'}">${e.label}</span></div>
        <div class="kv"><span>Server speech to text</span><span class="tag ${v.stt && v.stt !== 'not-configured' ? 'ok' : ''}">${v.stt || 'unknown'}</span></div>
        <div class="kv"><span>Server speech out</span><span class="tag ${v.tts && v.tts !== 'not-configured' ? 'ok' : ''}">${v.tts || 'unknown'}</span></div>
        <div class="muted" style="margin-top:6px">${e.note}</div>`);
    }

    function paintCommands(err) {
      if (!st.info && err) {
        states.error(cmdsEl, err, { title: 'Could not read the command list', retry: () => load() });
        return;
      }
      const cmds = (st.info && st.info.commands) || [];
      if (!cmds.length) {
        states.empty(cmdsEl, 'The parser reported no commands.');
        return;
      }
      const ul = el('ul', 'voi-cmds');
      cmds.forEach((c) => {
        const li = el('li');
        li.append(el('code', '', c.pattern), document.createTextNode('  e.g. ' + c.example));
        ul.append(li);
      });
      const foot = el('div', 'muted', 'This list is the server\'s own parser. This window also opens any screen by name ("open goals"). Anything else is not sent anywhere unless you press SEND TO HOME on its row.');
      states.populated(cmdsEl, [ul, foot]);
    }

    function paintWake(err) {
      if (!st.info && err) {
        states.error(wakeEl, err, { title: 'Could not read the wakeword state', retry: () => load() });
        return;
      }
      if (!st.info) return;
      const w = st.info.wakeword;
      const h = st.info.hands_free || {};
      const tag = wakewordTag(w);
      wakeEl.dataset.state = 'populated';
      setHtml(wakeEl, html`
        <div class="kv"><span>DOURMOUSE_WAKEWORD</span><span class="tag ${tag.tone}">${tag.text}</span></div>
        <div class="kv"><span>Listener running now</span><span class="tag ${h.running ? 'ok' : ''}">${h.running ? 'yes' : 'no'}</span></div>
        <div class="kv"><span>Inference engine</span><span class="muted">${w.inference_engine}</span></div>
        <div class="kv"><span>Audio capture</span><span class="muted">${w.capture_engine}</span></div>
        <div class="kv"><span>Model and threshold</span><span class="muted">${w.model} at ${w.threshold}</span></div>
        <div class="muted" style="margin-top:6px">${w.enabled ? (h.running ? 'The hands-free loop is running.' : 'Enabled in the environment, but the server did not start the hands-free loop' + (h.reason ? ': ' + h.reason : '.')) : 'Off by default and honestly reported. Enabling it needs DOURMOUSE_WAKEWORD=1 and the real model files present.'}</div>`);
    }

    function paintLog() {
      const rows = log.newestFirst();
      if (!rows.length) {
        states.empty(logEl, 'No utterance yet.', { hint: 'Type a command above or press LISTEN.' });
        return;
      }
      const wrap = el('div');
      rows.forEach((r) => {
        const row = el('div', 'os-row');
        row.append(el('span', 'tag ' + (r.tone || ''), r.source));
        const t = el('span', 'rt');
        t.append(el('b', '', '"' + r.heard + '"'), document.createTextNode('  ' + r.say));
        row.append(t, el('span', 'muted', clock(r.at)));
        if (r.sendText && !r.sent) {
          const b = el('button', 'os-btn', 'SEND TO HOME');
          b.type = 'button';
          b.dataset.spec = 'Sends this phrase to the companion on HOME as an ordinary chat message. That uses the model, so it only happens when you press this.';
          b.addEventListener('click', () => sendToHome(r));
          row.append(b);
        }
        wrap.append(row);
      });
      states.populated(logEl, wrap);
    }

    /* a phrase the parser did not know goes to the model only when the owner presses this */
    async function sendToHome(r) {
      r.sent = true;
      paintLog();
      ctx.chat.send(r.sendText).catch((err) => ctx.notify({ level: 'error', title: 'Could not send to the companion', detail: err && err.message }));
      await Promise.resolve();
      location.hash = '#/home';
    }

    /* ---------------- spoken reply (barge-in: any new press stops it) ---------------- */
    function stopSpeaking() {
      if (st.speakCtl) {
        st.speakCtl.abort();
        st.speakCtl = null;
      }
      if (st.audio) {
        try {
          st.audio.pause();
        } catch (_err) {
          /* already stopped */
        }
        st.audio = null;
      }
      if (window.speechSynthesis) window.speechSynthesis.cancel();
    }

    async function speak(text) {
      stopSpeaking();
      const ctl = new AbortController();
      st.speakCtl = ctl;
      try {
        const d = await ctx.api.post('/api/os/voice/speak', { text }, { signal: ctl.signal });
        if (ctl.signal.aborted || ctx.signal.aborted) return;
        const a = new Audio('data:' + (d.mime || 'audio/wav') + ';base64,' + d.audio_b64);
        st.audio = a;
        a.onended = () => {
          if (st.audio === a) st.audio = null;
        };
        await a.play();
      } catch (err) {
        if (isAbort(err) || ctl.signal.aborted) return;
        /* the server voice is off or missing: the window's own voice is local on a Mac */
        if (window.speechSynthesis && window.SpeechSynthesisUtterance) {
          window.speechSynthesis.speak(new window.SpeechSynthesisUtterance(text.slice(0, 1500)));
          note('Server speech is switched off, so this window\'s own voice read the reply.');
        } else {
          note('Could not read the reply aloud: ' + (err && err.message ? err.message : String(err)), 'error');
        }
      }
    }

    /* The transcript goes to the normal chat thread (same tools, same approval cards as typing). The reply is
       spoken when the turn is done. Nothing here can approve anything: a spoken yes is refused by planFor. */
    async function askAndSpeak(text) {
      const off = ctx.chat.subscribe(({ kind, turn }) => {
        if (kind === 'turn') note(turnNote(turn));
      });
      let turn = null;
      try {
        turn = await ctx.chat.send(text);
      } catch (err) {
        ctx.notify({ level: 'error', title: 'Could not send to the companion', detail: err && err.message });
      } finally {
        off();
      }
      if (ctx.signal.aborted) return;
      note('');
      const say = speakableReply(turn);
      if (say) await speak(say);
      else if (!turn) note('The companion is busy; your request is queued and will not be read aloud.');
    }

    /* ---------------- hold to talk ---------------- */
    function holdStart() {
      const e = st.engine;
      if (!e || !e.ok || st.holding || st.busy) return;
      stopSpeaking();
      st.holding = true;
      st.releasedEarly = false;
      st.holdAt = Date.now();
      holdBtn.setAttribute('aria-pressed', 'true');
      holdBtn.textContent = 'LISTENING';
      startListening();
    }
    function holdEnd() {
      if (!st.holding) return;
      st.holding = false;
      holdBtn.setAttribute('aria-pressed', 'false');
      holdBtn.textContent = 'HOLD TO TALK';
      if (!holdWasReal(st.holdAt, Date.now())) {
        st.dropNext = true;
        note('Held too briefly. Hold the key while you speak.');
      }
      if (st.recording) stopListening();
      else st.releasedEarly = true; /* released while the microphone was still opening */
    }
    holdBtn.addEventListener('pointerdown', (ev) => {
      ev.preventDefault();
      holdStart();
    });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach((t) => holdBtn.addEventListener(t, holdEnd));
    holdBtn.addEventListener('keydown', (ev) => {
      if (ev.key === ' ' && !ev.repeat) {
        ev.preventDefault();
        holdStart();
      }
    });
    holdBtn.addEventListener('keyup', (ev) => {
      if (ev.key === ' ') {
        ev.preventDefault();
        holdEnd();
      }
    });
    keyEl.addEventListener('change', () => {
      st.pttKey = pttKeyCode(keyEl.value);
      ctx.prefs.set('pttKey', st.pttKey);
    });
    window.addEventListener('keydown', (ev) => {
      if (isHoldKey(ev, st.pttKey) && !typingTarget(ev.target)) {
        ev.preventDefault();
        holdStart();
      }
    }, { signal: ctx.signal });
    window.addEventListener('keyup', (ev) => {
      if (ev.code === st.pttKey) holdEnd();
    }, { signal: ctx.signal });
    window.addEventListener('blur', holdEnd, { signal: ctx.signal });

    /* ---------------- one utterance ---------------- */
    async function handleUtterance(text, source) {
      const heard = String(text || '').trim();
      if (!heard) {
        note('Nothing to run. Type a command first.');
        return;
      }
      note('');
      let answer;
      try {
        answer = await ctx.api.post('/api/voice/command', { text: heard });
      } catch (err) {
        if (isAbort(err)) return;
        log.push({ at: Date.now(), source, heard, say: 'The parser could not be reached: ' + err.message, tone: 'bad' });
        paintLog();
        return;
      }
      if (ctx.signal.aborted) return;
      const plan = planFor(heard, answer, SCREENS, { spoken: source === 'spoken' });
      log.push({ at: Date.now(), source, heard, say: plan.say, tone: plan.kind === 'refuse' || plan.kind === 'unknown' ? 'warn' : 'ok', sendText: plan.kind === 'unknown' ? heard : '' });
      paintLog();
      if (plan.kind === 'chat' && source === 'spoken') {
        await askAndSpeak(plan.text);
      } else if (plan.kind === 'chat') {
        ctx.chat.send(plan.text).catch((err) => ctx.notify({ level: 'error', title: 'Could not send to the companion', detail: err && err.message }));
        await Promise.resolve();
        location.hash = '#/home';
      } else if (plan.kind === 'navigate') {
        location.hash = '#/' + plan.slug;
      }
    }

    runBtn.addEventListener('click', () => {
      const v = textEl.value;
      textEl.value = '';
      handleUtterance(v, 'typed');
    });
    textEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        runBtn.click();
      }
    });

    /* ---------------- capture ---------------- */
    function endRecording() {
      if (st.stopTimer) {
        st.stopTimer();
        st.stopTimer = null;
      }
      st.recording = false;
      st.secs = 0;
      if (st.stream) {
        st.stream.getTracks().forEach((t) => t.stop());
        st.stream = null;
      }
      paintActions();
    }

    function startTimer() {
      st.secs = 0;
      st.stopTimer = ctx.every(1000, () => {
        st.secs += 1;
        paintActions();
        if (st.secs >= MAX_RECORD_S) stopListening();
      });
    }

    async function startListening() {
      const e = st.engine;
      if (!e || !e.ok || st.recording) return;
      note('');
      if (e.id === 'browser') {
        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        const rec = new SR();
        rec.lang = 'en-US';
        rec.interimResults = false;
        rec.continuous = false;
        st.sr = rec;
        rec.onresult = (ev) => {
          let s = '';
          for (const r of ev.results) s += r[0].transcript;
          if (s.trim()) handleUtterance(s, 'spoken');
        };
        rec.onerror = (ev) => note('Speech recognition failed: ' + (ev && ev.error ? ev.error : 'unknown error'), 'error');
        rec.onend = () => endRecording();
        try {
          rec.start();
          st.recording = true;
          startTimer();
          paintActions();
        } catch (err) {
          note('Could not start speech recognition: ' + (err && err.message ? err.message : String(err)), 'error');
        }
        return;
      }
      /* the permission prompt can stay open for seconds; a second press during it must not open a
         second capture whose stream and timer can no longer be stopped (U1-7) */
      if (st.starting) return;
      st.starting = true;
      try {
        st.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (err) {
        note('Microphone not available: ' + (err && err.message ? err.message : String(err)), 'error');
        return;
      } finally {
        st.starting = false;
      }
      if (ctx.signal.aborted) {
        endRecording();
        return;
      }
      const chunks = [];
      const rec = new MediaRecorder(st.stream);
      st.recorder = rec;
      rec.ondataavailable = (ev) => {
        if (ev.data && ev.data.size) chunks.push(ev.data);
      };
      rec.onstop = () => {
        const blob = new Blob(chunks, { type: rec.mimeType || 'audio/webm' });
        endRecording();
        if (st.dropNext) {
          st.dropNext = false;
          return;
        }
        transcribe(blob);
      };
      rec.start();
      st.recording = true;
      startTimer();
      paintActions();
      if (st.releasedEarly) {
        st.releasedEarly = false;
        stopListening();
      }
    }

    function stopListening() {
      if (st.sr) {
        try {
          st.sr.stop();
        } catch (_err) {
          /* already stopped */
        }
        st.sr = null;
        return;
      }
      if (st.recorder && st.recorder.state !== 'inactive') st.recorder.stop();
    }

    function transcribe(blob) {
      if (!blob.size) {
        note('Nothing was recorded.', 'error');
        return;
      }
      st.busy = true;
      paintActions();
      note('Transcribing on this Mac.');
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          const d = await ctx.api.post('/api/os/voice/transcribe', { audio_b64: stripDataUrl(reader.result) });
          if (ctx.signal.aborted) return;
          note('');
          if (!d.text) note('No speech was detected in the recording.');
          else await handleUtterance(d.text, 'spoken');
        } catch (err) {
          if (!isAbort(err)) note(err.message, 'error');
        } finally {
          st.busy = false;
          if (!ctx.signal.aborted) paintActions();
        }
      };
      reader.onerror = () => {
        st.busy = false;
        note('Could not read the recording.', 'error');
        paintActions();
      };
      reader.readAsDataURL(blob);
    }

    /* release the microphone when leaving, and when the shell hides the console (a recording made
       up to that point is dropped, not transcribed and acted on) */
    const releaseCapture = () => {
      try {
        if (st.sr) st.sr.abort();
        if (st.recorder && st.recorder.state !== 'inactive') {
          st.recorder.onstop = null;
          st.recorder.stop();
        }
      } catch (_err) {
        /* already stopped */
      }
      if (st.stream) st.stream.getTracks().forEach((t) => t.stop());
    };
    ctx.signal.addEventListener('abort', () => {
      releaseCapture();
      stopSpeaking();
    });
    ctx.onConsoleHiding(() => {
      releaseCapture();
      endRecording();
    });

    ctx.events.onResync(() => load());
    ctx.chrome.setLive(false);
    paintActions();
    states.loading(capEl, 'Reading the voice status');
    states.loading(cmdsEl, 'Reading the command list');
    states.loading(wakeEl, 'Reading the wakeword state');
    paintLog();
    await load();
  },

  async refresh(ctx, reason) {
    if (reason === 'manual') ctx.notify({ level: 'info', title: 'VOICE', detail: 'The status is read when you open this screen.', ttl: 2500 });
  },
};
