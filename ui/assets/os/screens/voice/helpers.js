/* Pure helpers for VOICE. No DOM at import time, so node can test them. */

import { isImperativeAffirm } from '../../core/chat.js';

/* The parser's panel ids (voice_commands.py) mapped to the OS screens that do
   the same job. A panel with no OS screen is refused with the reason, never
   opened as something else. */
export const PANEL_SCREENS = {
  mail: { slug: 'comms', label: 'COMMS' },
  chat: { slug: 'home', label: 'HOME' },
  research: { slug: 'research', label: 'RESEARCH' },
  map: { slug: 'atlas', label: 'ATLAS' },
};
const CONSOLE_ONLY = {
  globe: 'The globe stays in the classic console; the OS shell has no screen for it.',
  design3d: 'The 3D editor stays in the classic console; the OS shell has no screen for it.',
};

/* "open goals", "go to timetable", "show security": a screen name from the shell's own
   registry (screens = [{ id, slug }]), matched whole, never a guess. */
export function screenFromPhrase(text, screens) {
  const m = /^\s{0,8}(?:open|go to|show|switch to)\s{1,4}(?:the\s{1,4})?([a-z0-9 ]{1,40}?)\s{0,8}$/i.exec(String(text || '').slice(0, 200));
  if (!m) return null;
  const word = m[1].trim().toLowerCase();
  const hit = (screens || []).find((s) => s.slug === word);
  return hit ? { slug: hit.slug, label: hit.id } : null;
}

/* What to do with the parser's answer. `answer` is the body of
   POST /api/voice/command. Returns { kind, ... } and never performs anything. */
export function planFor(text, answer, screens = [], opts = {}) {
  const raw = String(text || '').trim();
  /* A spoken yes never approves anything: approvals are cards you tap. It is also not sent as chat, where a
     bare "yes" or "send it" could be read as consent. */
  if (opts.spoken && isImperativeAffirm(raw)) {
    return { kind: 'refuse', say: 'A spoken "' + raw.slice(0, 40) + '" does not approve anything. Tap the approval card on HOME.' };
  }
  if (!answer || !answer.recognized || !answer.command) {
    /* F7: a phrase the parser does not know is NOT sent to the model as chat (that spent
       credits on a typo). Only a plain "open <screen name>" the shell itself can do is
       carried out; everything else says so and points at HOME. */
    const target = screenFromPhrase(raw, screens);
    if (target) return { kind: 'navigate', slug: target.slug, say: 'Opening ' + target.label + '.' };
    /* Push-to-talk: what you said is a request for the companion, the same as typing it on HOME. */
    if (opts.spoken && raw) return { kind: 'chat', text: raw, spoken: true, say: 'Asking the companion: "' + raw.slice(0, 80) + '".' };
    return { kind: 'unknown', say: 'Not a command I understand: "' + raw.slice(0, 80) + '". Nothing was sent. Say one of the commands listed above, or press SEND TO HOME to ask the companion.' };
  }
  const c = answer.command;
  const a = c.args || {};
  if (c.action === 'open_panel') {
    const t = PANEL_SCREENS[a.panel];
    if (t) return { kind: 'navigate', slug: t.slug, say: 'Opening ' + t.label + '.' };
    return { kind: 'refuse', say: CONSOLE_ONLY[a.panel] || 'There is no OS screen for "' + a.panel + '".' };
  }
  if (c.action === 'close_panel') {
    return { kind: 'refuse', say: 'The OS shell shows one screen at a time; there is no panel to close. Pick another screen from the dock.' };
  }
  if (c.action === 'search') {
    return { kind: 'chat', text: 'search for ' + a.query, say: 'Sending "search for ' + a.query + '" to the companion on HOME.' };
  }
  if (c.action === 'email') {
    return { kind: 'chat', text: 'email ' + a.person + ': ' + a.message, say: 'Asking the companion on HOME to email ' + a.person + '. Nothing is sent until you approve it there.' };
  }
  return { kind: 'refuse', say: 'The parser returned an action this screen does not know: ' + String(c.action) };
}

/* Which capture engine is really available. `voice` is GET /api/voice, `env` is
   { speechRecognition: bool, mic: bool }. Server speech to text needs both the
   gate on and faster-whisper installed, plus a microphone in this window. */
