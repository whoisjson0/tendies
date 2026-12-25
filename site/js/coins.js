// Payday. Coins fall once when midnight arrives, bounce off the headline and
// the receipt, and stay where they land.

const COIN = 17; // art pixels across

export function startCoins(section, calm) {
  const canvas = section.querySelector("canvas");
  const ctx = canvas.getContext("2d");
  const sprite = new Image();
  let coins = [];
  let ledges = [];
  let width = 0;
  let height = 0;
  let scale = 3;
  let radius = 0;
  let state = "waiting"; // waiting, falling, done
  let raf = 0;

  function layout() {
    const box = section.getBoundingClientRect();
    width = Math.round(box.width);
    height = Math.round(box.height);
    const dpr = Math.min(2, devicePixelRatio || 1);
    canvas.width = width * dpr;
    canvas.height = height * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.imageSmoothingEnabled = false;
    scale = width < 700 ? 2 : 3;
    radius = COIN * scale * 0.37; // smaller than the art, so piles overlap

    ledges = [];
    const range = document.createRange();
    range.selectNodeContents(section.querySelector("h2"));
    for (const r of range.getClientRects()) {
      // Trim the line box down to roughly where the letters are.
      ledges.push({ x: r.left - box.left, y: r.top - box.top + r.height * 0.2, w: r.width, h: r.height * 0.6 });
    }
    const receipt = section.querySelector(".receipt").getBoundingClientRect();
    ledges.push({ x: receipt.left - box.left, y: receipt.top - box.top, w: receipt.width, h: receipt.height });
    // A gutter too narrow to fall through would fill up like a coin tube.
    for (const l of ledges) {
      const left = l.x < radius * 3 ? 0 : l.x;
      const right = width - l.x - l.w < radius * 3 ? width : l.x + l.w;
      l.x = left;
      l.w = right - left;
    }
  }

  function mint() {
    const count = Math.round(Math.min(120, 44 + width / 19));
    // Three spouts instead of an even drizzle, so the coins heap up.
    const spouts = [0.2, 0.52, 0.86].map((at) => (at + (Math.random() - 0.5) * 0.1) * width);
    const spread = () => (Math.random() + Math.random() + Math.random() - 1.5) * width * 0.17;
    coins = Array.from({ length: count }, (_, i) => ({
      x: Math.max(radius, Math.min(width - radius, spouts[i % 3] + spread())),
      y: -radius - i * 17 - Math.random() * 60,
      vx: (Math.random() - 0.5) * 120,
      vy: 300,
    }));
  }

  // Returns true once every coin has come to rest. A coin falls asleep after it
  // stays put for a moment on something that isn't moving, and then never moves
  // again, so heaps keep their shape and the loop always ends.
  function step(dt) {
    for (const c of coins) {
      if (c.asleep) continue;
      c.wasX = c.x;
      c.wasY = c.y;
      c.held = false;
      c.vy += 2300 * dt;
      c.x += c.vx * dt;
      c.y += c.vy * dt;
      if (c.x < radius) { c.x = radius; c.vx = Math.abs(c.vx) * 0.5; }
      if (c.x > width - radius) { c.x = width - radius; c.vx = -Math.abs(c.vx) * 0.5; }
      if (c.y > height - radius) {
        c.y = height - radius;
        c.vy = c.vy > 90 ? -c.vy * 0.42 : 0;
        c.vx *= 0.8;
        c.held = true;
      }
      for (const l of ledges) {
        const nx = Math.max(l.x, Math.min(c.x, l.x + l.w));
        const ny = Math.max(l.y, Math.min(c.y, l.y + l.h));
        const dx = c.x - nx;
        const dy = c.y - ny;
        const d = Math.hypot(dx, dy);
        if (d >= radius) continue;
        if (d === 0) { c.y = l.y - radius; c.vy = -Math.abs(c.vy) * 0.3; continue; }
        c.x = nx + (dx / d) * radius;
        c.y = ny + (dy / d) * radius;
        const into = (c.vx * dx + c.vy * dy) / d;
        if (into < 0) {
          const bounce = into < -90 ? 1.4 : 1;
          c.vx -= (bounce * into * dx) / d;
          c.vy -= (bounce * into * dy) / d;
        }
        c.vx *= Math.abs(c.vx) < 40 ? 0.9 : 0.985;
        c.held = true;
      }
    }
    for (let i = 0; i < coins.length; i++) {
      for (let j = i + 1; j < coins.length; j++) {
        const a = coins[i];
        const b = coins[j];
        if (a.asleep && b.asleep) continue;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        if (Math.abs(dx) > radius * 2 || Math.abs(dy) > radius * 2) continue;
        const d = Math.hypot(dx, dy) || 0.01;
        const overlap = (radius * 2 - d) * 0.4; // soft, so heaps hold together
        if (overlap <= 0) continue;
        const ux = dx / d;
        const uy = dy / d;
        const aGives = a.asleep ? 0 : b.asleep ? 1 : 0.5;
        const bGives = 1 - aGives;
        a.x -= ux * overlap * aGives; a.y -= uy * overlap * aGives;
        b.x += ux * overlap * bGives; b.y += uy * overlap * bGives;
        if (a.asleep) b.held = true;
        if (b.asleep) a.held = true;
        const rel = (b.vx - a.vx) * ux + (b.vy - a.vy) * uy;
        if (rel < 0) {
          const push = rel * 1.2;
          a.vx += push * ux * aGives; a.vy += push * uy * aGives;
          b.vx -= push * ux * bGives; b.vy -= push * uy * bGives;
        }
        a.vx *= 0.97; b.vx *= 0.97;
      }
    }
    let resting = true;
    for (const c of coins) {
      if (c.asleep) continue;
      c.y = Math.min(c.y, height - radius);
      const calmStep = c.held && Math.hypot(c.x - c.wasX, c.y - c.wasY) < 45 * dt;
      c.quiet = calmStep ? (c.quiet ?? 0) + dt : 0;
      if (c.quiet > 0.12) {
        c.asleep = true;
        c.vx = c.vy = 0;
      } else resting = false;
    }
    return resting;
  }

  function draw() {
    ctx.clearRect(0, 0, width, height);
    const w = sprite.naturalWidth * scale;
    const h = sprite.naturalHeight * scale;
    for (const [i, c] of coins.entries()) {
      if (c.y < -radius) continue;
      const nudge = (((i * 7) % 5) - 2) * scale;
      ctx.drawImage(sprite, Math.round(c.x - w / 2 + nudge), Math.round(c.y + h / 2 > height ? height - h : c.y - h / 2), w, h);
    }
  }

  function settle() {
    cancelAnimationFrame(raf);
    layout();
    mint();
    for (let i = 0; i < 2400 && !step(1 / 120); i++);
    draw();
    state = "done";
  }

  function fall() {
    state = "falling";
    layout();
    mint();
    let last = performance.now();
    const started = last;
    const frame = (now) => {
      const dt = Math.min(0.033, (now - last) / 1000);
      last = now;
      const resting = step(dt / 2) && step(dt / 2);
      draw();
      if (!resting && now - started < 20000) raf = requestAnimationFrame(frame);
      else state = "done";
    };
    raf = requestAnimationFrame(frame);
  }

  sprite.src = new URL("../art/coin.png", import.meta.url).href;
  Promise.all([sprite.decode(), document.fonts.ready]).then(() => {
    section.classList.add("raining");
    if (calm.matches) settle();
    else {
      new IntersectionObserver((entries, watcher) => {
        if (!entries.some((e) => e.isIntersecting)) return;
        watcher.disconnect();
        if (state === "waiting") fall();
      }, { rootMargin: "0px 0px -45% 0px" }).observe(section);
    }
    let known = section.offsetWidth;
    new ResizeObserver(() => {
      if (section.offsetWidth === known) return;
      known = section.offsetWidth;
      if (state !== "waiting") settle();
    }).observe(section);
  });
}
