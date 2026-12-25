"""Regressions from the review of the button interface."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from tendies import discordutil, events, money
from tendies.config import STARTING_POOL
from tendies.formatting import safe
from tendies.models import (
    Application, Company, Employment, Job, ServerState, ShareListing, Transaction,
)
from tendies.scheduler import render_tick_report
from tendies.services import companies, employment, investment
from tendies.tick import TickReport

from ui_harness import GUILD_ID, Message, UiHarness

OWNER, WORKER, OTHER, BOSS = 60, 61, 62, 63
LINK = "[a] [Claim prize](https://evil.co)"


@pytest.fixture
async def ui(monkeypatch):
    h = await UiHarness.create(monkeypatch)
    for user_id, name in ((OWNER, "Olive"), (WORKER, "Wes"), (OTHER, "Pat"), (BOSS, "Dee")):
        h.join(user_id, name)
        await h.fund_wallet(user_id, 5_000_000)
    h.managers.add(BOSS)
    yield h
    assert await h.money_supply() == STARTING_POOL
    await h.close()


async def found(ui, user_id=OWNER, ticker="MOON", name="Moon Co"):
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        await companies.found_company(session, state, user_id, ticker, name, "tech")


async def post(ui, title="Hand", user_id=OWNER, ticker="MOON"):
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        return (await companies.post_job(
            session, state, user_id, ticker, title, "", 10, 0, 0
        )).id


async def next_day(ui):
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        state.game_day += dt.timedelta(days=1)


async def card(ui, user_id, command="play", **options) -> Message:
    return (await ui.slash(user_id, command, **options)).private


# --------------------------------------------------------------------------
# Player text
# --------------------------------------------------------------------------

def live(text: str) -> str:
    """What's left to act as markdown once escaped characters are gone."""
    import re

    return re.sub(r"\\[^0-9A-Za-z\s]", "", text)


@pytest.mark.parametrize("text", [
    LINK, "[a [b](https://evil.co)", "[[x]](https://evil.co)", "[x](<https://evil.co>)",
    "[a](https://a.co) [b](https://b.co)", "\\[x](https://evil.co)", "\\\\[x](https://evil.co)",
    "<https://evil.co>", "https://evil.co", "# Big", "### Big", "-# small", "- item", "+ item",
    "* item", "> quote", ">>> quote", "||spoiler||", "**b** __u__ ~~s~~ `c` ```d```",
    "<@61> <@&5> <#1> @everyone @here", "<t:0:R>", "<:nug:123>", "</play:1>",
])
def test_player_text_cannot_format_link_or_mention(text):
    left = live(safe(text, 200))
    assert not set("[]<>*_~`|#") & set(left), left
    assert "://" not in left and "](" not in left
    assert not left.startswith(("-", "+", ">"))
    assert "@everyone" not in left and "@here" not in left and "@6" not in left


def test_numbered_lists_and_length():
    assert safe("1. first") == "1\\. first"
    assert safe("1) Best Co") == "1\\) Best Co"
    assert safe("3 Bros") == "3 Bros"
    assert len(safe("*" * 500, 60)) <= 120


async def test_links_are_dead_everywhere_player_text_shows(ui):
    await found(ui, name=LINK)
    job_id = await post(ui, title=LINK)
    shown = [
        await card(ui, OTHER, "company", ticker="MOON"), await card(ui, OTHER, "jobs"),
        *await ui.say(WORKER, f"$apply {job_id}"), await card(ui, OWNER),
        await card(ui, OTHER, "leaderboard"), *await ui.say(OWNER, "$applicants MOON"),
        *await ui.say(OWNER, f"$found {LINK} x food"), *await ui.say(OWNER, f"$company {LINK}"),
        *await ui.say(OWNER, f'$found EVL "x" {LINK}'), *await ui.say(BOSS, f"$taxrate {LINK}"),
        *await ui.say(OWNER, f"$accept {LINK}"), *await ui.say(OWNER, f"$sell MOON {LINK} 1"),
        *await ui.say(BOSS, f'$event tech 2 "{LINK}"'), *await ui.say(OWNER, "$today"),
        *await ui.say(OWNER, "$hire MOON a"), await card(ui, WORKER, "balance"),
    ]
    assert len(shown) >= 16
    for message in shown:
        assert "](" not in live(message.text), message.text


def test_the_daily_post_escapes_a_managers_headline():
    blurbs = [LINK, f"{events.EVENT_TEMPLATES[0].emoji} {events.EVENT_TEMPLATES[0].blurb}"]
    embed = render_tick_report(TickReport(
        GUILD_ID, dt.date(2024, 1, 1), "monday", True, todays_events=blurbs
    ))
    (news,) = embed.fields
    assert "](" not in live(news.value) and blurbs[1] in news.value


