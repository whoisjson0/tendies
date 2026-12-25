"""The home view: what it reports, and which next step it suggests."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from tendies import config, money
from tendies.models import Base, Company, PlayerProfile
from tendies.services import acquisitions, companies, employment, shifts
from tendies.services.home import Goal, HomeJob, player_home

from conftest import bootstrap_world, first_state_job

PLAYER = 9201
OWNER = 9202
RIVAL = 9203


async def _home(w, uid=PLAYER):
    return await player_home(w.session, w.state, uid)


async def _work(w, uid=PLAYER, title="Fry Cook"):
    _, job_id = await first_state_job(w, title)
    await employment.apply_to_job(w.session, w.state, uid, job_id)


async def _play(w, uid=PLAYER):
    dealt = await shifts.deal_shift(w.session, w.state, uid)
    return await shifts.play_shift(w.session, w.state, uid, dealt.scenario_id, 0)


async def _found(w, uid=OWNER, ticker="ACME"):
    await w.make_rich(uid, 1_000_000)
    return (await companies.found_company(
        w.session, w.state, uid, ticker, f"{ticker} Co", "tech"
    )).company


async def _post(w, uid=OWNER, ticker="ACME", wage=1_000):
    return await companies.post_job(w.session, w.state, uid, ticker, "Hand", "", wage, 0, 0)


async def test_a_new_player_is_walked_through_the_first_day(world):
    w = world
    view = await _home(w)
    assert view.next_action == "find_job"
    assert (view.wallet, view.net_worth, view.streak, view.owned) == (0, 0, 0, ())
    assert view.job is None and view.shift_result_tip is None
    assert view.next_bonus == config.STREAK_MILESTONES[0]
    assert view.goal == Goal("Start a company", 0, 50_000)

    await _work(w)
    view = await _home(w)
    assert view.next_action == "clock_in" and not view.shift_ready
    assert view.job == HomeJob("Fry Cook", "McNuggie's", "MCNU", 3_000, True)

    await employment.clock_in(w.session, w.state, PLAYER)
    view = await _home(w)
    assert view.next_action == "work_shift"
    assert view.clocked_in and view.shift_ready and view.streak == 1
    assert view.next_bonus == (2, 5_000)

    result = await _play(w)
    view = await _home(w)
    assert view.next_action == "done"
    assert not view.shift_ready
    assert view.shift_result_tip == result.tip_gross
    assert view.wallet == view.goal.current == result.tip_gross - result.tip_tax


async def test_looking_creates_no_rows(world):
    w = world

    async def rows():
        return {
            t.name: await w.session.scalar(select(func.count()).select_from(t))
            for t in Base.metadata.sorted_tables
        }

    before = await rows()
    await _home(w)
    await _work(w)
    before["applications"] += 1
    before["employment"] += 1
    await _home(w)
    assert await rows() == before


async def test_weekend_offers_a_gig_after_a_job(db):
    w = await bootstrap_world(db, weekday="saturday")
    view = await _home(w)
    assert view.weekend and view.shift_ready
    assert view.next_action == "find_job"
    await _work(w)
    assert (await _home(w)).next_action == "weekend_gig"  # never clock_in
    await _play(w)
    assert (await _home(w)).next_action == "done"
    await w.session.close()


async def test_streak_shows_zero_once_broken_and_survives_a_weekend(db):
    w = await bootstrap_world(db, weekday="thursday")
    await _work(w)
    for _ in range(2):
        await employment.clock_in(w.session, w.state, PLAYER)
        await w.tick()
    for _ in range(3):  # Saturday, Sunday, Monday before clocking in
        view = await _home(w)
        assert view.streak == 2 and view.next_bonus == (1, 5_000)
        await w.tick()
    view = await _home(w)  # Tuesday, Monday was missed
    assert view.streak == 0 and view.next_bonus == (3, 5_000)
    profile = await w.session.get(PlayerProfile, (w.guild_id, PLAYER))
    assert profile.clockin_streak == 2  # only the view says 0
    await w.session.close()


async def test_next_bonus_skips_claimed_milestones(world):
    w = world
    profile = await employment.get_or_create_profile(w.session, w.guild_id, PLAYER)
    profile.clockin_streak, profile.last_clockin_day = 12, w.state.game_day
    profile.milestone_claimed = 10
    assert (await _home(w)).next_bonus == (8, 75_000)
    profile.milestone_claimed = 60
    assert (await _home(w)).next_bonus is None
    # Reached but unpaid because the pool was short: due at the next clock-in.
    profile.milestone_claimed = 5
    assert (await _home(w)).next_bonus == (1, 25_000)


async def test_found_company_when_affordable(world):
    w = world
    await _work(w)
    await employment.clock_in(w.session, w.state, PLAYER)
    await _play(w)
    await w.make_rich(PLAYER, 60_000)
    view = await _home(w)
    assert view.next_action == "found_company"
    assert view.goal == Goal("Start a company", 50_000, 50_000)


async def test_owner_flow(world):
    w = world
    company = await _found(w)
    view = await _home(w, OWNER)
    assert view.next_action == "post_job"  # not find_job
    assert view.goal == Goal("Start another company", 200_000, 200_000)

    job = await _post(w)
    assert (await _home(w, OWNER)).next_action == "done"

    await employment.apply_to_job(w.session, w.state, PLAYER, job.id)
    view = await _home(w, OWNER)
    assert view.next_action == "review_applicants"
    assert (view.owned[0].open_jobs, view.owned[0].pending_applicants) == (1, 1)

    await _found(w, RIVAL, "RIVL")
    rival = await w.session.scalar(select(Company).where(Company.ticker == "RIVL"))
    rival.treasury, w.state.pool_balance = 10_000, w.state.pool_balance - 10_000
    await acquisitions.offer(w.session, w.state, RIVAL, "RIVL", "ACME", 5_000)
    view = await _home(w, OWNER)
    assert view.next_action == "answer_offer" and view.owned[0].pending_offers == 1

    apps = await companies.list_applicants(w.session, w.state, OWNER, "ACME")
    await companies.hire(w.session, w.state, OWNER, "ACME", apps[0].application_id)
    await employment.clock_in(w.session, w.state, PLAYER)
    owned = (await _home(w, OWNER)).owned[0]
    assert (owned.workers_in, owned.workers_total, owned.pending_applicants) == (1, 1, 0)
    assert (owned.ticker, owned.treasury) == (company.ticker, company.treasury)


async def test_offers_wait_for_monday(db):
    w = await bootstrap_world(db, weekday="saturday")
    await _found(w)
    rival = await _found(w, RIVAL, "RIVL")
    rival.treasury, w.state.pool_balance = 10_000, w.state.pool_balance - 10_000
    await acquisitions.offer(w.session, w.state, RIVAL, "RIVL", "ACME", 5_000)
    view = await _home(w, OWNER)
    assert view.owned[0].pending_offers == 1 and view.next_action == "weekend_gig"
    await w.tick()
    await w.tick()
    assert (await _home(w, OWNER)).next_action == "answer_offer"
    await w.session.close()


async def test_applicants_stop_mattering_once_hired_elsewhere_or_passed_on(world):
    w = world
    await _found(w)
    job = await _post(w)
    for uid in (PLAYER, RIVAL):
        await employment.apply_to_job(w.session, w.state, uid, job.id)
    await _work(w, OWNER)
    assert (await _home(w, OWNER)).next_action == "clock_in"  # their own day first
    await employment.clock_in(w.session, w.state, OWNER)
    assert (await _home(w, OWNER)).next_action == "work_shift"
    await _play(w, OWNER)
    assert (await _home(w, OWNER)).next_action == "review_applicants"
    await _work(w, PLAYER)
    assert (await _home(w, OWNER)).next_action == "review_applicants"  # RIVAL waits
    rival = await companies.pending_application_id(w.session, job.id, RIVAL)
    await companies.pass_on(w.session, w.state, OWNER, rival)
    view = await _home(w, OWNER)
    assert view.next_action == "done"
    assert view.owned[0].pending_applicants == 1  # PLAYER's is still on the list


async def test_goal_puts_a_failing_company_first(world):
    w = world
    company = await _found(w)
    job = await _post(w, wage=20_000)
    await employment.apply_to_job(w.session, w.state, PLAYER, job.id)
    apps = await companies.list_applicants(w.session, w.state, OWNER, "ACME")
    await companies.hire(w.session, w.state, OWNER, "ACME", apps[0].application_id)
    await employment.clock_in(w.session, w.state, PLAYER)
    await w.tick()  # earns 12,000, owes 20,000
    view = await _home(w, OWNER)
    assert view.owned[0].insolvent_days == 1
    assert view.goal == Goal("Cover a day's wages at ACME", company.treasury, 20_000)


async def test_wallet_is_nominal_and_net_worth_is_real(world):
    w = world
    await w.make_rich(PLAYER, 10_000)
    await money.print_money(w.session, w.state, config.STARTING_POOL, w.state.game_day)
    view = await _home(w)
    assert view.wallet == 10_000
    assert view.net_worth == pytest.approx(5_000)


async def test_guilds_are_separate(db):
    a = await bootstrap_world(db, guild_id=1)
    await _found(a, PLAYER)
    await _work(a)
    await employment.clock_in(a.session, a.state, PLAYER)
    await _play(a)
    await a.session.commit()
    await a.session.close()
    b = await bootstrap_world(db, guild_id=2)
    view = await _home(b)
    assert (view.wallet, view.job, view.owned, view.streak) == (0, None, (), 0)
    assert view.shift_result_tip is None and view.next_action == "find_job"
    await b.session.close()
