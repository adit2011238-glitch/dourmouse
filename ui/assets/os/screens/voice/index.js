/* VOICE: one screen. The orb, one line of text, one control.

   Hold the button (or Right Option) and speak. The recording is transcribed on this Mac, run through the
   server's command parser (which performs nothing), and this screen carries out the answer: open a screen by
   name, or hand the words to the companion on HOME as a normal chat, whose reply is read aloud. Email still
   stops at the approval card, and a spoken yes never approves anything. SEND TO HOME is gone: spoken
   words that are not a command simply go to the companion.

   Capture: server Whisper when it is configured and this window can record, else the window's own speech
   recognition. Settings and engine details live in the Settings screen, not here. */

import { setHtml, html } from '../../kit/html.js';
import { isAbort } from '../../core/api.js';
import { SCREENS } from '../../core/registry.js';
import { planFor, chooseEngine, stripDataUrl, MAX_RECORD_S, PTT_DEFAULT_KEY, pttKeyCode, isHoldKey, typingTarget, holdWasReal, speakableReply, stripInternals, turnNote } from './helpers.js';
import { createOrb } from './orb.js';

/* a spoken answer is one or two sentences, never an essay */
function shortSpoken(text) {
  const plain = stripInternals(text).replace(/[*_`#>]+/g, '').replace(/\s+/g, ' ').trim();
  const sentences = plain.match(/[^.!?]+[.!?]+(\s|$)|[^.!?]+$/g) || [];
  return sentences.slice(0, 2).join('').trim().slice(0, 240);
}

export default {
  id: 'VOICE',
  sub: 'talk to Dourmouse',
  css: true,
  thread: false,

  async mount(root, ctx) {
    const st = { engine: null, recording: false, starting: false, holding: false, holdAt: 0, releasedEarly: false, busy: false, dropNext: false, stream: null, recorder: null, sr: null, stopTimer: null, audio: null, speakCtl: null, fix: null };
    const pttKey = pttKeyCode(ctx.prefs.get('pttKey') || PTT_DEFAULT_KEY);
    const shell = window.dourmouseShell && window.dourmouseShell.voice;

    setHtml(root, html`
      <div class="voi-stage">
        <button class="os-btn voi-screens" id="voiScreens" type="button" aria-label="Use two screens" title="Use two screens: orb on this Mac, Dourmouse on the monitor" data-spec="Puts the orb full screen on the Mac's own display and Dourmouse on the external monitor." hidden>&#9643;&#9643;</button>
        <canvas class="voi-orb" id="voiOrb" aria-hidden="true"></canvas>
        <div class="voi-line" id="voiLine" role="status" aria-live="polite"></div>
        <button class="os-btn voi-fix" id="voiFix" type="button" hidden></button>
        <button class="os-btn voi-hold" id="voiHold" type="button" aria-pressed="false" data-spec="Hold to talk. Hold this button, or Right Option, speak, and let go. Holding again while it speaks stops the voice.">Hold to talk</button>
      </div>`);
    const $ = (id) => root.querySelector('#' + id);
    const lineEl = $('voiLine');
    const fixEl = $('voiFix');
    const holdBtn = $('voiHold');
    const orb = createOrb($('voiOrb'));
    if (shell && shell.orbOpen) {
      $('voiScreens').hidden = false;
      $('voiScreens').addEventListener('click', () => shell.orbOpen());
    }
    root.dataset.state = 'populated';
    ctx.chrome.setActions([]);
    ctx.chrome.setLive(false);

    const line = (text, tone) => {
      lineEl.textContent = text || '';
      lineEl.dataset.tone = tone || '';
    };
    const clearFix = () => {
      st.fix = null;
      fixEl.hidden = true;
    };
    /* one plain sentence and at most one button */
    const problem = (sentence, label, action) => {
      orb.setState('idle');
      line(sentence, 'error');
      if (label) {
        st.fix = action;
        fixEl.textContent = label;
        fixEl.hidden = false;
      }
    };
    fixEl.addEventListener('click', () => {
      const f = st.fix;
      clearFix();
      line('');
      if (f) f();
    });

    async function loadEngine() {
      let voice = null;
      try {
        voice = await ctx.api.get('/api/voice');
      } catch (err) {
        if (isAbort(err)) return;
      }
      if (ctx.signal.aborted) return;
      st.engine = chooseEngine(voice, {
        speechRecognition: Boolean(window.SpeechRecognition || window.webkitSpeechRecognition),
        mic: Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder),
      });
      if (!st.engine.ok) problem('I can\'t hear you yet on this Mac.', 'Try again', () => loadEngine());
    }

    /* ---------------- spoken reply (any new press stops it) ---------------- */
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
      if (!st.recording && !st.busy) orb.setState('idle');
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
        orb.setState('speak');
        orb.tapAudio(a);
        a.onended = () => {
          if (st.audio === a) {
            st.audio = null;
            orb.setState('idle');
          }
        };
        await a.play();
      } catch (err) {
        if (isAbort(err) || ctl.signal.aborted) return;
        if (window.speechSynthesis && window.SpeechSynthesisUtterance) {
          const u = new window.SpeechSynthesisUtterance(text.slice(0, 1500));
          u.onend = () => orb.setState('idle');
          orb.setState('speak');
          window.speechSynthesis.speak(u);
        } else {
          orb.setState('idle');
          problem('I can\'t speak out loud yet.', 'Try again', () => speak(text));
        }
      }
    }

    /* The words go to the normal chat thread (same tools, same approval cards as typing); the reply is shown and spoken. */
    async function askAndSpeak(text) {
      const off = ctx.chat.subscribe(({ kind, turn }) => {
        if (kind === 'turn') {
          const n = turnNote(turn);
          if (n) line(n);
        }
      });
      let turn = null;
      try {
        turn = await ctx.chat.send(text + '\n\n(Spoken request: do it with your tools, then answer in one short plain sentence, like "Playing Sintel." Say nothing about internal notes or plans.)');
      } catch (_err) {
        problem('I couldn\'t reach the assistant.', 'Try again', () => askAndSpeak(text));
        return;
      } finally {
        off();
      }
      if (ctx.signal.aborted) return;
      const say = shortSpoken(speakableReply(turn));
      if (say) {
        line(say);
        await speak(say);
      } else {
        orb.setState('idle');
        line(turn ? '' : 'The assistant is busy. Try again in a moment.');
      }
    }

    async function handleUtterance(text) {
      const heard = String(text || '').trim();
      if (!heard) return;
      clearFix();
      line('\u201C' + heard + '\u201D');
      orb.setState('think');
      let answer = null;
      try {
        answer = await ctx.api.post('/api/voice/command', { text: heard });
      } catch (err) {
        if (isAbort(err)) return;
        /* the parser is optional: the words still go to the companion */
      }
      if (ctx.signal.aborted) return;
      const plan = planFor(heard, answer, SCREENS, { spoken: true });
      if (plan.kind === 'chat') {
        await askAndSpeak(plan.text);
      } else if (plan.kind === 'navigate') {
        line(plan.say);
        location.hash = '#/' + plan.slug;
        await speak(plan.say);
      } else {
        orb.setState('idle');
        line(plan.say);
      }
    }

    /* ---------------- hold to talk ---------------- */
    function holdStart() {
      if (st.holding || st.busy) return;
      if (!st.engine || !st.engine.ok) {
        loadEngine();
        return;
      }
      stopSpeaking();
      clearFix();
      st.holding = true;
      st.releasedEarly = false;
      st.holdAt = Date.now();
      holdBtn.setAttribute('aria-pressed', 'true');
      holdBtn.textContent = 'Listening';
      startListening();
    }
    function holdEnd() {
      if (!st.holding) return;
      st.holding = false;
      holdBtn.setAttribute('aria-pressed', 'false');
      holdBtn.textContent = 'Hold to talk';
      if (!holdWasReal(st.holdAt, Date.now())) {
        st.dropNext = true;
        line('Hold the button while you speak.');
      }
      if (st.recording) stopListening();
      else st.releasedEarly = true;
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
    window.addEventListener('keydown', (ev) => {
      if (isHoldKey(ev, pttKey) && !typingTarget(ev.target)) {
        ev.preventDefault();
        holdStart();
      }
    }, { signal: ctx.signal });
    window.addEventListener('keyup', (ev) => {
      if (ev.code === pttKey) holdEnd();
    }, { signal: ctx.signal });
    window.addEventListener('blur', holdEnd, { signal: ctx.signal });

    /* ---------------- capture ---------------- */
    function endRecording() {
      if (st.stopTimer) {
        st.stopTimer();
        st.stopTimer = null;
      }
      st.recording = false;
      if (st.stream) {
        st.stream.getTracks().forEach((t) => t.stop());
        st.stream = null;
      }
      if (!st.busy && !st.audio) orb.setState('idle');
    }

    function startTimer() {
      let secs = 0;
      st.stopTimer = ctx.every(1000, () => {
        secs += 1;
        if (secs >= MAX_RECORD_S) stopListening();
      });
    }

    async function startListening() {
      const e = st.engine;
      if (!e || !e.ok || st.recording) return;
      line('');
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
          if (s.trim()) handleUtterance(s);
        };
        rec.onerror = () => problem('I couldn\'t hear you.', 'Try again', () => {});
        rec.onend = () => endRecording();
        try {
          rec.start();
          st.recording = true;
          orb.setState('listen');
          startTimer();
        } catch (_err) {
          problem('I couldn\'t start listening.', 'Try again', () => {});
        }
        return;
      }
      /* a second press while the permission prompt is open must not open a second capture */
      if (st.starting) return;
      st.starting = true;
      try {
        st.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (_err) {
        st.holding = false;
        holdBtn.setAttribute('aria-pressed', 'false');
        holdBtn.textContent = 'Hold to talk';
        problem('Dourmouse can\'t use the microphone. Allow it in System Settings, Privacy & Security, Microphone.', 'Try again', () => {});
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
      orb.setState('listen');
      orb.tapStream(st.stream);
      startTimer();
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
        problem('I didn\'t catch anything.', 'Try again', () => {});
        return;
      }
      st.busy = true;
      orb.setState('think');
      line('Listening back...');
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          const d = await ctx.api.post('/api/os/voice/transcribe', { audio_b64: stripDataUrl(reader.result) });
          if (ctx.signal.aborted) return;
          if (!d.text) {
            orb.setState('idle');
            line('I didn\'t catch that. Hold the button and try again.');
          } else {
            await handleUtterance(d.text);
          }
        } catch (err) {
          if (!isAbort(err)) problem('I couldn\'t make out what you said.', 'Try again', () => {});
        } finally {
          st.busy = false;
        }
      };
      reader.onerror = () => {
        st.busy = false;
        problem('I couldn\'t read the recording.', 'Try again', () => {});
      };
      reader.readAsDataURL(blob);
    }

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
      orb.destroy();
    });
    ctx.onConsoleHiding(() => {
      releaseCapture();
      endRecording();
    });
    ctx.events.onResync(() => loadEngine());
    await loadEngine();
  },

  async refresh() {},
};