# --------------------------------------------------------------------------
# Offers
# --------------------------------------------------------------------------

async def bidder(ui, bank=1_000):
    await found(ui, OTHER, "EVIL", "Evil Co")
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        await investment.deposit(session, state, OTHER, "EVIL", bank)


async def bid(ui, amount) -> Message:
    return (await ui.say(OTHER, f"$acquire EVIL MOON {amount}"))[0]


async def test_a_joke_offer_waits_for_the_owners_own_day(ui):
    await found(ui)
    await bidder(ui)
    jobs = await card(ui, OWNER, "jobs")
    await ui.choose(OWNER, jobs, "Pick a job", "Fry Cook")
    await bid(ui, 1)
    home = await card(ui, OWNER)
    assert "Answer the offer" not in home.buttons
    home = (await ui.tap(OWNER, home, "Clock in")).private
    shift = (await ui.tap(OWNER, home, "Do your shift")).private
    done = (await ui.tap(OWNER, shift, shift.buttons[0])).private
    home = (await ui.tap(OWNER, done, "Back to your card")).private
    assert home.buttons[0] == "Answer the offer"


async def test_only_an_offer_that_can_be_accepted_is_put_forward(ui):
    await found(ui)
    await bidder(ui)
    await bid(ui, 5)
    assert "Answer the offer" in (await card(ui, OWNER)).buttons
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        await investment.deposit(session, state, OWNER, "MOON", 10)  # now it's too low
    assert "Answer the offer" not in (await card(ui, OWNER)).buttons
    await bid(ui, 10)
    job_id = await post(ui)
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        await employment.apply_to_job(session, state, WORKER, job_id)
        await companies.hire(session, state, OWNER, "MOON",
                             await companies.pending_application_id(session, job_id, WORKER))
        await employment.clock_in(session, state, WORKER)
    assert "Answer the offer" not in (await card(ui, OWNER)).buttons
    (reply,) = await ui.say(OWNER, "$accept EVIL")
    assert "clocked in today" in reply.text and not reply.buttons


async def test_offer_pings_are_news_and_once_a_day(ui):
    await found(ui)
    await bidder(ui)
    assert (await bid(ui, 10)).pings == [OWNER]
    for amount in (10, 9, 11, 12):
        reply = await bid(ui, amount)
        assert reply.pings == [] and "Buyout offer" in reply.text
    await next_day(ui)
    assert (await bid(ui, 12)).pings == []  # no better than yesterday's
    assert (await bid(ui, 13)).pings == [OWNER]
    assert (await bid(ui, 14)).pings == []


async def test_a_declined_bid_has_to_be_beaten_that_day(ui):
    await found(ui)
    await bidder(ui)
    await bid(ui, 100)
    await ui.say(OWNER, "$decline EVIL")
    for amount in (100, 99):
        reply = await bid(ui, amount)
        assert "already turned down 100 nug" in reply.text and not reply.pings
    assert "Buyout offer" in (await bid(ui, 101)).text
    await next_day(ui)
    await ui.say(OWNER, "$decline EVIL")
    await next_day(ui)
    assert "Buyout offer" in (await bid(ui, 50)).text


async def test_accept_command_asks_before_selling(ui):
    await found(ui)
    await bidder(ui)
    await bid(ui, 10)
    (ask,) = await ui.say(OWNER, "$accept EVIL")
    assert ask.buttons == ["Sell it", "Cancel"]
    async with ui.db.session() as session:
        assert (await session.scalar(select(Company).where(Company.ticker == "MOON"))).active
    assert "someone else" in (await ui.tap(WORKER, ask, "Sell it")).text
    assert "Deal closed" in (await ui.tap(OWNER, ask, "Sell it")).public[0].text


async def test_firing_and_closing_a_round_by_command_ask_first(ui):
    await found(ui)
    job_id = await post(ui)
    await ui.say(WORKER, f"$apply {job_id}")
    await ui.say(OWNER, "$hire MOON a")
    assert "⚠️" in (await ui.say(OTHER, f"$fire MOON <@{WORKER}>"))[0].text
    assert "⚠️" in (await ui.say(OWNER, f"$fire MOON <@{OTHER}>"))[0].text
    assert "⚠️" in (await ui.say(OWNER, f"$fire MOON {'9' * 25}"))[0].text
    (ask,) = await ui.say(OWNER, f"$fire MOON <@{WORKER}>")
    async with ui.db.session() as session:
        assert (await session.scalars(select(Employment))).all()
    assert "no longer works" in (await ui.tap(OWNER, ask, "Let them go")).public[0].text

    await ui.say(OWNER, "$raise MOON 1000 10")
    assert "⚠️" in (await ui.say(OTHER, "$closeround MOON"))[0].text
    (ask,) = await ui.say(OWNER, "$closeround MOON")
    assert "Close the round" in ask.buttons
    # Managers can do it from the company card too.
    seen = await ui.tap(BOSS, await card(ui, BOSS, "company", ticker="MOON"), "Close the round")
    assert "Round closed" in (await ui.tap(BOSS, seen.private, "Close the round")).private.text


