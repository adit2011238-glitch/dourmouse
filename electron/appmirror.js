// Mirror any Mac app window into a Dourmouse window on a chosen display (Apps > Embedded apps).
// Pure CommonJS, no Electron import, so plain node tests every decision (dourmouse/tests/test_appmirror.py).
// main.js lists windows with desktopCapturer and owns the BrowserWindow; the page below shows the stream.
// Seeing another app's window needs the Screen Recording permission, which only the owner can grant.

"use strict";

const { pickDisplay, windowBounds } = require("./webapps");

const SCREEN_RECORDING_HELP =
  "Dourmouse needs Screen Recording permission to show other apps. Open System Settings > Privacy & Security > " +
  "Screen Recording, switch on Dourmouse, then quit and reopen it.";

// Window sources from desktopCapturer -> [{id, title, app}] without Dourmouse's own windows, blank titles and
// duplicates. `app` is the part of the title before " - " when the OS gives one, else the whole title.
function cleanSources(sources, ownTitles = []) {
  const own = new Set(ownTitles.map((t) => String(t).toLowerCase()));
  const seen = new Set();
  const out = [];
  for (const s of Array.isArray(sources) ? sources : []) {
    const title = String((s && s.name) || "").trim();
    const id = s && s.id;
    if (!id || !title || seen.has(id)) continue;
    const low = title.toLowerCase();
    if (low === "dourmouse" || own.has(low)) continue;
    seen.add(id);
    out.push({ id: String(id), title, app: title.split(/\s[-–—]\s/).pop().trim() || title });
  }
  return out.sort((a, b) => a.app.localeCompare(b.app) || a.title.localeCompare(b.title));
}

// Whether the permission state lets us list windows. "granted" only; anything else shows the card.
function permissionCard(status) {
  if (status === "granted") return null;
  return { title: "Screen Recording is off", status: String(status || "unknown"), help: SCREEN_RECORDING_HELP };
}

function planMirror(req, sources, displays, primary) {
  const id = req && req.source;
  const src = (Array.isArray(sources) ? sources : []).find((s) => s.id === id);
  if (!src) return { ok: false, error: "that window is gone; refresh the list" };
  const d = pickDisplay(displays, primary, req.display, req.from);
  if (!d) return { ok: false, error: "no display found" };
  return { ok: true, source: src, display: d.id, bounds: windowBounds(d.workArea, 1280, 800) };
}

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// The mirror window's page: a full-bleed video of the chosen window.
function mirrorPage(source) {
  const sid = JSON.stringify(String(source.id)).replace(/</g, "\\u003c");
  return `<!doctype html><meta charset="utf-8"><title>${esc(source.title)}</title>
<style>html,body{margin:0;height:100%;background:#000;overflow:hidden}video{width:100%;height:100%;object-fit:contain}
#e{position:fixed;inset:0;display:none;align-items:center;justify-content:center;color:#ccc;font:14px -apple-system,sans-serif;padding:24px;text-align:center}</style>
<video id="v" autoplay muted playsinline></video><div id="e"></div>
<script>
navigator.mediaDevices.getUserMedia({audio:false,video:{mandatory:{chromeMediaSource:"desktop",chromeMediaSourceId:${sid}}}})
 .then(function(s){document.getElementById("v").srcObject=s;})
 .catch(function(err){var e=document.getElementById("e");e.style.display="flex";e.textContent="Could not show this window: "+err.message;});
</script>`;
}

module.exports = { SCREEN_RECORDING_HELP, cleanSources, permissionCard, planMirror, mirrorPage };
