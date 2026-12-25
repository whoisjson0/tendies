// The rules of a working day, with no DOM in sight. Numbers and scenarios come
// from rules.json and shifts.json, which tests/test_site.py checks against the bot.

export const fmt = (n) => n.toLocaleString("en-US");

export function taxOn(gross, rate) {
  if (gross <= 0 || rate <= 0) return 0;
  // Integer maths, floored, so it agrees with money.tax_amount to the nug.
  return Math.floor((gross * Math.round(rate * 1e6)) / 1e6);
}

const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"];

export function createGame(rules, shifts, random = Math.random) {
  const jobs = rules.stateCompanies.flatMap((company) =>
    company.jobs.map((job) => ({ ...job, company: company.name })),
  );
  const s = {
    day: 0, // business days since the Monday you started
    job: null,
    clockedIn: false,
    wallet: 0,
    streak: 0,
    lastClockin: null,
    milestone: 0,
    history: [], // one entry per closed business day: true if you worked it
    shift: null, // today's situation, until you pick something
    lastShift: null,
    shiftDone: false,
    company: null,
  };

  const credit = (gross) => {
    const tax = taxOn(gross, rules.taxRate);
    s.wallet += gross - tax;
    return { gross, tax, net: gross - tax };
  };

  return {
    state: s,
    jobs,
    fee: rules.baseFoundingFee,
    weekday: () => WEEKDAYS[s.day % 5],
    canFound: () => !s.company && s.wallet >= rules.baseFoundingFee,

    take(job) {
      if (s.job) return { error: "employed" };
      s.job = job;
      return { job };
    },

    clockIn() {
      if (!s.job) return { error: "unemployed" };
      if (s.clockedIn) return { error: "already" };
      s.clockedIn = true;
      s.streak = s.lastClockin === s.day - 1 ? s.streak + 1 : 1;
      s.lastClockin = s.day;
      let bonus = null;
      for (const [days, amount] of rules.streakMilestones) {
        if (s.streak < days || s.milestone >= days) continue;
        const paid = credit(amount);
        bonus = { days, gross: (bonus?.gross ?? 0) + paid.gross, net: (bonus?.net ?? 0) + paid.net };
        s.milestone = days;
      }
      return { bonus };
    },

    // Whatever is happening at work today. Never the same thing twice in a row.
    dealShift() {
      if (!s.clockedIn || s.shiftDone) return { error: "no-shift" };
      if (s.shift) return { shift: s.shift };
      const pool = shifts.jobs[s.job.title];
      const fresh = pool.filter((scenario) => scenario.id !== s.lastShift);
      const deck = fresh.length ? fresh : pool;
      s.shift = deck[Math.floor(random() * deck.length)];
      s.lastShift = s.shift.id;
      return { shift: s.shift };
    },

    // One weighted outcome per choice, as in services/shifts.py. Tips pay on the spot.
    choose(index) {
      const choice = s.shift?.choices[index];
      if (!choice) return { error: "no-shift" };
      const total = choice.outcomes.reduce((sum, o) => sum + o.weight, 0);
      let roll = random() * total;
      const outcome = choice.outcomes.find((o) => (roll -= o.weight) < 0) ?? choice.outcomes.at(-1);
      s.shift = null;
      s.shiftDone = true;
      return { choice, text: outcome.text, tip: credit(outcome.tip) };
    },

    // Midnight. Wages land only for people who clocked in, and only now.
    close() {
      const weekday = this.weekday();
      const worked = s.clockedIn;
      const wage = worked ? credit(s.job.dailyWage) : null;
      s.history.push(worked);
      s.clockedIn = false;
      s.shift = null;
      s.shiftDone = false;
      s.day += 1;
      return { weekday, worked, wage, weekend: s.day % 5 === 0 };
    },

    found(rawTicker, rawName, rawIndustry) {
      if (s.company) return { error: "done" };
      const ticker = rawTicker.trim().toUpperCase();
      const name = rawName.trim();
      const industry = rawIndustry.trim().toLowerCase();
      if (!/^[A-Z0-9]{1,4}$/.test(ticker)) return { error: "ticker" };
      if (!name) return { error: "name" };
      if (!rules.industries.includes(industry)) return { error: "industry" };
      if (rules.stateCompanies.some((c) => c.ticker === ticker)) return { error: "taken", ticker };
      if (s.wallet < rules.baseFoundingFee) return { error: "broke" };
      s.wallet -= rules.baseFoundingFee;
      s.company = { ticker, name, industry };
      return { company: s.company };
    },
  };
}
