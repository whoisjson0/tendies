"""A stranger's first minute, with taps only: the bot joins, they get a job,
clock in, work the shift and see the tip."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from tendies.config import STARTING_POOL
from tendies.models import PlayerProfile, ServerState, Shift, User
from tendies.services import shifts

from ui_harness import GUILD_ID, Message, UiHarness

NEW = 50


@pytest.fixture
async def ui(monkeypatch):
    h = await UiHarness.create(monkeypatch)
    yield h
    await h.close()


@pytest.fixture
def best_outcome(monkeypatch):
    """The shift's dice land on whatever pays most."""
    monkeypatch.setattr(
        shifts.random, "choices",
        lambda outcomes, weights=None: [max(outcomes, key=lambda o: o.tip)],
    )


async def welcome(ui) -> Message:
    before = set(ui.discord.messages)
    await ui.bot.get_cog("Server").on_guild_join(ui.guild)
    (new,) = set(ui.discord.messages) - before
    return Message(ui.discord.messages[new])


async def hired(ui, user_id=NEW) -> Message:
    seen = await ui.slash(user_id, "jobs")
    return (await ui.choose(user_id, seen.private, "Pick a job", "Fry Cook")).private


async def test_from_joining_to_the_first_tip_with_taps_only(ui, best_outcome):
    post = await welcome(ui)
    assert not post.private and post.buttons == ["Start playing"]

    seen = await ui.tap(NEW, post, "Start playing")
    card = seen.private
    assert "You start with nothing. That's normal." in card.text
    assert not seen.public

    card = (await ui.tap(NEW, card, "Find a job")).private
    assert "Fry Cook" in card.text
    first_card = card.id
    card = (await ui.choose(NEW, card, "Pick a job", "Fry Cook")).private
    assert "You're hired" in card.text
    card = (await ui.tap(NEW, card, "Clock in")).private
    assert "You're clocked in" in card.text and "3,000 nug" in card.text
    card = (await ui.tap(NEW, card, "Do your shift")).private
    choices = card.buttons
    assert 2 <= len(choices) <= 3

    seen = await ui.tap(NEW, card, choices[0])
    card = seen.private
    assert not seen.public  # a tip is nobody else's business until you say so
    async with ui.db.session() as session:
        wallet = (await session.get(User, (GUILD_ID, NEW))).wallet
        played = (await session.execute(select(Shift))).scalars().one()
    assert wallet == played.tip_gross - round(played.tip_gross * 0.15) > 0
    assert f"+{wallet:,} nug after tax" in card.text
    assert f"{wallet:,} nug" in card.text.split("Your wallet")[1]

    # Every step rewrote the same message instead of stacking up new ones.
    assert card.id == first_card
    assert sum(1 for m in ui.discord.messages.values() if m["flags"]) == 1
    assert await ui.money_supply() == STARTING_POOL

    card = (await ui.tap(NEW, card, "Back to your card")).private
    assert "Nothing left to do today" in card.text


async def test_public_post_never_answers_for_someone_else(ui):
    post = await welcome(ui)
    first = await ui.tap(NEW, post, "Start playing")
    second = await ui.tap(51, post, "Start playing")
    assert first.private.id != second.private.id
    assert "user50" in first.private.text and "user51" in second.private.text
    assert ui.discord.messages[post.id]["components"]  # and the button stays


async def test_show_everyone_posts_once_without_the_wallet(ui, best_outcome):
    card = await hired(ui)
    card = (await ui.tap(NEW, card, "Clock in")).private
    card = (await ui.tap(NEW, card, "Do your shift")).private
    card = (await ui.tap(NEW, card, card.buttons[0])).private

    taps = await ui.double_tap(NEW, card, "Show everyone")
    posts = [m for seen in taps for m in seen.public]
    assert len(posts) == 1
    assert f"<@{NEW}>" in posts[0].text and "Tip" in posts[0].text
    assert "wallet" not in posts[0].text.lower()
    assert not posts[0].pings
    assert "already showed" in taps[1].text

    # Its Play button works for whoever reads it.
    seen = await ui.tap(77, posts[0], "Play")
    assert "user77" in seen.private.text


