// Embedded web apps (Apps pane, first app: Spotify) and which display a window opens on.
// Pure CommonJS, no Electron import, so plain node tests every decision (dourmouse/tests/test_webapps.py).
// main.js owns the windows. Native Mac apps (ScreenCaptureKit mirror) are a later step and need the
// Screen Recording permission, which only the owner can grant.

"use strict";

const APPS = {
  spotify: {
    name: "Spotify",
    url: "https://open.spotify.com/",
    hosts: ["open.spotify.com", "accounts.spotify.com", "spotify.com", "scdn.co"],
  },
};

const WIDTH = 1100;
const HEIGHT = 760;

function listApps() {
  return Object.keys(APPS).map((id) => ({ id, name: APPS[id].name, url: APPS[id].url }));
}

function hostAllowed(id, url) {
  const app = APPS[id];
  if (!app) return false;
  try {
    const u = new URL(String(url));
    if (u.protocol !== "https:") return false;
    return app.hosts.some((h) => u.hostname === h || u.hostname.endsWith("." + h));
  } catch {
    return false;
  }
}

// displays: [{id, internal, workArea:{x,y,width,height}}], primary: the primary display id.
// spec: "primary" | "laptop" (the built-in screen) | "external" (first non-built-in) | "next" (cycle after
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

// One decision for an open request. target "pane" opens a tab in the Browser pane; "window" opens its own window.
function planOpen(req, displays, primary) {
  const id = req && req.id;
  const app = APPS[id];
  if (!app) return { ok: false, error: `unknown app "${id}"` };
  const target = req.target === "window" ? "window" : "pane";
  if (target === "pane") return { ok: true, target, url: app.url };
  const d = pickDisplay(displays, primary, req.display, req.from);
  if (!d) return { ok: false, error: "no display found" };
  return { ok: true, target, url: app.url, display: d.id, bounds: windowBounds(d.workArea) };
}

// Voice mode with two screens: the main Dourmouse window goes to the external monitor and the orb fills the
// Mac's own screen. With one screen, the orb fills it and the main window stays where it is (main: null).
function planVoice(displays, primary) {
  const list = Array.isArray(displays) ? displays : [];
  const laptop = pickDisplay(list, primary, "laptop");
  const ext = list.find((d) => !d.internal);
  if (!laptop) return null;
  return { orb: laptop.id, orbBounds: laptop.bounds || laptop.workArea, main: ext && ext.id !== laptop.id ? ext.id : null, mainBounds: ext ? ext.workArea : null };
}

module.exports = { planVoice, APPS, WIDTH, HEIGHT, listApps, hostAllowed, pickDisplay, windowBounds, planOpen };
