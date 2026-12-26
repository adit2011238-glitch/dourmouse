/* The orb: pulses while listening, swirls while thinking, ripples while speaking.
   Same drawing as the full-screen orb (ui/voice_orb.js), drawn into a canvas in the pane. */

const COLOURS = { idle: '140,150,170', listen: '90,200,250', think: '255,204,0', speak: '52,199,89' };

export function createOrb(canvas) {
  const g = canvas.getContext('2d');
  let state = 'idle';
  let level = 0;
  let raf = 0;
  let analyser = null;
  let buf = null;
  const t0 = performance.now();

  function frame(now) {
    raf = requestAnimationFrame(frame);
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth;
    const h = canvas.clientHeight;
    if (!w || !h) return;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    const t = (now - t0) / 1000;
    const cx = w / 2;
    const cy = h / 2;
    const base = Math.min(w, h) * 0.2;
    const c = COLOURS[state] || COLOURS.idle;
    if (analyser && (state === 'listen' || state === 'speak')) {
      analyser.getByteTimeDomainData(buf);
      let s = 0;
      for (let i = 0; i < buf.length; i++) {
        const v = (buf[i] - 128) / 128;
        s += v * v;
      }
      level = level * 0.8 + Math.min(1, Math.sqrt(s / buf.length) * 4) * 0.2;
    } else if (state === 'speak') level = 0.4 + 0.3 * Math.sin(t * 6);
    else level *= 0.9;
    let r = base;
    if (state === 'idle') r = base * (1 + 0.03 * Math.sin(t * 1.5));
    if (state === 'listen') r = base * (1 + 0.25 * level + 0.03 * Math.sin(t * 5));
    if (state === 'think') {
      for (let k = 0; k < 3; k++) {
        g.beginPath();
        g.lineWidth = 3;
        g.strokeStyle = 'rgba(' + c + ',' + (0.7 - k * 0.2) + ')';
        for (let a = 0; a <= 6.3; a += 0.05) {
          const rr = base * 1.15 + 14 * Math.sin(a * 3 + t * 2.2 + k * 2) + 8 * Math.sin(a * 5 - t * 3);
          const x = cx + rr * Math.cos(a + t * (0.8 + k * 0.3));
          const y = cy + rr * Math.sin(a + t * (0.8 + k * 0.3));
          if (a === 0) g.moveTo(x, y);
          else g.lineTo(x, y);
        }
        g.closePath();
        g.stroke();
      }
    }
    if (state === 'speak') {
      for (let j = 0; j < 4; j++) {
        const p = (t * 0.7 + j / 4) % 1;
        g.beginPath();
        g.arc(cx, cy, base * (1 + p * (0.9 + level)), 0, 6.2832);
        g.strokeStyle = 'rgba(' + c + ',' + 0.6 * (1 - p) + ')';
        g.lineWidth = 2;
        g.stroke();
      }
      r = base * (1 + 0.15 * level);
    }
    const grad = g.createRadialGradient(cx, cy, r * 0.2, cx, cy, r * 1.6);
    grad.addColorStop(0, 'rgba(' + c + ',0.95)');
    grad.addColorStop(0.55, 'rgba(' + c + ',0.35)');
    grad.addColorStop(1, 'rgba(' + c + ',0)');
    g.fillStyle = grad;
    g.beginPath();
    g.arc(cx, cy, r * 1.6, 0, 6.2832);
    g.fill();
  }

  raf = requestAnimationFrame(frame);
  let ac = null;
  function tap(node, toSpeakers) {
    try {
      ac = ac || new (window.AudioContext || window.webkitAudioContext)();
      analyser = ac.createAnalyser();
      analyser.fftSize = 512;
      buf = new Uint8Array(analyser.fftSize);
      node.connect(analyser);
      if (toSpeakers) analyser.connect(ac.destination);
      if (ac.state === 'suspended') ac.resume();
    } catch (_err) {
      analyser = null;
    }
  }
  return {
    setState(s) {
      state = COLOURS[s] ? s : 'idle';
      if (state === 'idle' || state === 'think') analyser = null;
    },
    tapStream(stream) {
      try {
        ac = ac || new (window.AudioContext || window.webkitAudioContext)();
        tap(ac.createMediaStreamSource(stream), false);
      } catch (_err) {
        analyser = null;
      }
    },
    tapAudio(el) {
      try {
        ac = ac || new (window.AudioContext || window.webkitAudioContext)();
        tap(ac.createMediaElementSource(el), true);
      } catch (_err) {
        analyser = null;
      }
    },
    destroy() {
      cancelAnimationFrame(raf);
      try {
        if (ac) ac.close();
      } catch (_err) {
        /* already closed */
      }
    },
  };
}
