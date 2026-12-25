"""Numbers at the edge of what the database can hold, and what one server's bad
data may do to the others."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from tendies import config, gameday, money, tick, valuation
from tendies.config import MAX_COMPANY_SHARES, MAX_DAILY_WAGE, MAX_ROUND_EQUITY_PCT
from tendies.errors import BadInput
from tendies.models import (
    Employment, EquityGrant, FundingRound, Holding, ServerState, Transaction, User,
)
from tendies.scheduler import TickScheduler
from tendies.services import companies, economy, employment, home, investment, trading


OWNER, WORKER, MATE, INVESTOR = 1, 2, 3, 4


async def _found(w, ticker="MOON"):
    await w.make_rich(OWNER, 5_000_000)
    return (await companies.found_company(
        w.session, w.state, OWNER, ticker, "Moon", "tech"
    )).company


async def _grow(w, company, shares):
    company.total_shares = shares
    (await w.session.get(Holding, (company.id, OWNER))).shares = shares
    await w.session.flush()


async def _hire(w, job, user_id):
    await employment.apply_to_job(w.session, w.state, user_id, job.id)
    wanted = await companies.pending_application_id(w.session, job.id, user_id)
    return await companies.hire(w.session, w.state, OWNER, "MOON", wanted)


async def _held(w, company):
    return await w.session.scalar(
        select(func.sum(Holding.shares)).where(Holding.company_id == company.id)
    )


def _record_income(w, user_id):
    w.session.add(Transaction(
        guild_id=w.state.guild_id, user_id=user_id, type="wage", amount=10_000_000,
        game_day=w.state.game_day,
    ))


# --------------------------------------------------------------------------
# Shares
# --------------------------------------------------------------------------

@pytest.mark.parametrize("pct", [90.0001, 99.9999999999891, 100, 0, -1, float("nan")])
async def test_a_round_cannot_sell_nearly_everything(world, pct):
    await _found(world)
    with pytest.raises(BadInput, match=f"at most {MAX_ROUND_EQUITY_PCT}%"):
        await investment.open_round(world.session, world.state, OWNER, "MOON", 1, pct)
    await investment.open_round(
        world.session, world.state, OWNER, "MOON", 1, MAX_ROUND_EQUITY_PCT
    )


async def test_share_limit_counts_unvested_grants_everywhere(world):
    w = world
    company = await _found(w)
    await _grow(w, company, MAX_COMPANY_SHARES - 1_000)

    async def post(shares):
        return await companies.post_job(
            w.session, w.state, OWNER, "MOON", "Hand", "", 10, shares, 5
        )

    with pytest.raises(BadInput, match="most a company can have"):
        await post(1_001)
    job = await post(600)
    await _hire(w, job, WORKER)
    with pytest.raises(BadInput, match="most a company can have"):
        await _hire(w, job, MATE)  # same posting, second person
    with pytest.raises(BadInput, match="most a company can have"):
        await post(401)
    with pytest.raises(BadInput, match="most a company can have"):
        await investment.open_round(w.session, w.state, OWNER, "MOON", 10, 1)

    # A round from before the limit is stopped when someone puts money in.
    w.session.add(FundingRound(
        company_id=company.id, amount=10, equity_pct=50, total_new_shares=401,
        amount_raised=0, shares_minted=0, status="open",
    ))
    await w.make_rich(INVESTOR, 1_000)
    _record_income(w, INVESTOR)
    with pytest.raises(BadInput, match="most a company can have"):
        await investment.invest(w.session, w.state, INVESTOR, "MOON", 10)
    for _ in range(5):
        await tick.run_tick(w.session, w.state)
    assert company.total_shares == MAX_COMPANY_SHARES - 400 == await _held(w, company)


@pytest.mark.parametrize("start", [money.MAX_INT64 - 5, MAX_COMPANY_SHARES - 5])
async def test_a_close_survives_grants_that_no_longer_fit(world, start):
    """Rows written before the limits existed."""
    w = world
    company = await _found(w)
    job = await companies.post_job(w.session, w.state, OWNER, "MOON", "Hand", "", 10, 100_000, 5)
    await _hire(w, job, WORKER)
    await _hire(w, job, MATE)
    await _grow(w, company, start)
    for grant in await w.session.scalars(select(EquityGrant)):
        grant.total_shares = money.MAX_INT64
    for _ in range(6):
        await tick.run_tick(w.session, w.state)
        assert company.total_shares == await _held(w, company) <= max(start, MAX_COMPANY_SHARES)
    assert (await w.session.scalars(select(EquityGrant))).all() == []


# --------------------------------------------------------------------------
# Wages and flows
# --------------------------------------------------------------------------

async def test_wages_are_capped_when_posted_and_when_raised(world):
    w = world
    await _found(w)

    async def post(wage):
        return await companies.post_job(w.session, w.state, OWNER, "MOON", "Hand", "", wage, 0, 0)

    with pytest.raises(BadInput, match="most a job can pay"):
        await post(MAX_DAILY_WAGE + 1)
    await _hire(w, await post(MAX_DAILY_WAGE), WORKER)
    with pytest.raises(BadInput, match="most a job can pay"):
        await companies.promote(w.session, w.state, OWNER, WORKER, 1)


async def test_a_grant_cannot_vest_forever(world):
    await _found(world)
    with pytest.raises(BadInput, match="workdays to earn"):
        await companies.post_job(
            world.session, world.state, OWNER, "MOON", "Hand", "", 10, 10, 10**30
        )


async def test_everything_works_with_a_full_economy_and_absurd_old_wages(world):
    """All the money that can exist, moving daily, and payrolls whose sum is
    past 64 bits. Neither a close nor any screen may fail."""
    w = world
    await economy.apply_print(w.session, w.state, money.MAX_INT64 - config.STARTING_POOL)
    company = await _found(w)
    job = await companies.post_job(w.session, w.state, OWNER, "MOON", "Hand", "", 10, 0, 0)
    for user_id in (WORKER, MATE):
        await _hire(w, job, user_id)
    big = money.MAX_INT64 - 1
    for emp in await w.session.scalars(select(Employment)):
        emp.daily_wage = big
    moved = w.state.pool_balance - 1_000
    company.treasury += moved
    w.state.pool_balance -= moved
    supply = await money.money_supply(w.session, w.state.guild_id)
    assert supply == money.MAX_INT64

    for _ in range(4):  # past the bankruptcy grace, so that path runs too
        for user_id in (WORKER, MATE):
            if company.active:
                await employment.clock_in(w.session, w.state, user_id)
        report = await tick.run_tick(w.session, w.state)
        assert await money.money_supply(w.session, w.state.guild_id) == supply
        for user_id in (OWNER, WORKER, MATE):
            await home.player_home(w.session, w.state, user_id)
            await investment.require_accredited(w.session, w.state, WORKER)
        await economy.macro_stats(w.session, w.state)
        await valuation.leaderboard(w.session, w.state)
        assert set(await economy.paid_players(
            w.session, w.state.guild_id, report.game_day
        )) <= {WORKER, MATE}
        if company.active:  # pay it all in again: the same money flows twice
            for user_id in (WORKER, MATE):
                user = await w.session.get(User, (w.state.guild_id, user_id))
                company.treasury += user.wallet
                user.wallet = 0
    assert not company.active


# --------------------------------------------------------------------------
# One server's trouble stays its own
# --------------------------------------------------------------------------

async def _two_servers(db):
    monday = dt.date(2024, 1, 1)
    async with db.session() as session:
        for guild_id in (10, 20):
            await economy.ensure_bootstrapped(session, guild_id, monday)
    bot = SimpleNamespace(db=db, get_guild=lambda _id: None, settings=SimpleNamespace(
        calendar_timezone="UTC", accelerated_mode=False, tick_interval_seconds=60,
        command_prefix="$",
    ))
    return monday, TickScheduler(bot)


async def _days(db):
    async with db.session() as session:
        return dict((await session.execute(
            select(ServerState.guild_id, ServerState.game_day)
        )).all())


async def test_startup_continues_past_a_server_that_cannot_close(db, monkeypatch, caplog):
    monday, sched = await _two_servers(db)
    tuesday = monday + dt.timedelta(days=1)
    monkeypatch.setattr(gameday, "local_date", lambda name=None: tuesday)
    real = tick.run_tick

    async def broken(session, state, **kwargs):
        if state.guild_id == 10:
            raise OverflowError("bad row")
        return await real(session, state, **kwargs)

    monkeypatch.setattr(tick, "run_tick", broken)
    await sched.catch_up_all_guilds()
    assert await _days(db) == {10: monday, 20: tuesday}
    assert "Startup close failed for guild 10" in caplog.text

    monkeypatch.setattr(tick, "run_tick", real)  # the sweep picks it up later
    await sched.tick_all_guilds()
    assert await _days(db) == {10: tuesday, 20: tuesday}


async def test_startup_still_fails_on_a_database_that_cannot_be_written(tmp_path, monkeypatch):
    from sqlalchemy import text

    from tendies.db import Database

    db = Database(f"sqlite+aiosqlite:///{tmp_path}/t.db", pool_size=1, max_overflow=0)
    await db.create_all()
    monday, sched = await _two_servers(db)
    monkeypatch.setattr(gameday, "local_date", lambda name=None: monday + dt.timedelta(days=1))
    async with db.engine.connect() as conn:
        await conn.execute(text("PRAGMA query_only=ON"))
    with pytest.raises(OperationalError, match="readonly"):
        await sched.catch_up_all_guilds()
    await db.dispose()


async def test_the_startup_check_really_writes_to_disk(tmp_path):
    from tendies.db import Database

    db = Database(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    await db.create_all()
    _, sched = await _two_servers(db)
    wal = tmp_path / "t.db-wal"
    before = wal.stat().st_size
    await sched._require_working_database(10)
    assert wal.stat().st_size > before
    await db.dispose()


_FULL_DISK = """
import asyncio, datetime as dt, resource, signal, sys
from types import SimpleNamespace
from tendies.db import Database
from tendies.scheduler import TickScheduler
from tendies.services import economy

