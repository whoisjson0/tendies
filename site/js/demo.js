import { createGame, fmt } from "./shift.js";

const INVITE = document.querySelector("a.add").href;
const KNOWN = ["play", "jobs", "clockin", "balance", "found", "help"];
// The bot's other slash commands, which the demo only waves at.
const ELSEWHERE = ["sell", "market", "company", "leaderboard", "settings", "invite", "bug"];

const h = (tag, props = {}, ...children) => {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children.flat().filter((c) => c != null && c !== false));
  return el;
};
const b = (text) => h("b", { textContent: text });
const nug = (n) => b(`${fmt(n)} nug`);

export async function startDemo(root, calm) {
  let rules;
  let shifts;
  try {
    [rules, shifts] = await Promise.all(
      ["../rules.json", "../shifts.json"].map(async (path) => {
        const res = await fetch(new URL(path, import.meta.url));
        if (!res.ok) throw new Error(`${path}: ${res.status}`);
        return res.json();
      }),
    );
  } catch (error) {
    console.error("The demo could not load its rules.", error);
    return; // the written-out first day stays on the page
  }

  const log = root.querySelector(".log");
  const controls = root.querySelector(".controls");
  const form = root.querySelector(".type");
  const input = form.querySelector("input");
  const card = root.querySelector(".card");
  const percent = `${Math.round(rules.taxRate * 100)}%`;

  let game;
  let view; // which set of controls is showing: "home", "jobs" or "found"
  let working = 0;

  // Talking

  const scroll = () => (log.scrollTop = log.scrollHeight);
  const say = (...lines) => {
    const entry = h("div", { className: "bot" }, lines.map((line) => h("p", {}, line)));
    log.append(entry);
    while (log.children.length > 80) log.firstChild.remove();
    scroll();
    return entry;
  };
  const heard = (text) => {
    log.append(h("p", { className: "you", textContent: text }));
    scroll();
  };

  // What each command does

  const act = {
    play() {
      view = "home";
      const s = game.state;
      if (!s.job) return say("You're broke and unemployed. Good news: the state hires anybody.");
      const purse = ["You have ", nug(s.wallet), "."];
      if (game.canFound()) return say([...purse, " That's enough to start a company."]);
      if (s.shift) return say([...purse, " You're on shift."], s.shift.prompt);
      if (s.clockedIn && !s.shiftDone) return say([...purse, " Your shift is waiting, and shifts tip."]);
      if (s.clockedIn) return say([...purse, " Nothing left to do today. Your wage lands at midnight."]);
      return say([...purse, ` It's ${game.weekday()} and you haven't clocked in yet.`]);
    },

    jobs() {
      if (game.state.job) {
        view = "home";
        return say(`You already work as a ${game.state.job.title}. One job at a time.`);
      }
      view = "jobs";
      return say(`${game.jobs.length} jobs open, no interview. Pick one.`);
    },

    take(job) {
      const result = game.take(job);
      view = "home";
      if (result.error) return act.jobs();
      return say(
        ["You're hired. ", b(`${job.title} at ${job.company}`), ", ", nug(job.dailyWage), ` a day before ${percent} tax.`],
        job.description,
      );
    },

    clockin() {
      view = "home";
      const result = game.clockIn();
      if (result.error === "unemployed") return say("You need a job first.");
      if (result.error === "already") return say("You're already on the clock. Payday is midnight.");
      const s = game.state;
      return say(
        ["Clocked in. ", nug(s.job.dailyWage), " lands at midnight, minus tax."],
        s.streak > 1 && `That's ${s.streak} business days in a row.`,
        result.bonus && [
          `${result.bonus.days}-day bonus: ${fmt(result.bonus.gross)}, so `,
          nug(result.bonus.net), " after tax. It's already in your wallet.",
        ],
      );
    },

    shift() {
      return say(game.dealShift().shift.prompt);
    },

    choose(index) {
      const result = game.choose(index);
      if (result.error) return;
      return say(
        result.text,
        result.tip.net
          ? ["Tip: ", nug(result.tip.net), ` after tax (${fmt(result.tip.gross)} before).`]
          : "No tip.",
      );
    },

    midnight() {
      view = "home";
      const { weekday, worked, wage, weekend } = game.close();
      punch();
      return say(
        worked
          ? [`Midnight. ${weekday} pays ${fmt(wage.gross)}, tax takes ${fmt(wage.tax)}, you keep `, nug(wage.net), "."]
          : game.state.job
            ? `Midnight. Everyone who clocked in on ${weekday} got paid. You didn't clock in.`
            : "Midnight. Everyone with a job got paid.",
        weekend && "That's the week. The bot has odd jobs on weekends, but this demo skips to Monday.",
      );
    },

    balance() {
      const s = game.state;
      view = "home";
      return say(
        ["Wallet: ", nug(s.wallet)],
        s.job ? `Job: ${s.job.title}, ${fmt(s.job.dailyWage)} a day` : "Job: none",
        `Streak: ${s.streak} business ${s.streak === 1 ? "day" : "days"}`,
      );
    },

    help() {
      return say(
        ["Mostly you just press ", b("/play"), " and it tells you what's next."],
        "Also here: /jobs, /clockin, /balance, /found.",
      );
    },

    found(args = "") {
      if (!game.canFound()) {
        view = "home";
        return say([
          "Your first company costs ", nug(game.fee), ". You have ", nug(game.state.wallet), ".",
        ]);
      }
      const words = args.trim().split(/\s+/).filter(Boolean);
      if (words.length < 3) {
        view = "found";
        return say("Fill this in and it's yours.");
      }
      return act.sign(words[0], words.slice(1, -1).join(" ").replace(/^["']|["']$/g, ""), words.at(-1));
    },

    sign(ticker, name, industry) {
      const result = game.found(ticker, name, industry);
      if (result.error) {
        view = "found";
        return say({
          ticker: "A ticker is 1 to 4 letters or numbers, like MOON.",
          name: "It needs a name.",
          industry: `Pick an industry: ${rules.industries.join(", ")}.`,
          taken: `${result.ticker} is taken.`,
        }[result.error]);
      }
      const c = result.company;
      view = "end";
      return say(
        [b(`${c.name} (${c.ticker})`), ` is in business. You own all ${fmt(rules.sharesAtFounding)} shares and the bank account is empty.`],
        "Next you'd hire somebody. That takes other people, so this is where the demo ends.",
      );
    },
  };

  // Work every day until a company is affordable, one punch at a time.
  async function grind() {
    const run = ++working;
    const had = controls.contains(document.activeElement);
    const from = game.state.day;
    let tips = 0;
    const rows = h("div", { className: "bot tally" });
    rows.setAttribute("aria-live", "off");
    log.append(rows);
    controls.replaceChildren(h("p", { className: "busy", textContent: "Working..." }));
    form.hidden = true;
    while (!game.canFound()) {
      const weekday = game.weekday();
      const before = game.state.wallet;
      const start = game.state.clockedIn ? {} : game.clockIn();
      const { shift } = game.dealShift();
      if (shift) {
        const { choices } = shift;
        tips += game.choose(Math.floor(Math.random() * choices.length)).tip.net;
      }
      game.close();
      punch();
      rows.append(h("p", {}, `${weekday} `, b(`+${fmt(game.state.wallet - before)}`), start.bonus && ` with the ${start.bonus.days}-day bonus`));
      scroll();
      if (!calm.matches) await new Promise((done) => setTimeout(done, 260));
      if (run !== working) return;
    }
    form.hidden = false;
    const days = game.state.day - from;
    say([`${days} more ${days === 1 ? "shift" : "shifts"}, ${fmt(tips)} in tips, and you have `, nug(game.state.wallet), ". You can start a company."]);
    view = "home";
    render();
    if (had && document.activeElement === document.body) refocus();
  }

  // Buttons

  const button = (label, onclick, kind = "") => h("button", { type: "button", className: kind, textContent: label, onclick });
  const press = (label, action, kind) => button(label, () => { heard(label); action(); render(); }, kind);

  function jobPicker() {
    const select = h("select", { id: "job" },
      rules.stateCompanies.map((company) => {
        const group = h("optgroup", { label: company.name });
        group.append(...game.jobs.filter((j) => j.company === company.name).map((job) =>
          h("option", { value: job.title, textContent: `${job.title}, ${fmt(job.dailyWage)} a day` })));
        return group;
      }));
    return h("form", {
      className: "pick",
      onsubmit(e) {
        e.preventDefault();
        const job = game.jobs.find((j) => j.title === select.value);
        heard(job.title);
        act.take(job);
        render();
      },
    }, h("label", { className: "hush", htmlFor: "job", textContent: "Pick a job" }), select, h("button", { className: "go", textContent: "Take it" }));
  }

  function foundForm() {
    const field = (id, label, props) => h("div", {}, h("label", { htmlFor: id, textContent: label }), h("input", { id, required: true, autocomplete: "off", ...props }));
    const industry = h("select", { id: "industry" }, rules.industries.map((i) => h("option", { textContent: i })));
    const el = h("form", {
      className: "found",
      onsubmit(e) {
        e.preventDefault();
        const [ticker, name] = [el.elements.ticker.value, el.elements.company.value];
        heard(`/found ${ticker} ${name} ${industry.value}`);
        act.sign(ticker, name, industry.value);
        render();
      },
    },
    field("company", "Name", { maxLength: 40, placeholder: "Moon Mining" }),
    field("ticker", "Ticker", { maxLength: 4, pattern: "[A-Za-z0-9]{1,4}", placeholder: "MOON", title: "1 to 4 letters or numbers" }),
    h("div", {}, h("label", { htmlFor: "industry", textContent: "What does it do?" }), industry),
    h("button", { className: "go", textContent: `Start it for ${fmt(game.fee)} nug` }));
    return el;
  }

  function buttons() {
    const s = game.state;
    if (view === "end") {
      return [
        h("a", { className: "go", href: INVITE, textContent: "Add to Discord" }),
        button("Start over", () => { begin(); refocus(); }),
      ];
    }
    if (view === "jobs") return [jobPicker()];
    if (view === "found") return [foundForm()];
    if (!s.job) return [press("Find a job", act.jobs, "go")];
    if (s.shift) return s.shift.choices.map((choice, i) => press(choice.label, () => act.choose(i), "go"));
    const list = [];
    if (game.canFound()) list.push(press("Start a company", act.found, "go"));
    if (!s.clockedIn) list.push(press("Clock in", act.clockin, game.canFound() ? "" : "go"));
    if (s.clockedIn && !s.shiftDone) list.push(press("Do your shift", act.shift, game.canFound() ? "" : "go"));
    if (s.clockedIn || s.day > 0) list.push(press("Skip to midnight", act.midnight, "night"));
    if (s.day >= 2 && !game.canFound()) list.push(button("Keep working until I can afford a company", grind));
    return list;
  }

  const refocus = () => controls.querySelector("button, a, select, input")?.focus({ preventScroll: true });

  function render() {
    // The pressed button is about to vanish; hand keyboard focus to its successor.
    const had = controls.contains(document.activeElement);
    controls.replaceChildren(...buttons());
    form.hidden = view === "end";
    if (had) refocus();
    punch();
    scroll();
  }

  // The time card

  function punch() {
    const s = game.state;
    const week = Math.floor(s.day / 5);
    const first = Math.max(0, week - 2);
    card.querySelector(".job").textContent = s.job ? s.job.title : "Unemployed";
    card.querySelector(".wallet").textContent = fmt(s.wallet);
    card.querySelector(".goal").textContent = s.company
      ? `Owner of ${s.company.ticker}`
      : `A company costs ${fmt(game.fee)}`;
    const body = card.querySelector("tbody");
    body.replaceChildren(...[0, 1, 2].map((row) => {
      const w = first + row;
      return h("tr", {}, h("th", { scope: "row", textContent: `Wk ${w + 1}` }), [0, 1, 2, 3, 4].map((d) => {
        const day = w * 5 + d;
        const done = s.history[day];
        const now = day === s.day;
        const cell = h("td");
        if (done || (now && s.clockedIn)) {
          cell.className = "in";
          cell.append(h("span", { textContent: "IN" }));
          if (day !== punch.last && day >= s.day - 1 && day > (punch.last ?? -1)) {
            cell.classList.add("fresh");
            punch.last = day;
          }
        } else if (done === false) {
          cell.className = "missed";
          cell.append(h("span", { textContent: "0" }));
        } else if (now && !s.company) cell.className = "today";
        return cell;
      }));
    }));
  }

  // Typing

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = input.value.trim();
    input.value = "";
    if (!text) return;
    heard(text);
    const [, slash, name, args] = text.match(/^([/$]?)(\S*)\s*(.*)$/s);
    const command = name.toLowerCase();
    if (!slash) {
      say(KNOWN.includes(command) ? `Close. Commands start with a slash: /${command}` : "I only speak in commands. Try /play.");
    } else if (KNOWN.includes(command)) {
      act[command](args);
    } else if (ELSEWHERE.includes(command)) {
      say(`/${command} works in Discord, but not in this demo.`);
    } else {
      say(`I don't know "${text.slice(0, 40)}". /help has the short list.`);
    }
    render();
  });

  function begin() {
    working += 1;
    game = createGame(rules, shifts);
    view = "home";
    punch.last = undefined;
    log.replaceChildren();
    heard("/play");
    act.play();
    render();
  }

  begin();
  root.classList.add("live");
}
