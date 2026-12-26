// Apps screen: which display a tab's own window opens on. Pure CommonJS, no Electron import, so plain node tests
// every decision (dourmouse/tests/test_appview_shell.py). main.js owns the windows.

"use strict";

const WIDTH = 1100;
const HEIGHT = 760;

// displays: [{id, internal, workArea:{x,y,width,height}}], primary: the primary display id.
// spec: "laptop" (the built-in screen) | "monitor" or "external" (first non-built-in) | "next" (cycle after
// `from`) | a 1-based number in the order given | a display id. Unknown or missing falls back to primary.
function pickDisplay(displays, primary, spec, from) {
  const list = Array.isArray(displays) ? displays : [];
  if (!list.length) return null;
  const prim = list.find((d) => d.id === primary) || list[0];
  const s = typeof spec === "string" ? spec.trim().toLowerCase() : spec;
  if (s === "laptop" || s === "internal" || s === "builtin") return list.find((d) => d.internal) || prim;
  if (s === "external" || s === "monitor") return list.find((d) => !d.internal) || prim;
  if (s === "next") {
    const i = list.findIndex((d) => d.id === from);
    return list[(i + 1) % list.length];
  }
  if (typeof s === "number" || (typeof s === "string" && /^\d+$/.test(s))) {
    const n = Number(s);
    if (n >= 1 && n <= list.length) return list[n - 1];
    return list.find((d) => d.id === n) || prim;
  }
  return prim;
}

function windowBounds(workArea, width = WIDTH, height = HEIGHT) {
  const w = Math.min(width, workArea.width);
  const h = Math.min(height, workArea.height);
  return { x: Math.round(workArea.x + (workArea.width - w) / 2), y: Math.round(workArea.y + (workArea.height - h) / 2), width: w, height: h };
}

// One decision for a pop-out request {pid, title, display}. The pid must be a real process id: it goes into a URL.
function planPopout(req, displays, primary) {
  const pid = Number(req && req.pid);
  if (!Number.isInteger(pid) || pid <= 1) return { ok: false, error: "no app to show" };
  const d = pickDisplay(displays, primary, req.display);
  if (!d) return { ok: false, error: "no display found" };
  const title = String((req && req.title) || "App").slice(0, 80);
  return { ok: true, key: String(pid), pid, title, display: d.id, bounds: windowBounds(d.workArea) };
}

module.exports = { WIDTH, HEIGHT, pickDisplay, windowBounds, planPopout };
