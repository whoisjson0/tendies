// The page is one business day. Each [data-from] section says what time it is
// at its top (and [data-to] at its bottom), in minutes; scrolling fills in the rest.

export function startClock(clock) {
  const sections = [...document.querySelectorAll("[data-from]")];
  let stops = [];
  let queued = false;

  const measure = () => {
    stops = sections.flatMap((el) => {
      const { top, bottom } = el.getBoundingClientRect();
      return [
        [top + scrollY, Number(el.dataset.from)],
        [bottom + scrollY, Number(el.dataset.to)],
      ];
    });
    draw();
  };

  const draw = () => {
    queued = false;
    // Read the time where the eye is, sliding from the top edge to the bottom
    // edge so the first and last minutes of the day are both reachable.
    const range = document.documentElement.scrollHeight - innerHeight;
    const y = scrollY + innerHeight * (range > 0 ? Math.min(1, scrollY / range) : 0);
    let minutes = stops[0][1];
    for (let i = 1; i < stops.length; i++) {
      const [y0, t0] = stops[i - 1];
      const [y1, t1] = stops[i];
      if (y < y0) break;
      minutes = y >= y1 ? t1 : t0 + ((t1 - t0) * (y - y0)) / (y1 - y0 || 1);
    }
    minutes = Math.round(minutes / 5) * 5;
    const hour = Math.floor(minutes / 60) % 24;
    const label = `${hour % 12 || 12}:${String(minutes % 60).padStart(2, "0")} ${hour < 12 ? "AM" : "PM"}`;
    if (clock.textContent !== label) clock.textContent = label;
  };

  addEventListener("scroll", () => {
    if (!queued) requestAnimationFrame(draw);
    queued = true;
  }, { passive: true });
  new ResizeObserver(measure).observe(document.body);
  measure();
}
