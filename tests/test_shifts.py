"""The daily shift: dealing, playing, tips, the best tip at the close, and the
rules every scenario in ``data/shifts.json`` has to meet."""

from __future__ import annotations

import copy
import json
import random
import re
from importlib import resources

import pytest
from sqlalchemy import func, select

from tendies import config, money
from tendies.config import STARTING_POOL
from tendies.errors import BadInput, GameError, NotAllowed, NotFound
from tendies.models import PlayerProfile, Shift, Transaction, User
from tendies.services import companies, employment, shifts

from conftest import bootstrap_world, first_state_job

PLAYER = 9101
OTHER = 9102
OWNER = 9103


class Rigged(random.Random):
    """Always rolls the outcome with the biggest (or smallest) tip."""

    def __init__(self, pick=max):
        super().__init__(1)
        self.pick = pick

    def choices(self, population, weights=None, **_):
        return [self.pick(population, key=lambda o: o.tip)]


async def _start(w, uid=PLAYER, title="Fry Cook"):
    _, job_id = await first_state_job(w, title)
    await employment.apply_to_job(w.session, w.state, uid, job_id)
    await employment.clock_in(w.session, w.state, uid)


async def _count(w, model) -> int:
    return await w.session.scalar(select(func.count()).select_from(model))


# ---------------------------------------------------------------------------
# Dealing
# ---------------------------------------------------------------------------

async def test_weekday_shift_needs_a_job_and_a_clock_in(world):
    w = world
    with pytest.raises(NotFound, match="/jobs"):
        await shifts.deal_shift(w.session, w.state, PLAYER)
    _, job_id = await first_state_job(w)
    await employment.apply_to_job(w.session, w.state, PLAYER, job_id)
    with pytest.raises(NotAllowed, match="/clockin"):
        await shifts.deal_shift(w.session, w.state, PLAYER)
    assert await _count(w, Shift) == 0


async def test_reopening_never_rerolls(world):
    w = world
    await _start(w)
    first = await shifts.deal_shift(w.session, w.state, PLAYER, rng=random.Random(0))
    assert first.weekend is False
    for seed in range(1, 15):
        again = await shifts.deal_shift(w.session, w.state, PLAYER, rng=random.Random(seed))
        assert again == first


async def test_state_scenarios_match_the_job_and_private_ones_the_industry(world):
    w = world
    await _start(w, title="Mail Carrier")
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    assert dealt.scenario_id in {s.id for s in shifts.CATALOG.jobs["Mail Carrier"]}

    # A private job is matched by industry even when it borrows a state title.
    await w.make_rich(OWNER, 100_000)
    await companies.found_company(w.session, w.state, OWNER, "TECH", "Tech Co", "tech")
    job = await companies.post_job(
        w.session, w.state, OWNER, "TECH", "Fry Cook", "", 1_000, 0, 0
    )
    await employment.apply_to_job(w.session, w.state, OTHER, job.id)
    apps = await companies.list_applicants(w.session, w.state, OWNER, "TECH")
    await companies.hire(w.session, w.state, OWNER, "TECH", apps[0].application_id)
    await employment.clock_in(w.session, w.state, OTHER)
    dealt = await shifts.deal_shift(w.session, w.state, OTHER)
    assert dealt.scenario_id in {s.id for s in shifts.CATALOG.industries["tech"]}


async def test_never_deals_the_same_scenario_twice_running(db):
    w = await bootstrap_world(db, weekday="saturday")
    rng = random.Random(4)
    last = None
    for _ in range(40):
        if w.state.weekday in ("saturday", "sunday"):
            dealt = await shifts.deal_shift(w.session, w.state, PLAYER, rng=rng)
            assert dealt.scenario_id != last
            last = dealt.scenario_id
        await w.tick(rng=rng)
    await w.session.close()


async def test_the_only_scenario_can_repeat(db, monkeypatch):
    w = await bootstrap_world(db, weekday="saturday")
    only = shifts.CATALOG.weekend[:1]
    monkeypatch.setattr(shifts, "CATALOG", shifts.Catalog(
        jobs=shifts.CATALOG.jobs, industries=shifts.CATALOG.industries,
        weekend=only, by_id=shifts.CATALOG.by_id,
    ))
    await shifts.deal_shift(w.session, w.state, PLAYER)
    await w.tick()
    assert (await shifts.deal_shift(w.session, w.state, PLAYER)).scenario_id == only[0].id
    await w.session.close()


