// Three tenders with weight. They drop in on load, hop when poked, and can be
// picked up with a mouse. Distances are in art pixels, so it scales with the CSS.

const GRAVITY = 190;
const SQUASH_STIFFNESS = 520;
const SQUASH_DAMPING = 17;
const CRUMB_COLOURS = ["#ff9a00", "#d33a04", "#ffb70a", "#7a1500"];

export function startStack(root, calm) {
  const layers = [...root.querySelectorAll("img")].map((el, i) => ({
    el, y: 0, v: 0, x: 0, squash: 0, squashV: 0, held: false, floor: [20, 15, 9][i],
  }));
  const crumbs = [];
  let running = false;
  let last = 0;

  const unit = () => root.offsetWidth / 26;

  function crumble(layer, force) {
    if (force < 14) return;
    for (let i = 0; i < 6 && crumbs.length < 24; i++) {
      const el = document.createElement("i");
      el.style.background = CRUMB_COLOURS[i % CRUMB_COLOURS.length];
      root.append(el);
      crumbs.push({
        el, x: 3 + Math.random() * 20, y: 20 - layer.floor - layer.y,
        vx: (Math.random() - 0.5) * 34, v: 10 + Math.random() * force * 0.7,
      });
    }
  }

  function step(dt) {
    let awake = false;
    layers.forEach((layer, i) => {
      const below = layers[i - 1];
      const rest = below ? below.y : 0;
      if (!layer.held) {
        layer.v -= GRAVITY * dt;
        layer.y += layer.v * dt;
        layer.x *= Math.exp(-9 * dt);
      }
      if (layer.y <= rest) {
        const force = (below ? below.v : 0) - layer.v;
        layer.y = rest;
        if (force > 7) {
          for (let j = i; j >= 0; j--) layers[j].squashV -= (force * 0.075) / (1 + i - j);
          crumble(layer, force);
          layer.v = (below ? below.v : 0) + force * 0.16;
        } else {
          layer.v = below ? below.v : 0;
        }
      }
      layer.squashV += (-SQUASH_STIFFNESS * layer.squash - SQUASH_DAMPING * layer.squashV) * dt;
      layer.squash = Math.max(-0.28, Math.min(0.2, layer.squash + layer.squashV * dt));
      if (layer.held || layer.y > rest + 0.01 || Math.abs(layer.squashV) > 0.02
        || Math.abs(layer.squash) > 0.002 || Math.abs(layer.x) > 0.02) awake = true;
    });
    for (let i = crumbs.length - 1; i >= 0; i--) {
      const c = crumbs[i];
      c.v -= GRAVITY * dt;
      c.x += c.vx * dt;
      c.y += c.v * dt;
      if (c.y < 0) {
        c.el.remove();
        crumbs.splice(i, 1);
      } else awake = true;
    }
    return awake;
  }

  function draw() {
    const u = unit();
    let sunk = 0; // a squashed tender lowers whatever is sitting on it
    for (const layer of layers) {
      const sy = 1 + layer.squash;
      layer.el.style.transform =
        `translate(${layer.x * u}px, ${(sunk - layer.y) * u}px) scale(${1 - layer.squash * 0.45}, ${sy})`;
      sunk += (1 - sy) * 6;
    }
    for (const c of crumbs) c.el.style.transform = `translate(${c.x * u}px, ${(20 - c.y) * u}px)`;
  }

  function frame(now) {
    // The first frame's timestamp can predate wake(), leaving no time to step.
    let left = Math.max(0, Math.min(0.05, (now - last) / 1000));
    last = now;
    let awake = left === 0;
    while (left > 0) {
      awake = step(Math.min(left, 1 / 120)) || awake;
      left -= 1 / 120;
    }
    draw();
    running = awake;
    if (awake) requestAnimationFrame(frame);
    else for (const { el } of layers) el.style.transform = "";
  }

  function wake() {
    if (running) return;
    running = true;
    last = performance.now();
    requestAnimationFrame(frame);
  }

  // Which tender is under the pointer, by art row.
  const rowAt = (e) => ((e.clientY - root.getBoundingClientRect().top) / root.offsetHeight) * 20;
  const layerAt = (e) => {
    const row = rowAt(e);
    for (let i = 2; i > 0; i--) if (row < layers[i].floor - layers[i].y) return i;
    return 0;
  };

  let grab = null;
  root.addEventListener("pointerdown", (e) => {
    if (calm.matches || e.button !== 0) return;
    const index = layerAt(e);
    if (e.pointerType === "mouse") {
      e.preventDefault();
      root.setPointerCapture(e.pointerId);
      grab = { index, x: e.clientX, y: e.clientY, from: layers[index].y, fromX: layers[index].x, moved: false, last: e.timeStamp };
    } else {
      grab = { index, x: e.clientX, y: e.clientY, touch: true };
    }
  });
  root.addEventListener("pointermove", (e) => {
    if (!grab || grab.touch) return;
    const u = unit();
    const dx = (e.clientX - grab.x) / u;
    const dy = (grab.y - e.clientY) / u;
    if (!grab.moved && Math.hypot(dx, dy) < 0.4) return;
    grab.moved = true;
    const layer = layers[grab.index];
    const below = layers[grab.index - 1];
    const y = Math.min(16, Math.max(below ? below.y : 0, grab.from + dy));
    const dt = Math.max(0.008, (e.timeStamp - grab.last) / 1000);
    layer.v = Math.max(-60, Math.min(60, (y - layer.y) / dt));
    layer.y = y;
    layer.x = Math.max(-9, Math.min(5, grab.fromX + dx));
    layer.held = true;
    grab.last = e.timeStamp;
    wake();
  });
  const release = (e) => {
    if (!grab) return;
    const { index, moved, touch, x, y } = grab;
    grab = null;
    layers[index].held = false;
    const poked = touch ? Math.hypot(e.clientX - x, e.clientY - y) < 8 : !moved;
    if (e.type === "pointerup" && poked) {
      for (let i = index; i < 3; i++) layers[i].v = 38 + (i - index) * 9;
    }
    wake();
  };
  root.addEventListener("pointerup", release);
  root.addEventListener("pointercancel", release);

  if (!calm.matches) {
    layers.forEach((layer, i) => (layer.y = 34 + i * 17));
    draw();
    wake();
  }
  root.classList.add("ready");
}