export function chooseEngine(voice, env) {
  const serverOk = Boolean(voice) && voice.stt && voice.stt !== 'not-configured';
  if (serverOk && env.mic) {
    return { id: 'server', label: 'server Whisper (' + (voice.whisper_model || 'model') + ')', ok: true, note: 'Audio is recorded here, sent to this Mac only, and transcribed by local Whisper.' };
  }
  if (env.speechRecognition) {
    return { id: 'browser', label: 'this window\'s speech recognition', ok: true, note: 'Recognition is done by the window, which may use its vendor\'s service. Server Whisper is ' + (serverOk ? 'available but this window has no microphone access.' : 'not configured.') };
  }
  const why = serverOk
    ? 'This window has no microphone API.'
    : 'Server Whisper is not configured (set DOURMOUSE_VOICE=1 and install faster-whisper) and this window has no speech recognition.';
  return { id: 'none', label: 'none', ok: false, note: why + ' Typed commands still work.' };
}

export function wakewordTag(w) {
  if (!w) return { tone: '', text: 'unknown' };
  if (!w.enabled) return { tone: '', text: 'off' };
  if (w.inference_engine === 'not-configured' || w.capture_engine === 'not-configured') return { tone: 'warn', text: 'on, missing parts' };
  return { tone: 'ok', text: 'enabled' };
}

/* base64 payload of a data: URL. '' when it is not one. */
export function stripDataUrl(url) {
  const s = String(url || '');
  const i = s.indexOf(',');
  return s.startsWith('data:') && i > 0 ? s.slice(i + 1) : '';
}

export const MAX_RECORD_S = 30;
export const LOG_CAP = 30;

/* ---------------- push-to-talk ---------------- */

/* The global hold key. e.code names the physical key, so Right Option works whatever the layout. */
export const PTT_KEYS = [
  { code: 'AltRight', label: 'Right Option' },
  { code: 'MetaRight', label: 'Right Command' },
  { code: 'ControlRight', label: 'Right Control' },
  { code: 'F13', label: 'F13' },
  { code: 'F14', label: 'F14' },
];
export const PTT_DEFAULT_KEY = 'AltRight';
export const MIN_HOLD_MS = 300;
export const MAX_SPEAK_CHARS = 4000;

export function pttKeyCode(saved) {
  return PTT_KEYS.some((k) => k.code === saved) ? saved : PTT_DEFAULT_KEY;
}

/* Does this keyboard event belong to the hold key? Auto-repeat is never a new press. */
export function isHoldKey(e, code) {
  return Boolean(e) && e.code === code && !e.repeat;
}

/* Keys typed into a field must not start a recording. */
export function typingTarget(t) {
  const tag = String((t && t.tagName) || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(t && t.isContentEditable);
}

/* A hold shorter than MIN_HOLD_MS is an accidental tap: drop it, do not transcribe. */
export function holdWasReal(startedAt, endedAt) {
  return endedAt - startedAt >= MIN_HOLD_MS;
}

/* What to say aloud for a finished turn, or ''. Only a finished reply is spoken; an error or a stop is not. */
export function speakableReply(turn) {
  if (!turn || turn.status !== 'done') return '';
  return stripInternals(turn.reply).slice(0, MAX_SPEAK_CHARS);
}

/* Notes the app adds for itself ("[DOURMOUSE: ...]", "[PLAN CHECKPOINT] ...") are never shown or spoken here. */
export function stripInternals(text) {
  return String(text || '')
    .replace(/\s*\[DOURMOUSE:[\s\S]*?\](?=\s*(?:\n|$))/g, '')
    .replace(/\s*\[PLAN CHECKPOINT\][\s\S]*?(?=\n\s*\n|$)/g, '')
    .trim();
}

/* The spoken-turn status line. */
export function turnNote(turn) {
  if (!turn) return '';
  if (turn.status === 'waiting') return 'Waiting for your approval. Tap the card on HOME: a spoken yes does not count.';
  if (turn.status === 'thinking' || turn.status === 'generating' || turn.status === 'working') return 'The companion is working on it.';
  return '';
}