async def test_a_scenario_dropped_by_a_release_is_dealt_again(world):
    w = world
    await _start(w)
    w.session.add(Shift(
        guild_id=w.guild_id, user_id=PLAYER, game_day=w.state.game_day,
        scenario_id="retired-long-ago",
    ))
    await w.session.flush()
    with pytest.raises(GameError, match="/play"):
        await shifts.play_shift(w.session, w.state, PLAYER, "retired-long-ago", 0)
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    await shifts.play_shift(w.session, w.state, PLAYER, dealt.scenario_id, 0)


# ---------------------------------------------------------------------------
# Playing
# ---------------------------------------------------------------------------

async def test_tip_is_taxed_like_a_bonus_and_is_not_income(world):
    w = world
    await _start(w)
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    pool = w.state.pool_balance
    result = await shifts.play_shift(
        w.session, w.state, PLAYER, dealt.scenario_id, 1, rng=Rigged()
    )
    scenario = shifts.CATALOG.by_id[dealt.scenario_id]
    best = max(scenario.choices[1].outcomes, key=lambda o: o.tip)
    assert (result.tip_gross, result.text) == (best.tip, best.text)
    assert (result.prompt, result.choice_label) == (dealt.text, dealt.choices[1])
    assert result.tip_tax == money.tax_amount(best.tip, w.state.tax_rate) > 0

    net = result.tip_gross - result.tip_tax
    assert await w.wallet(PLAYER) == net
    assert w.state.pool_balance == pool - net
    await w.assert_supply(STARTING_POOL)
    tip = (await w.session.scalars(
        select(Transaction).where(Transaction.type == "tip")
    )).one()
    assert (tip.user_id, tip.amount, tip.src) == (PLAYER, best.tip, "pool")
    assert await money.trailing_income(
        w.session, w.guild_id, PLAYER, w.state.game_day, 30
    ) == 0


async def test_a_shift_pays_once_even_after_changing_jobs(world):
    w = world
    await _start(w)
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    await shifts.play_shift(w.session, w.state, PLAYER, dealt.scenario_id, 0, rng=Rigged())
    paid = await w.wallet(PLAYER)
    with pytest.raises(GameError, match="already worked"):
        await shifts.play_shift(w.session, w.state, PLAYER, dealt.scenario_id, 1)

    await employment.clock_out(w.session, w.state, PLAYER)
    await employment.quit_job(w.session, w.state, PLAYER)
    await _start(w, title="Mail Carrier")
    with pytest.raises(GameError, match="already worked"):
        await shifts.deal_shift(w.session, w.state, PLAYER)
    assert await w.wallet(PLAYER) == paid


async def test_an_unplayed_shift_follows_the_player_to_a_new_job(world):
    w = world
    await _start(w)
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    await employment.clock_out(w.session, w.state, PLAYER)
    with pytest.raises(NotAllowed):
        await shifts.play_shift(w.session, w.state, PLAYER, dealt.scenario_id, 0)
    await employment.quit_job(w.session, w.state, PLAYER)
    await _start(w, title="Mail Carrier")
    assert await shifts.deal_shift(w.session, w.state, PLAYER) == dealt


async def test_stale_buttons_and_bad_choices_do_nothing(world):
    w = world
    await _start(w)
    old = await shifts.deal_shift(w.session, w.state, PLAYER)
    for choice in (-1, len(old.choices), True, "0"):
        with pytest.raises(BadInput):
            await shifts.play_shift(w.session, w.state, PLAYER, old.scenario_id, choice)
    await w.tick()
    await employment.clock_in(w.session, w.state, PLAYER)
    with pytest.raises(GameError, match="over"):  # nothing dealt yet today
        await shifts.play_shift(w.session, w.state, PLAYER, old.scenario_id, 0)
    new = await shifts.deal_shift(w.session, w.state, PLAYER)
    with pytest.raises(GameError, match="over"):
        await shifts.play_shift(w.session, w.state, PLAYER, old.scenario_id, 0)
    await shifts.play_shift(w.session, w.state, PLAYER, new.scenario_id, 0)


