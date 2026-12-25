"""The post about a closed day: what it says, and that every settled day is
announced once, whoever settled it."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from sqlalchemy import select

from tendies import gameday
from tendies.models import PlayerProfile, ServerState
from tendies.scheduler import REMINDERS_PER_MESSAGE, render_tick_report
from tendies.services.shifts import BestTip
from tendies.tick import CompanyTickResult, TickReport
from tendies.valuation import LeaderboardEntry

from ui_harness import GUILD_ID, Message, UiHarness

WORKER = 80


@pytest.fixture
async def ui(monkeypatch):
    h = await UiHarness.create(monkeypatch)
    async with h.db.session() as session:
        h.today = (await session.get(ServerState, GUILD_ID)).game_day
    monkeypatch.setattr(gameday, "local_date", lambda name=None: h.today)
    h.calendar = True
    await h.restart()
    yield h
    await h.close()


async def go_to_work(ui):
    jobs = (await ui.slash(WORKER, "jobs")).private
    card = (await ui.choose(WORKER, jobs, "Pick a job", "Fry Cook")).private
    return (await ui.tap(WORKER, card, "Clock in")).private


def posts(ui) -> list[Message]:
    return [Message(m) for m in ui.discord.messages.values()
            if m["embeds"] and " is over" in (m["embeds"][0].get("title") or "")]


async def test_a_command_just_after_midnight_announces_the_day_once(ui):
    card = await go_to_work(ui)
    ui.today += dt.timedelta(days=1)
    seen = await ui.tap(WORKER, card, "Wallet")  # beats the scheduler to it
    assert "2,550 nug" in seen.private.text
    await ui.bot.scheduler.tick_all_guilds()
    await ui.slash(81, "play")
    await ui.settle()
    (post,) = posts(ui)
    assert "Monday is over" in post.text and f"<@{WORKER}> got paid **3,000 nug**" in post.text
    assert post.buttons == ["Play"] and not post.pings
    assert "Clock in" in (await ui.tap(WORKER, post, "Play")).private.buttons


async def test_the_scheduler_and_a_player_racing_announce_once(ui):
    card = await go_to_work(ui)
    ui.today += dt.timedelta(days=1)
    sweeps = [asyncio.create_task(ui.bot.scheduler.tick_all_guilds()) for _ in range(2)]
    await ui.tap(WORKER, card, "Wallet")
    await asyncio.gather(*sweeps)
    await ui.settle()
    assert len(posts(ui)) == 1


async def test_a_blocked_or_slow_post_never_reaches_the_player(ui, monkeypatch):
    card = await go_to_work(ui)
    ui.today += dt.timedelta(days=1)
    release = asyncio.Event()
    started = []

    async def stuck(guild_id, report):
        started.append(report.game_day)
        await release.wait()
        raise RuntimeError("discord fell over")

    monkeypatch.setattr(ui.bot.scheduler, "announce", stuck)
    reports = await ui.bot.scheduler.synchronize_guild(GUILD_ID)  # returns regardless
    assert len(reports) == 1
    release.set()
    seen = await ui.tap(WORKER, card, "Wallet")
    assert "2,550 nug" in seen.private.text and len(started) == 1


async def test_a_long_outage_posts_only_the_last_day_with_activity(ui):
    await go_to_work(ui)
    ui.today += dt.timedelta(days=9)
    await ui.restart()
    await ui.bot.scheduler.catch_up_all_guilds()
    await ui.settle()
    assert ["Monday is over" in p.text for p in posts(ui)] == [True]


async def test_startup_waits_for_discord_before_posting(ui):
    await go_to_work(ui)
    ui.today += dt.timedelta(days=1)
    await ui.restart()
    ui.bot._ready.clear()
    await ui.bot.scheduler.catch_up_all_guilds()
    await asyncio.sleep(0.05)
    assert not posts(ui)
    ui.bot._ready.set()
    await ui.settle()
    assert len(posts(ui)) == 1


async def test_shutdown_does_not_hang_on_an_unsent_post(ui):
    await go_to_work(ui)
    ui.today += dt.timedelta(days=1)
    ui.bot._ready.clear()
    await ui.bot.scheduler.synchronize_guild(GUILD_ID)
    await asyncio.wait_for(ui.bot.scheduler.finish_announcements(timeout=0.05), 2)
    assert not posts(ui) and not ui.bot.scheduler._announcements
    ui.bot._ready.set()


async def test_quiet_days_and_weekend_gigs_are_not_news(ui):
    await ui.slash(WORKER, "play")
    ui.today += dt.timedelta(days=5)  # Saturday
    card = (await ui.slash(WORKER, "play")).private
    if "Take the side gig" in card.buttons:
        card = (await ui.tap(WORKER, card, "Take the side gig")).private
        await ui.tap(WORKER, card, card.buttons[0])
    ui.today += dt.timedelta(days=2)
    await ui.slash(WORKER, "play")
    await ui.settle()
    assert posts(ui) == []


async def test_friday_shows_the_top_three(monkeypatch):
    ui = await UiHarness.create(monkeypatch, weekday="friday")
    try:
        async with ui.db.session() as session:
            today = (await session.get(ServerState, GUILD_ID)).game_day
        monkeypatch.setattr(gameday, "local_date", lambda name=None: today)
        ui.calendar = True
        await ui.restart()
        for user_id in range(90, 95):
            await ui.fund_wallet(user_id, user_id * 1000)
        await go_to_work(ui)
        monkeypatch.setattr(gameday, "local_date", lambda name=None: today + dt.timedelta(days=1))
        await ui.slash(WORKER, "play")
        await ui.settle()
        (post,) = posts(ui)
        ranks = post.text.split("Richest this week\n")[1].splitlines()[:4]
        assert [r[:7] for r in ranks[:3]] == ["1. <@94", "2. <@93", "3. <@92"]
        assert "<@91>" not in post.text
    finally:
        await ui.close()


def report(**kwargs) -> TickReport:
    return TickReport(GUILD_ID, dt.date(2024, 1, 5), "friday", True, **kwargs)


def company(ticker, **kwargs) -> CompanyTickResult:
    return CompanyTickResult(**({
        "company_id": 1, "ticker": ticker, "name": ticker, "industry": "tech", "sentiment": 1.0,
        "workers": 2, "tentative_revenue": 10, "realized_revenue": 10, "payroll_due": 0,
        "payroll_paid": 0, "tax_withheld": 0, "insolvent": False, "bankrupted": False,
    } | kwargs))


def test_the_post_leads_with_people():
    post = render_tick_report(
        report(best_tip=BestTip(5, 6000, "A goose walks in.", "Serve it"), total_payroll=9000,
               companies=[company("BUSY"), company("IDLE", workers=0)], bankruptcies=["GONE"]),
        paid=[1, 2, 3, 4, 5, 6, 7],
    )
    assert post.description.startswith("**Employee of the day: <@5>**")
    assert "6,000 nug tip" in post.description and "before tax" in post.description
    assert "<@5> and 2 others got paid **9,000 nug** between them" in post.description
    assert [f.name.split()[-1] for f in post.fields] == ["Companies", "Bankrupt"]
    assert "BUSY" in post.fields[0].value and "IDLE" not in post.fields[0].value
    assert "GONE" in post.fields[1].value


def test_the_post_fits_at_the_largest_sizes():
    big = 9_223_372_036_854_775_807
    post = render_tick_report(
        report(
            best_tip=BestTip(big, 6000, "x" * 300, "y" * 80), total_payroll=big,
            companies=[company("WWWW", realized_revenue=big, insolvent=True)] * 40,
            bankruptcies=["WWWW"] * 100, todays_events=["*" * 500] * 10, recession_ratio=0.1,
            state_crisis=True,
        ),
        paid=[big] * 500, leaders=[LeaderboardEntry(1, big, big, [])] * 3,
    )
    assert len(post) <= 6000 and len(post.description) <= 4096
    assert all(0 < len(f.value) <= 1024 for f in post.fields)


async def test_reminders_split_and_carry_a_button(ui, monkeypatch):
    big = 10**18
    people = [big + i for i in range(130)]
    async with ui.db.session() as session:
        session.add_all([
            PlayerProfile(guild_id=GUILD_ID, user_id=u, reminder_opt_in=True) for u in people
        ])
    before = set(ui.discord.messages)
    await ui.bot.scheduler._ping_forgetful(GUILD_ID, people)
    sent = [Message(m) for i, m in ui.discord.messages.items() if i not in before]
    assert len(sent) == 3 and [len(m.pings) for m in sent] == [
        REMINDERS_PER_MESSAGE, REMINDERS_PER_MESSAGE, 30]
    assert sorted(p for m in sent for p in m.pings) == people
    assert all(m.buttons == ["Clock in"] for m in sent)

    # The button clocks in whoever taps it.
    jobs = (await ui.slash(WORKER, "jobs")).private
    await ui.choose(WORKER, jobs, "Pick a job", "Fry Cook")
    assert "You're clocked in" in (await ui.tap(WORKER, sent[0], "Clock in")).private.text


async def test_one_failed_reminder_does_not_stop_the_rest(ui):
    real, calls = ui.discord.send_message, []

    async def flaky(channel_id, *, params):
        calls.append(channel_id)
        if len(calls) == 1:
            raise RuntimeError("discord fell over")
        return await real(channel_id, params=params)

    ui.discord.send_message = flaky
    before = len(ui.discord.messages)
    await ui.bot.scheduler._ping_forgetful(GUILD_ID, list(range(1000, 1000 + 80)))
    assert len(calls) == 2 and len(ui.discord.messages) == before + 1


async def test_state_is_shared_with_the_day(ui):
    """The paid list comes from the ledger, so it matches what was really paid."""
    from tendies.services import economy

    await go_to_work(ui)
    async with ui.db.session() as session:
        day = (await session.execute(select(ServerState))).scalars().one().game_day
        assert await economy.paid_players(session, GUILD_ID, day) == []
    ui.today += dt.timedelta(days=1)
    await ui.slash(81, "play")
    async with ui.db.session() as session:
        assert await economy.paid_players(session, GUILD_ID, day) == [WORKER]
