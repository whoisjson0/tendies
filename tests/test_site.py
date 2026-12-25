"""The promotional site in ``site/`` must keep telling the truth about the bot."""

from __future__ import annotations

import datetime as dt
from html.parser import HTMLParser
from importlib import resources
import json
from pathlib import Path
import random
import re
import shutil
import subprocess
import tomllib
from urllib.parse import parse_qs, urlsplit

import pytest

from tendies import config, formatting, gameday, money, scheduler, tick
from tendies.services import economy, employment, shifts

SITE = Path(__file__).resolve().parents[1] / "site"
PAGES = sorted(SITE.glob("*.html"))
CLIENT_ID = "1510525289191575593"
OG_BASE = "https://whoisjson0.github.io/tendies/"
VOID = {"br", "img", "input", "link", "meta"}


class Page(HTMLParser):
    """Collects the references, ids and visible text of one page."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.refs: list[str] = []
        self.ids: set[str] = set()
        self.meta: dict[str, str] = {}
        self.text = ""
        self._stack: list[str] = []
        self.feed(path.read_text(encoding="utf-8"))
        self.text = " ".join(self.text.split())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in VOID:
            self._stack.append(tag)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag == "meta":
            self.meta[attrs.get("property") or attrs.get("name") or ""] = attrs.get("content", "")
        self.refs += [attrs[key] for key in ("href", "src") if attrs.get(key)]

    def handle_endtag(self, tag):
        while self._stack and self._stack.pop() != tag:
            pass

    def handle_data(self, data):
        if not {"script", "style"} & set(self._stack):
            self.text += data + " "


@pytest.fixture(scope="module")
def rules() -> dict:
    return json.loads((SITE / "rules.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def index() -> Page:
    return Page(SITE / "index.html")


# -- the demo's numbers are the bot's numbers -------------------------------


def test_rules_match_the_bot(rules):
    assert rules["taxRate"] == config.DEFAULT_TAX_RATE
    assert rules["baseFoundingFee"] == config.BASE_FOUNDING_FEE
    assert rules["feeMultiplier"] == config.FEE_MULTIPLIER
    assert rules["sharesAtFounding"] == config.SHARES_AT_FOUNDING
    assert rules["productivity"] == config.DEFAULT_PRODUCTIVITY
    assert rules["insolvencyGraceDays"] == config.INSOLVENCY_GRACE_DAYS
    assert tuple(rules["industries"]) == config.INDUSTRIES


def test_streak_bonuses_match_the_bot(rules):
    assert tuple(map(tuple, rules["streakMilestones"])) == config.STREAK_MILESTONES


def test_state_jobs_match_the_bot(rules):
    ours = [
        (c["name"], c["ticker"], c["industry"],
         [(j["title"], j["dailyWage"], j["description"]) for j in c["jobs"]])
        for c in rules["stateCompanies"]
    ]
    theirs = [
        (c.name, economy._state_ticker(c.name), c.industry,
         [(j.title, j.daily_wage, j.description) for j in c.jobs])
        for c in config.STATE_COMPANIES
    ]
    assert ours == theirs


def test_shift_scenarios_are_the_bots():
    source = resources.files("tendies").joinpath("data", "shifts.json").read_text("utf-8")
    ours = json.loads((SITE / "shifts.json").read_text(encoding="utf-8"))
    assert ours == {"jobs": json.loads(source)["jobs"]}


class FixedRolls(random.Random):
    """Feeds the bot the same rolls, in the same order, as the demo gets."""

    def __init__(self, rolls: list[float]) -> None:
        super().__init__()
        self._rolls = iter(rolls)

    def random(self) -> float:
        return next(self._rolls)

    def choice(self, seq):
        return seq[int(self.random() * len(seq))]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("title", [j.title for c in config.STATE_COMPANIES for j in c.jobs])
async def test_demo_pays_what_the_bot_pays(world, title):
    """Play the same twenty-two business days in the demo and the real services."""
    days, missed, unplayed = 22, 6, 8
    source = random.Random(title)
    rolls = [source.random() for _ in range(days * 2)]
    picks = [source.randrange(2) for _ in range(days)]
    script = f"""
      import {{ readFileSync }} from "node:fs";
      import {{ createGame }} from {json.dumps((SITE / "js/shift.js").as_uri())};
      const read = (name) => JSON.parse(readFileSync({json.dumps(str(SITE))} + "/" + name, "utf8"));
      const rolls = {json.dumps(rolls)};
      const picks = {json.dumps(picks)};
      const game = createGame(read("rules.json"), read("shifts.json"), () => rolls.shift());
      game.take(game.jobs.find((job) => job.title === {json.dumps(title)}));
      const out = [];
      for (let day = 0; day < {days}; day++) {{
        let played = null;
        if (day !== {missed}) {{
          const {{ bonus }} = game.clockIn();
          const {{ shift }} = game.dealShift();
          played = [bonus?.days ?? 0, bonus?.gross ?? 0, shift.id];
          if (day !== {unplayed}) {{
            const {{ text, tip }} = game.choose(picks[day]);
            played.push(text, tip.gross, tip.tax);
          }}
        }}
        const open = game.state.wallet;
        game.close();
        out.push([played, open, game.state.wallet, game.state.streak]);
      }}
      console.log(JSON.stringify(out));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True, timeout=30,
    )

    player = 42
    session, state = world.session, world.state
    rng = FixedRolls(rolls)
    await world.set_weekday("monday")
    listings = await employment.list_open_jobs(session, state)
    job = next(job for job in listings if job.title == title)
    await employment.apply_to_job(session, state, player, job.job_id)
    expected = []
    streak = 0
    for day in range(days):
        while gameday.is_weekend(state.game_day):
            await world.tick()
        played = None
        if day != missed:
            clocked = await employment.clock_in(session, state, player)
            streak = clocked.streak
            dealt = await shifts.deal_shift(session, state, player, rng=rng)
            played = [clocked.bonus_milestone, clocked.bonus_gross, dealt.scenario_id]
            if day != unplayed:
                done = await shifts.play_shift(
                    session, state, player, dealt.scenario_id, picks[day], rng=rng
                )
                played += [done.text, done.tip_gross, done.tip_tax]
        before = await world.wallet(player)
        await world.tick()
        expected.append([played, before, await world.wallet(player), streak])
    assert json.loads(result.stdout) == expected
    dealt_ids = [row[0][2] for row in expected if row[0]]
    assert all(a != b for a, b in zip(dealt_ids, dealt_ids[1:]))


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_demo_pays_several_milestones_together():
    """A streak already past unclaimed milestones collects them all, as in clock_in."""
    script = f"""
      import {{ readFileSync }} from "node:fs";
      import {{ createGame }} from {json.dumps((SITE / "js/shift.js").as_uri())};
      const read = (name) => JSON.parse(readFileSync({json.dumps(str(SITE))} + "/" + name, "utf8"));
      const game = createGame(read("rules.json"), read("shifts.json"), () => 0);
      game.take(game.jobs[0]);
      Object.assign(game.state, {{ day: 5, streak: 5, lastClockin: 4 }});
      console.log(JSON.stringify([game.clockIn().bonus, game.state.wallet]));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True, timeout=30,
    )
    due = [amount for days, amount in config.STREAK_MILESTONES if days <= 6]
    net = sum(amount - money.tax_amount(amount, config.DEFAULT_TAX_RATE) for amount in due)
    bonus = {"days": 5, "gross": sum(due), "net": net}
    assert len(due) == 2
    assert json.loads(result.stdout) == [bonus, net]


# -- claims written into the page -------------------------------------------


def test_fees_and_first_day_in_the_copy(index):
    for owned in range(4):
        fee = config.BASE_FOUNDING_FEE * config.FEE_MULTIPLIER**owned
        assert formatting.abbr(fee).replace(".0", "") in index.text
    wage = config.STATE_COMPANIES[0].jobs[0].daily_wage
    tax = money.tax_amount(wage, config.DEFAULT_TAX_RATE)
    assert f"pays {wage:,}, tax takes {tax:,}, you keep {wage - tax:,} nug" in index.text
    assert f"before {config.DEFAULT_TAX_RATE:.0%} tax" in index.text
    assert config.INSOLVENCY_GRACE_DAYS == 3 and "three days running" in index.text


#: The made-up day on the page: who worked, and the shift that won it.
EXAMPLE_STAFF = {
    "@marlow": (None, "Drive-Thru Attendant"),
    "@tibs": ("CRSP", 4_000),
    "@june": ("CRSP", 4_000),
    "@otto": ("HOLE", 6_000),
}
EXAMPLE_SHIFT = ("drive-goose", "Ask it to pull forward", 5_000)


def test_example_post_is_what_the_bot_would_post(index):
    """Render the example with the bot's own code and find every line of it."""
    scenario_id, label, tip = EXAMPLE_SHIFT
    jobs = {j.title: j.daily_wage for c in config.STATE_COMPANIES for j in c.jobs}
    ids = {name: number for number, name in enumerate(EXAMPLE_STAFF, 1)}
    (winner, (_, job)), *_ = EXAMPLE_STAFF.items()
    scenario = next(s for s in shifts.CATALOG.jobs[job] if s.id == scenario_id)
    choice = next(c for c in scenario.choices if c.label == label)
    assert tip in {outcome.tip for outcome in choice.outcomes}

    report = tick.TickReport(
        guild_id=1, game_day=dt.date(2026, 1, 2), weekday="friday", is_business_day=True,
        best_tip=shifts.BestTip(ids[winner], tip, scenario.prompt, label),
        state_payroll_paid=jobs[job],
    )
    for ticker in ("CRSP", "HOLE"):
        wages = [wage for employer, wage in EXAMPLE_STAFF.values() if employer == ticker]
        made = len(wages) * config.DEFAULT_PRODUCTIVITY
        assert sum(wages) <= made
        report.total_payroll += sum(wages)
        report.companies.append(tick.CompanyTickResult(
            company_id=1, ticker=ticker, name=ticker, industry="food", sentiment=1.0,
            workers=len(wages), tentative_revenue=made, realized_revenue=made,
            payroll_due=sum(wages), payroll_paid=sum(wages), tax_withheld=0,
            insolvent=False, bankrupted=False,
        ))
    post = scheduler.render_tick_report(report, paid=list(ids.values()))

    lines = [post.title, *post.description.splitlines()]
    for field in post.fields:
        lines += [field.name, *field.value.splitlines()]
    page = "".join(index.text.split())
    for line in lines:
        line = re.sub(r"<:\w+:\d+>", "", line).replace("**", "").removeprefix("> ")
        for name, number in ids.items():
            line = line.replace(f"<@{number}>", name)
        plain = "".join(line.encode("ascii", "ignore").decode().split())
        assert plain in page, line