async def test_a_shift_pays_once_however_often_it_is_tapped(ui, best_outcome):
    card = await hired(ui)
    card = (await ui.tap(NEW, card, "Clock in")).private
    card = (await ui.tap(NEW, card, "Do your shift")).private
    old = Message(dict(card.data))
    await ui.double_tap(NEW, card, card.buttons[0])
    async with ui.db.session() as session:
        wallet = (await session.get(User, (GUILD_ID, NEW))).wallet
    again = await ui.tap(NEW, old, old.buttons[-1])
    assert "⚠️" in again.text
    async with ui.db.session() as session:
        assert (await session.get(User, (GUILD_ID, NEW))).wallet == wallet


async def test_clock_out_and_leave_job_are_on_the_card(ui):
    card = await hired(ui)
    assert "Leave job" in card.buttons and "Clock out" not in card.buttons
    card = (await ui.tap(NEW, card, "Clock in")).private
    assert "Clock out" in card.buttons and "Leave job" not in card.buttons
    card = (await ui.tap(NEW, card, "Clock out")).private
    assert "early" in card.text
    ask = (await ui.tap(NEW, card, "Leave job")).private
    assert ask.buttons == ["Leave job", "Cancel"]
    card = (await ui.tap(NEW, ask, "Leave job")).private
    assert "You left" in card.text and "Find a job" in card.buttons


async def test_an_old_quit_question_cannot_end_a_newer_job(ui):
    card = await hired(ui)
    ask = (await ui.tap(NEW, card, "Leave job")).private
    stale = Message(dict(ask.data))
    await ui.tap(NEW, ask, "Leave job")
    jobs = (await ui.slash(NEW, "jobs")).private
    await ui.choose(NEW, jobs, "Pick a job", "Mail Carrier")
    seen = await ui.tap(NEW, stale, "Leave job")
    assert "already left" in seen.text
    assert "Mail Carrier" in (await ui.slash(NEW, "play")).private.text


async def test_clocking_in_without_a_job_shows_the_jobs(ui):
    seen = await ui.slash(NEW, "clockin")
    assert "You need a job" in seen.private.text
    seen = await ui.choose(NEW, seen.private, "Pick a job", "Mail Carrier")
    assert "You're hired" in seen.private.text


@pytest.mark.parametrize(("streak", "announced"), [(2, False), (4, True)])
async def test_streak_bonuses_of_five_days_or_more_are_public(ui, streak, announced):
    card = await hired(ui)
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        profile = await session.get(PlayerProfile, (GUILD_ID, NEW))
        if profile is None:
            profile = PlayerProfile(guild_id=GUILD_ID, user_id=NEW)
            session.add(profile)
        profile.clockin_streak = streak
        profile.last_clockin_day = state.game_day - dt.timedelta(days=3)  # Friday
        profile.milestone_claimed = 3 if announced else 0
    seen = await ui.tap(NEW, card, "Clock in")
    assert f"{streak + 1}-day streak bonus" in seen.private.text
    assert bool(seen.public) is announced
    if announced:
        assert "5 days straight" in seen.public[0].text


async def test_weekend_offers_the_side_gig(monkeypatch, best_outcome):
    ui = await UiHarness.create(monkeypatch, weekday="saturday")
    try:
        card = (await ui.slash(NEW, "play")).private
        if "Take the side gig" not in card.buttons:  # jobs come first
            card = (await ui.tap(NEW, card, "Find a job")).private
            card = (await ui.choose(NEW, card, "Pick a job", "Fry Cook")).private
        assert "weekend" in card.text
        card = (await ui.tap(NEW, card, "Take the side gig")).private
        card = (await ui.tap(NEW, card, card.buttons[0])).private
        assert card.text.startswith("Side gig") and "after tax" in card.text
        seen = await ui.slash(NEW, "clockin")
        assert "weekends" in seen.private.text
    finally:
        await ui.close()


async def test_an_empty_pool_says_no_tip(ui, best_outcome):
    card = await hired(ui)
    card = (await ui.tap(NEW, card, "Clock in")).private
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        rich = User(guild_id=GUILD_ID, user_id=1, wallet=state.pool_balance)
        state.pool_balance = 0
        session.add(rich)
    card = (await ui.tap(NEW, card, "Do your shift")).private
    card = (await ui.tap(NEW, card, card.buttons[0])).private
    assert "Tip\nNothing" in card.text


async def test_inflation_is_only_mentioned_once_there_is_some(ui):
    assert "inflation" not in (await ui.slash(NEW, "play")).private.text.lower()
    async with ui.db.session() as session:
        (await session.get(ServerState, GUILD_ID)).inflation_index = 1.5
    text = (await ui.slash(NEW, "play")).private.text
    assert "-#" in text
    assert "÷" not in text and "(real)" not in text
