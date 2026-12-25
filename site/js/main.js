import { startClock } from "./clock.js";
import { startStack } from "./stack.js";
import { startCoins } from "./coins.js";
import { startDemo } from "./demo.js";

const calm = matchMedia("(prefers-reduced-motion: reduce)");

startClock(document.querySelector(".clock"));
startStack(document.querySelector(".stack"), calm);
startCoins(document.querySelector(".midnight"), calm);
startDemo(document.querySelector(".shift"), calm);

const seen = new IntersectionObserver(
  (entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add("seen");
      seen.unobserve(entry.target);
    }
  },
  { threshold: 0.55 },
);
document.querySelectorAll("[data-seen]").forEach((el) => seen.observe(el));