def test_demo_knows_every_slash_command():
    cogs = (SITE.parent / "src/tendies/cogs").glob("*.py")
    real = {
        name
        for cog in cogs
        for name in re.findall(r"app_commands\.command\(\s*name=\"(\w+)\"", cog.read_text("utf-8"))
    }
    demo = (SITE / "js/demo.js").read_text("utf-8")
    lists = re.findall(r"^const (?:KNOWN|ELSEWHERE) = \[(.*)\];$", demo, re.M)
    assert len(lists) == 2
    assert set(re.findall(r'"(\w+)"', " ".join(lists))) == real


# -- links and files --------------------------------------------------------


def test_install_links(index):
    links = [ref for ref in index.refs if "discord.com" in ref]
    assert len(links) >= 2
    for link in links:
        url = urlsplit(link)
        assert (url.scheme, url.netloc, url.path) == ("https", "discord.com", "/oauth2/authorize")
        query = parse_qs(url.query, strict_parsing=True)
        assert query["client_id"] == [CLIENT_ID]
        assert set(query["scope"][0].split()) == {"bot", "applications.commands"}
        assert int(query["permissions"][0]) == config.INVITE_PERMISSIONS


@pytest.mark.parametrize("path", PAGES, ids=lambda path: path.name)
def test_local_references_exist(path):
    page = Page(path)
    for ref in page.refs:
        url = urlsplit(ref)
        if url.scheme:
            assert url.scheme == "https"
            continue
        assert not ref.startswith("/"), f"{ref} breaks under a subpath"
        target = (path.parent / url.path).resolve() if url.path else path
        if target.is_dir():
            target /= "index.html"
        assert target.is_file(), ref
        if url.fragment:
            assert url.fragment in Page(target).ids, ref


def test_css_and_module_references_exist():
    for sheet in SITE.glob("css/*.css"):
        for ref in re.findall(r"url\(([^)\"']+)\)", sheet.read_text(encoding="utf-8")):
            assert (sheet.parent / ref).is_file(), ref
    for module in SITE.glob("js/*.js"):
        source = module.read_text(encoding="utf-8")
        for ref in re.findall(r"""["'](\.\.?/[\w./-]+)["']""", source):
            assert (module.parent / ref).is_file(), ref


def test_social_image_exists(index):
    image = index.meta["og:image"]
    assert image.startswith(OG_BASE)
    assert (SITE / image.removeprefix(OG_BASE)).is_file()


@pytest.mark.parametrize("path", PAGES, ids=lambda path: path.name)
def test_at_most_one_em_dash(path):
    source = path.read_text(encoding="utf-8")
    assert source.count("\N{EM DASH}") + source.count("&mdash;") <= 1


def test_site_is_not_shipped_with_the_bot():
    deploy = tomllib.loads((SITE.parent / "deploy.toml").read_text(encoding="utf-8"))
    assert "site/" in deploy["deploy"]["exclude"]