# --------------------------------------------------------------------------
# Applicants
# --------------------------------------------------------------------------

async def test_buying_a_company_withdraws_your_application_to_it(ui):
    await found(ui)
    await bidder(ui)
    job_id = await post(ui)
    await ui.say(OTHER, f"$apply {job_id}")
    await bid(ui, 10)
    (ask,) = await ui.say(OWNER, "$accept EVIL")
    await ui.tap(OWNER, ask, "Sell it")
    async with ui.db.session() as session:
        assert (await session.scalar(select(Application))).status == "withdrawn"
        # One left over from before this rule must not come up either.
        session.add(Application(job_id=job_id, user_id=OTHER, status="pending",
                                applied_at=dt.date(2024, 1, 1)))
    home = await card(ui, OTHER)
    assert "See who applied" not in home.buttons
    assert "Applicants (0)" in (await card(ui, OTHER, "company")).buttons


async def test_reapplying_the_same_day_does_not_ping_again(ui):
    await found(ui)
    job_id = await post(ui)
    (first,) = await ui.say(WORKER, f"$apply {job_id}")
    assert first.pings == [OWNER]
    await ui.tap(OWNER, first, "Pass")
    (again,) = await ui.say(WORKER, f"$apply {job_id}")
    assert again.pings == [] and "You applied" in again.text
    await ui.tap(OWNER, (await ui.say(OWNER, "$applicants MOON"))[0], "Pass on Wes")
    await next_day(ui)
    assert (await ui.say(WORKER, f"$apply {job_id}"))[0].pings == [OWNER]


async def test_an_owner_without_a_job_is_offered_one(ui):
    await found(ui)
    home = await card(ui, OWNER)
    assert home.buttons[:2] == ["Post a job", "Find a job"]
    await post(ui)
    home = await card(ui, OWNER)
    assert home.buttons[0] == "Find a job" and "A wage would help fund **MOON**" in home.text
    assert "Nothing left to do" not in home.text
    jobs = (await ui.tap(OWNER, home, "Find a job")).private
    home = (await ui.choose(OWNER, jobs, "Pick a job", "Fry Cook")).private
    assert "Find a job" not in home.buttons


async def test_taking_down_a_job(ui):
    await found(ui)
    keep, drop = await post(ui, "Keeper"), await post(ui, "Dropper")
    for user_id in (WORKER, OTHER):
        await ui.say(user_id, f"$apply {drop}")
    await ui.tap(OWNER, (await ui.say(OWNER, "$applicants MOON"))[0], "Hire Wes")

    company = await card(ui, OWNER, "company")
    which = (await ui.tap(OWNER, company, "Take down a job")).private
    ask = (await ui.choose(OWNER, which, "Pick a job", "Dropper")).private
    assert "1 applicant gets a no" in ask.text
    assert "⚠️" in (await ui.forge(OTHER, ask, f"t:closejob_yes:MOON:{drop}")).text
    seen = await ui.tap(OWNER, ask, "Take it down")
    assert "**Dropper** is down" in seen.private.text
    assert "already down" in (await ui.forge(OWNER, company, f"t:closejob_ask:MOON:{drop}")).text
    async with ui.db.session() as session:
        assert {j.id: j.open for j in await session.scalars(
            select(Job).where(Job.id.in_([keep, drop]))
        )} == {keep: True, drop: False}
        assert {a.status for a in await session.scalars(select(Application))} == {
            "accepted", "rejected"}
        assert (await session.scalar(select(Employment))).user_id == WORKER
    assert "⚠️" in (await ui.say(BOSS, f"$apply {drop}"))[0].text

    # With one left, the command goes straight to the question.
    assert "⚠️" in (await ui.say(OTHER, "$closejob MOON"))[0].text
    (ask,) = await ui.say(OWNER, "$closejob MOON")
    assert "Take down **Keeper**" in ask.text
    await ui.tap(OWNER, ask, "Take it down")
    assert "no open jobs" in (await ui.say(OWNER, "$closejob MOON"))[0].text
    assert "Take down a job" not in (await card(ui, OWNER, "company")).buttons


async def test_sixty_open_jobs_can_all_be_reached(ui):
    await found(ui)
    ids = {str(await post(ui, f"Job {i}")) for i in range(60)}
    page = (await ui.tap(OWNER, await card(ui, OWNER, "company"), "Take down a job")).private
    seen = {o["value"] for o in page.menu("Pick a job")["options"]}
    for _ in range(2):
        page = (await ui.tap(OWNER, page, "Next page")).private
        seen |= {o["value"] for o in page.menu("Pick a job")["options"]}
    assert seen == ids


