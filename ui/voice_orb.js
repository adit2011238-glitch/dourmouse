/* Voice orb screen: full-screen canvas orb. States: idle, listen (pulses with
   mic level), think (swirls), speak (ripples with audio level). No branding. */
(function () {
  'use strict';
  var overlay, canvas, ctx, lineEl, state = 'idle', level = 0, t0 = performance.now();
  var raf = 0, ac = null, analyser = null, buf = null;

  function build() {
    overlay = document.createElement('div');
    overlay.id = 'orbScreen';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:9999;background:#05070b;display:none;' +
      'flex-direction:column;align-items:center;justify-content:center';
    canvas = document.createElement('canvas');
    canvas.style.cssText = 'width:100%;flex:1;min-height:0';
    lineEl = document.createElement('div');
    lineEl.style.cssText = 'color:#cfd6e4;font:18px -apple-system,system-ui,sans-serif;' +
      'padding:0 8vw 9vh;text-align:center;min-height:2.4em;max-width:900px';
    overlay.appendChild(canvas); overlay.appendChild(lineEl);
    overlay.addEventListener('click', function (e) { if (e.target === overlay) close(); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
    document.body.appendChild(overlay);
    ctx = canvas.getContext('2d');
  }

  function colour() {
    return state === 'listen' ? '90,200,250' : state === 'think' ? '255,204,0' :
      state === 'speak' ? '52,199,89' : '140,150,170';
  }

  function frame(now) {
    raf = requestAnimationFrame(frame);
    var dpr = window.devicePixelRatio || 1;
    var w = canvas.clientWidth, h = canvas.clientHeight;
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) { canvas.width = w * dpr; canvas.height = h * dpr; }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    var t = (now - t0) / 1000, cx = w / 2, cy = h / 2, base = Math.min(w, h) * 0.16, c = colour();
    if (analyser && (state === 'listen' || state === 'speak')) {
      analyser.getByteTimeDomainData(buf);
      var s = 0; for (var i = 0; i < buf.length; i++) { var v = (buf[i] - 128) / 128; s += v * v; }
      level = level * 0.8 + Math.min(1, Math.sqrt(s / buf.length) * 4) * 0.2;
    } else if (state === 'speak') { level = 0.4 + 0.3 * Math.sin(t * 6); }
    else { level *= 0.9; }
    var r = base;
    if (state === 'idle') r = base * (1 + 0.03 * Math.sin(t * 1.5));
    if (state === 'listen') r = base * (1 + 0.25 * level + 0.03 * Math.sin(t * 5));
    if (state === 'think') {
      for (var k = 0; k < 3; k++) {
        ctx.beginPath(); ctx.lineWidth = 3; ctx.strokeStyle = 'rgba(' + c + ',' + (0.7 - k * 0.2) + ')';
        for (var a = 0; a <= 6.30; a += 0.05) {
          var rr = base * 1.15 + 14 * Math.sin(a * 3 + t * 2.2 + k * 2) + 8 * Math.sin(a * 5 - t * 3);
          var x = cx + rr * Math.cos(a + t * (0.8 + k * 0.3)), y = cy + rr * Math.sin(a + t * (0.8 + k * 0.3));
          if (a === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.closePath(); ctx.stroke();
      }
    }
    if (state === 'speak') {
      for (var j = 0; j < 4; j++) {
        var p = ((t * 0.7 + j / 4) % 1);
        ctx.beginPath(); ctx.arc(cx, cy, base * (1 + p * (0.9 + level)), 0, 6.2832);
        ctx.strokeStyle = 'rgba(' + c + ',' + (0.6 * (1 - p)) + ')'; ctx.lineWidth = 2; ctx.stroke();
      }
      r = base * (1 + 0.15 * level);
    }
    var g = ctx.createRadialGradient(cx, cy, r * 0.2, cx, cy, r * 1.6);
    g.addColorStop(0, 'rgba(' + c + ',0.95)'); g.addColorStop(0.55, 'rgba(' + c + ',0.35)'); g.addColorStop(1, 'rgba(' + c + ',0)');
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, r * 1.6, 0, 6.2832); ctx.fill();
  }

  function tap(node) {
    try {
      ac = ac || new (window.AudioContext || window.webkitAudioContext)();
      analyser = ac.createAnalyser(); analyser.fftSize = 512; buf = new Uint8Array(analyser.fftSize);
      node.connect(analyser);
    } catch (_) { analyser = null; }
  }

  function open() {
    if (!overlay) build();
    overlay.style.display = 'flex'; t0 = performance.now();
    if (!raf) raf = requestAnimationFrame(frame);
  }
  function close() {
    if (!overlay) return;
    overlay.style.display = 'none'; cancelAnimationFrame(raf); raf = 0;
  }

  window.VoiceOrb = {
    open: open, close: close,
    isOpen: function () { return !!overlay && overlay.style.display !== 'none'; },
    setState: function (s) { state = s || 'idle'; if (state === 'idle' || state === 'think') analyser = null; },
    setLine: function (txt) { if (lineEl) lineEl.textContent = txt || ''; },
    tapStream: function (stream) { try { ac = ac || new (window.AudioContext || window.webkitAudioContext)(); tap(ac.createMediaStreamSource(stream)); } catch (_) {} },
    tapAudio: function (el) {
      try { ac = ac || new (window.AudioContext || window.webkitAudioContext)();
        var src = ac.createMediaElementSource(el); tap(src); analyser && analyser.connect(ac.destination);
        if (ac.state === 'suspended') ac.resume(); } catch (_) {}
    }
  };
})();