async def main():
    db = Database(f"sqlite+aiosqlite:///{sys.argv[1]}")
    await db.create_all()
    async with db.session() as session:
        await economy.ensure_bootstrapped(session, 10, dt.date.today() - dt.timedelta(days=5))
    sched = TickScheduler(SimpleNamespace(db=db, settings=SimpleNamespace(
        calendar_timezone=None, accelerated_mode=False)))
    await sched._require_working_database(10)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))
    for check in (sched._require_working_database(10), sched.catch_up_all_guilds()):
        try:
            await check
            print("passed")
        except Exception as error:
            print(type(error).__name__)

asyncio.run(main())
"""


def test_startup_aborts_when_the_disk_is_full(tmp_path):
    """Runs apart because the file size limit covers the whole process. ``-B``
    keeps Python from leaving cut-off bytecode files behind under it."""
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-B", "-c", _FULL_DISK, str(tmp_path / "t.db")],
        capture_output=True, text=True, timeout=60,
    )
    assert done.stdout.split() == ["OperationalError", "OperationalError"], done.stderr


async def test_offer_contacts_table_appears_on_an_existing_database(db):
    from sqlalchemy import inspect

    from tendies.models import Base

    async with db.engine.begin() as conn:
        await conn.run_sync(
            lambda c: Base.metadata.drop_all(c, tables=[Base.metadata.tables["offer_contacts"]])
        )
    await db.create_all()
    async with db.engine.connect() as conn:
        assert "offer_contacts" in await conn.run_sync(lambda c: inspect(c).get_table_names())


async def test_a_lot_worth_more_than_64_bits_can_still_be_shown(world):
    w = world
    company = await _found(w)
    company.treasury = money.MAX_INT64
    w.session.add(Transaction(
        guild_id=w.state.guild_id, type="revenue", amount=money.MAX_INT64 // 2,
        company_id=company.id, game_day=w.state.game_day,
    ))
    lot = await trading.create_listing(w.session, w.state, OWNER, "MOON", 1_000_000, 1)
    assert lot.worth > money.MAX_INT64