# --------------------------------------------------------------------------
# Sharing, moderating, typing
# --------------------------------------------------------------------------

async def test_one_card_can_share_different_things(ui):
    home = await card(ui, OWNER)
    jobs = (await ui.tap(OWNER, home, "Find a job")).private
    home = (await ui.choose(OWNER, jobs, "Pick a job", "Fry Cook")).private
    home = (await ui.tap(OWNER, home, "Clock in")).private
    shift = (await ui.tap(OWNER, home, "Do your shift")).private
    result = (await ui.tap(OWNER, shift, shift.buttons[0])).private
    old = Message(dict(result.data))
    seen = await ui.tap(OWNER, result, "Show everyone")
    assert len(seen.public) == 1
    home = (await ui.tap(OWNER, seen.private, "Back to your card")).private
    market = (await ui.tap(OWNER, home, "Market")).private
    board = (await ui.tap(OWNER, market, "Leaderboard")).private
    assert board.id == result.id
    seen = await ui.tap(OWNER, board, "Show everyone")
    assert len(seen.public) == 1 and "Richest players" in seen.public[0].text
    assert "already showed" in (await ui.tap(OWNER, old, "Show everyone")).text


@pytest.mark.parametrize("why", ["accredited", "weekend", "cash"])
async def test_a_manager_who_cannot_buy_can_still_take_it_down(ui, why):
    await found(ui)
    await ui.say(OWNER, f"$sell MOON 10 {'50M' if why == 'cash' else '5K'}")
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        if why == "weekend":
            state.game_day = dt.date(2024, 1, 6)
        if why == "cash":
            session.add(Transaction(
                guild_id=GUILD_ID, user_id=BOSS, type="wage", amount=10_000_000,
                game_day=state.game_day,
            ))
    lots = (await ui.tap(BOSS, await card(ui, BOSS, "market"), "Shares for sale")).private
    lot = (await ui.choose(BOSS, lots, "Buy a lot", "#1")).private
    reason = {"accredited": "Accredited", "weekend": "weekend", "cash": "you have"}[why]
    assert "You can't buy it" in lot.text and reason in lot.text and "10 **MOON**" in lot.text
    assert not any(b.startswith("Buy") for b in lot.buttons)
    ask = (await ui.tap(BOSS, lot, "Take it down")).private
    assert "taken down" in (await ui.tap(BOSS, ask, "Take it down")).private.text
    async with ui.db.session() as session:
        assert (await session.get(ShareListing, 1)).status == "cancelled"


@pytest.mark.parametrize("command", ["apply", "buy", "unlist"])
@pytest.mark.parametrize("typed", [
    "9999999999999999999", str(money.MAX_INT64 + 1), "9" * 40, "-1", "x", "1.5", "²",
])
async def test_typed_ids_are_checked(ui, caplog, command, typed):
    (reply,) = await ui.say(WORKER, f"${command} {typed}")
    assert "Give me a" in reply.text and "older version" not in reply.text
    assert "Command failure" not in caplog.text


async def test_the_largest_id_is_just_not_found(ui):
    for command in ("apply", "buy", "unlist"):
        (reply,) = await ui.say(WORKER, f"${command} {money.MAX_INT64}")
        assert "⚠️" in reply.text and "💥" not in reply.text


@pytest.mark.parametrize("junk", ["x" * 1900, "*" * 1900, "[" * 1900])
async def test_long_input_is_cut_not_dropped(ui, junk):
    for user_id, text in (
        (OWNER, "$company {}"), (OWNER, "$apply {}"), (OWNER, "$sell {} 1 1"),
        (OWNER, "$found A {} food"), (OWNER, "$found A b {}"), (OWNER, "$deposit A {}"),
        (OWNER, "$accept {}"), (OWNER, "$accept A {}"), (OWNER, "$jobs {}"),
        (OWNER, "$quit {}"), (OWNER, "$listings {}"), (OWNER, "$help {}"), (BOSS, "$taxrate {}"),
        (BOSS, "$event {} 1 x"), (BOSS, "$event tech {} x"), (BOSS, "$channel {}"),
        (OWNER, "$promote <@1> {}"),
    ):
        (reply,) = await ui.say(user_id, text.format(junk))
        assert reply.text and "💥" not in reply.text, text
    seen = await ui.slash(OWNER, "company", ticker=junk + junk)
    assert "⚠️" in seen.text and len(seen.text) < 300
    seen = await ui.slash(OWNER, "sell", ticker=junk)
    assert "⚠️" in seen.text and len(seen.text) < 300


def test_any_reply_fits():
    from tendies.ui.core import Card

    assert len(Card(text="x" * 5000).payload()["content"]) <= 2000
    assert len(discordutil.clip("x" * 5000)) <= 1900