async def test_an_empty_pool_pays_nothing_but_the_shift_counts(world):
    w = world
    await _start(w)
    await w.make_rich(OTHER, w.state.pool_balance)
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    result = await shifts.play_shift(
        w.session, w.state, PLAYER, dealt.scenario_id, 0, rng=Rigged()
    )
    assert (result.tip_gross, result.tip_tax) == (0, 0)
    assert w.state.pool_balance == 0
    await w.assert_supply(STARTING_POOL)
    with pytest.raises(GameError, match="already worked"):
        await shifts.deal_shift(w.session, w.state, PLAYER)


async def test_weekend_gig_is_open_to_anyone_and_leaves_attendance_alone(db):
    w = await bootstrap_world(db, weekday="friday")
    await _start(w)
    await w.tick()
    for uid in (PLAYER, OTHER):  # OTHER has no job at all
        dealt = await shifts.deal_shift(w.session, w.state, uid)
        assert dealt.weekend and dealt.scenario_id in {s.id for s in shifts.CATALOG.weekend}
        result = await shifts.play_shift(
            w.session, w.state, uid, dealt.scenario_id, 0, rng=Rigged()
        )
        assert result.weekend and result.tip_gross > 0
        with pytest.raises(GameError, match="tomorrow"):
            await shifts.deal_shift(w.session, w.state, uid)
    profile = await w.session.get(PlayerProfile, (w.guild_id, PLAYER))
    assert profile.clockin_streak == 1
    assert await w.session.get(PlayerProfile, (w.guild_id, OTHER)) is None
    assert not (await employment.get_employment(w.session, w.guild_id, PLAYER)).clocked_in
    await w.tick()  # Sunday has its own gig
    await shifts.deal_shift(w.session, w.state, OTHER)
    await w.assert_supply(STARTING_POOL)
    await w.session.close()


async def test_guilds_do_not_share_shifts(db):
    a = await bootstrap_world(db, guild_id=1, weekday="saturday")
    dealt = await shifts.deal_shift(a.session, a.state, PLAYER)
    await shifts.play_shift(a.session, a.state, PLAYER, dealt.scenario_id, 0, rng=Rigged())
    await a.session.commit()
    await a.session.close()

    b = await bootstrap_world(db, guild_id=2, weekday="saturday")
    with pytest.raises(GameError, match="over"):
        await shifts.play_shift(b.session, b.state, PLAYER, dealt.scenario_id, 0)
    await shifts.deal_shift(b.session, b.state, PLAYER)
    assert await b.session.get(User, (2, PLAYER)) is None
    assert (await b.tick()).best_tip is None
    await b.session.close()


# ---------------------------------------------------------------------------
# The close
# ---------------------------------------------------------------------------

async def test_close_names_the_best_tip_and_counts_paid_workers(world):
    w = world
    for uid, pick in ((PLAYER, min), (OTHER, max)):
        await _start(w, uid)
        dealt = await shifts.deal_shift(w.session, w.state, uid)
        result = await shifts.play_shift(
            w.session, w.state, uid, dealt.scenario_id, 1, rng=Rigged(pick)
        )
    report = await w.tick()
    assert report.best_tip == shifts.BestTip(
        user_id=OTHER, tip_gross=result.tip_gross,
        prompt=result.prompt, choice_label=result.choice_label,
    )
    assert report.paid_workers == 2
    report = await w.tick()  # nobody worked the next day
    assert report.best_tip is None and report.paid_workers == 0


async def test_best_tip_ties_go_to_the_lowest_id_and_zero_never_wins(world):
    w = world
    scenario = shifts.CATALOG.weekend[0]
    day = w.state.game_day
    for uid, tip in ((30, 2_000), (10, 2_000), (20, 900)):
        w.session.add(Shift(
            guild_id=w.guild_id, user_id=uid, game_day=day,
            scenario_id=scenario.id, choice=0, tip_gross=tip,
        ))
    w.session.add(Shift(  # a bigger tip in another server
        guild_id=w.guild_id + 1, user_id=1, game_day=day,
        scenario_id=scenario.id, choice=0, tip_gross=5_000,
    ))
    assert (await shifts.best_tip(w.session, w.guild_id, day)).user_id == 10
    await w.tick()
    w.session.add(Shift(
        guild_id=w.guild_id, user_id=10, game_day=w.state.game_day,
        scenario_id=scenario.id, choice=0, tip_gross=0,
    ))
    assert (await w.tick()).best_tip is None


async def test_weekend_close_reports_the_best_gig(db):
    w = await bootstrap_world(db, weekday="saturday")
    dealt = await shifts.deal_shift(w.session, w.state, PLAYER)
    await shifts.play_shift(w.session, w.state, PLAYER, dealt.scenario_id, 0, rng=Rigged())
    report = await w.tick()
    assert report.closed and report.best_tip.user_id == PLAYER
    await w.session.close()


# ---------------------------------------------------------------------------
# The data file
# ---------------------------------------------------------------------------

ALL = list(shifts.CATALOG.by_id.values())


def _average(choice) -> float:
    return sum(o.weight * o.tip for o in choice.outcomes) / sum(o.weight for o in choice.outcomes)


def _spread(choice) -> float:
    mean = _average(choice)
    total = sum(o.weight for o in choice.outcomes)
    return (sum(o.weight * (o.tip - mean) ** 2 for o in choice.outcomes) / total) ** 0.5


def test_there_are_enough_scenarios():
    assert all(len(pool) >= 4 for pool in shifts.CATALOG.jobs.values())
    assert all(len(pool) >= 2 for pool in shifts.CATALOG.industries.values())
    assert len(shifts.CATALOG.weekend) >= 8


@pytest.mark.parametrize("scenario", ALL, ids=lambda s: s.id)
def test_scenario_is_balanced(scenario):
    low, high = config.SHIFT_TIP_AVERAGE
    averages = [_average(c) for c in scenario.choices]
    assert all(low <= a <= high for a in averages), averages
    assert max(averages) - min(averages) <= 300, "one choice is plainly better"
    assert all(0 <= o.tip <= config.MAX_SHIFT_TIP for c in scenario.choices for o in c.outcomes)
    spreads = [_spread(c) for c in scenario.choices]
    assert max(spreads) >= 1.5 * min(spreads), "every choice carries the same risk"


@pytest.mark.parametrize("scenario", ALL, ids=lambda s: s.id)
def test_scenario_text_is_clean(scenario):
    texts = [scenario.prompt]
    for c in scenario.choices:
        texts += [c.label, *(o.text for o in c.outcomes)]
    assert len(set(texts)) == len(texts)
    for text in texts:
        assert not re.search(r"[—–!*_`@]|  ", text), text
        assert text == text.strip()


def test_validation_rejects_a_bad_file():
    raw = json.loads(
        resources.files("tendies").joinpath("data", "shifts.json").read_text("utf-8")
    )

    def broken(change):
        data = copy.deepcopy(raw)
        change(data)
        with pytest.raises(ValueError):
            shifts.parse_catalog(data)

    first = lambda d: d["weekend"][0]  # noqa: E731
    outcome = lambda d: first(d)["choices"][0]["outcomes"][0]  # noqa: E731
    broken(lambda d: d.pop("weekend"))
    broken(lambda d: d.update(weekend=[]))
    broken(lambda d: d["jobs"].pop("Fry Cook"))
    broken(lambda d: d["industries"].update(crypto=d["weekend"]))
    broken(lambda d: d["weekend"].append(first(d)))
    broken(lambda d: first(d).update(prompt="x" * 221))
    broken(lambda d: first(d)["choices"].pop() and first(d)["choices"].pop())
    broken(lambda d: first(d)["choices"][0].update(label="x" * 41))
    broken(lambda d: outcome(d).update(text=""))
    broken(lambda d: outcome(d).update(weight=0))
    broken(lambda d: outcome(d).update(tip=config.MAX_SHIFT_TIP + 1))
    broken(lambda d: outcome(d).update(tip=12.5))
