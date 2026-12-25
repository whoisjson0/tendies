"""Running a company from buttons and forms: found, hire, raise, pay out, sell."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from tendies.config import BASE_FOUNDING_FEE, STARTING_POOL
from tendies.models import (
    Application, Company, Employment, Holding, Job, ServerState, ShareListing, Transaction, User,
)

from ui_harness import GUILD_ID, Message, UiHarness

OWNER, WORKER, OTHER = 60, 61, 62


@pytest.fixture
async def ui(monkeypatch):
    h = await UiHarness.create(monkeypatch)
    for user_id, name in ((OWNER, "Olive"), (WORKER, "Wes"), (OTHER, "Pat")):
        h.join(user_id, name)
        await h.fund_wallet(user_id, 5_000_000)
    yield h
    assert await h.money_supply() == STARTING_POOL
    await h.close()


async def found(ui, user_id=OWNER, name="Moon Mining", ticker="MOON"):
    form = (await ui.slash(user_id, "found")).form
    return await ui.fill(user_id, form, name=name, ticker=ticker, what="materials")


async def post_job(ui, card, user_id=OWNER, title="Barista", pay="5K", **more):
    form = (await ui.tap(user_id, card, "Post a job")).form
    return await ui.fill(user_id, form, on=card, title=title, pay=pay, **more)


async def apply(ui, user_id, title="Barista"):
    jobs = (await ui.slash(user_id, "jobs")).private
    return await ui.choose(user_id, jobs, "Pick a job", title)


async def make_accredited(ui, user_id):
    async with ui.db.session() as session:
        state = await session.get(ServerState, GUILD_ID)
        session.add(Transaction(
            guild_id=GUILD_ID, user_id=user_id, type="wage", amount=10_000_000,
            game_day=state.game_day,
        ))


async def test_found_post_hire_invest_dividend(ui):
    form = (await ui.slash(OWNER, "found")).form
    assert f"{BASE_FOUNDING_FEE:,} nug" in form["components"][0]["content"]  # price first
    seen = await ui.fill(OWNER, form, name="Moon Mining", ticker="moon", what="materials")
    card = seen.private
    assert "is yours" in card.text and "MOON" in card.text
    assert f"<@{OWNER}> started a company" in seen.public[0].text

    form = (await ui.tap(OWNER, card, "Post a job")).form
    assert "optional" in str(form) and "state" in str(form).lower()  # wage hint
    seen = await ui.fill(OWNER, form, on=card, title="Barista", pay="5K")
    assert "Posted" in seen.private.text and seen.private.id == card.id

    seen = await apply(ui, WORKER)
    (ping,) = seen.public
    assert ping.pings == [OWNER] and ping.buttons == ["Hire", "Pass"]
    assert "I've told the owner" in seen.private.text

    # Only the owner's tap counts.
    refused = await ui.tap(OTHER, ping, "Hire")
    assert "⚠️" in refused.text and not refused.public
    async with ui.db.session() as session:
        assert (await session.execute(select(Employment))).first() is None

    seen = await ui.tap(OWNER, ping, "Hire")
    settled = Message(ui.discord.messages[ping.id])
    assert "hired" in settled.text and not settled.buttons
    news = [m for m in seen.public if m.id != ping.id]
    assert news[0].pings == [WORKER] and "Barista" in news[0].text
    assert "You're clocked in" in (await ui.tap(WORKER, news[0], "Clock in")).private.text

    form = (await ui.tap(OWNER, card_of(await ui.slash(OWNER, "company")), "Raise money")).form
    seen = await ui.fill(OWNER, form, much="100K", percent="10")
    (round_post,) = seen.public
    assert round_post.buttons[0] == "Invest"

    blocked = await ui.tap(OTHER, round_post, "Invest")
    assert blocked.form is None and "Accredited investors only" in blocked.text
    assert "Deposit" in (await ui.tap(OWNER, round_post, "Invest")).text
    await make_accredited(ui, OTHER)
    form = (await ui.tap(OTHER, round_post, "Invest")).form
    seen = await ui.fill(OTHER, form, on=round_post, much="50K")
    assert "You put **50,000 nug**" in seen.private.text
    assert f"<@{OTHER}> put **50,000 nug**" in seen.public[0].text

    card = card_of(await ui.slash(OWNER, "company"))
    assert "50,000 to go" in card.text
    form = (await ui.tap(OWNER, card, "Pay dividend")).form
    seen = await ui.fill(OWNER, form, on=card, much="10K")
    assert f"<@{OWNER}> got" in seen.private.text and f"<@{OTHER}> got" in seen.private.text
    assert not seen.public

    ask = (await ui.tap(OWNER, seen.private, "Close the round")).private
    seen = await ui.tap(OWNER, ask, "Close the round")
    assert "Round closed" in seen.private.text and "Raise money" in seen.private.buttons


def card_of(seen) -> Message:
    assert seen.private is not None, seen
    return seen.private


async def test_a_refused_form_keeps_what_you_typed(ui):
    form = (await ui.slash(OWNER, "found")).form
    seen = await ui.fill(OWNER, form, name="A Fine Name", ticker="A!", what="food")
    assert "⚠️" in seen.text
    again = (await ui.tap(OWNER, seen.private or seen.note, "Try again")).form
    values = {p["component"].get("value") for p in again["components"] if "component" in p}
    assert {"A Fine Name", "A!"} <= values
    seen = await ui.fill(OWNER, again, on=seen.private or seen.note, ticker="FINE")
    assert "A Fine Name" in seen.private.text


async def test_founding_too_early_explains_instead_of_opening_a_form(ui):
    seen = await ui.slash(99, "found")
    assert seen.form is None and "50,000 nug" in seen.text and "/play" in seen.text


async def test_pass_from_the_applicants_card_and_double_hire(ui):
    card = card_of(await found(ui))
    await post_job(ui, card)
    first = (await apply(ui, WORKER)).public[0]
    await apply(ui, OTHER)
    home = card_of(await ui.slash(OWNER, "play"))
    assert "2 people want to work" in home.text
    who = card_of(await ui.tap(OWNER, home, "See who applied"))
    assert {"Hire Wes", "Pass on Wes", "Hire Pat", "Pass on Pat"} <= set(who.buttons)
    who = card_of(await ui.tap(OWNER, who, "Pass on Pat"))
    assert "You passed on" in who.text and "Hire Pat" not in who.buttons

    taps = await ui.double_tap(OWNER, first, "Hire")
    assert sum("no longer pending" in t.text or "⚠️" in t.text for t in taps) == 1
    async with ui.db.session() as session:
        assert len((await session.execute(select(Employment))).all()) == 1
        states = dict((await session.execute(select(Application.user_id, Application.status))).all())
    assert states[WORKER] == "accepted" and states[OTHER] not in ("pending", "accepted")


async def test_staff_raise_and_let_go(ui):
    card = card_of(await found(ui))
    await post_job(ui, card)
    ping = (await apply(ui, WORKER)).public[0]
    await ui.tap(OWNER, ping, "Hire")
    card = card_of(await ui.slash(OWNER, "company"))
    staff = card_of(await ui.tap(OWNER, card, "Staff"))
    person = card_of(await ui.choose(OWNER, staff, "Give a raise or let someone go", "Wes"))
    form = (await ui.tap(OWNER, person, "Give a raise")).form
    seen = await ui.fill(OWNER, form, on=person, much="10")
    assert "5,500 nug a day" in seen.private.text
    person = card_of(await ui.choose(OWNER, seen.private, "Give a raise or let someone go", "Wes"))
    ask = card_of(await ui.tap(OWNER, person, "Let them go"))
    # A forged press of someone else's button is refused by the service.
    forged = await ui.forge(OTHER, ask, f"t:fire_yes:MOON:{WORKER}")
    assert "⚠️" in forged.text
    seen = await ui.tap(OWNER, ask, "Let them go")
    assert "no longer works" in seen.private.text and "Nobody works here yet" in seen.private.text


async def test_buyout_offer_accept_and_decline(ui):
    await found(ui)
    await found(ui, OTHER, "Big Corp", "BIG")
    await ui.fund_treasury("BIG", 2_000_000)
    target = card_of(await ui.slash(OTHER, "company", ticker="MOON"))
    form = (await ui.tap(OTHER, target, "Offer to buy it")).form
    (offer,) = (await ui.fill(OTHER, form, on=target, which="BIG", much="1M")).public
    assert offer.pings == [OWNER] and offer.buttons == ["Accept", "Decline"]
    assert "⚠️" in (await ui.tap(WORKER, offer, "Accept")).text
    seen = await ui.tap(OWNER, offer, "Decline")
    assert "declined" in Message(ui.discord.messages[offer.id]).text
    assert "⚠️" in (await ui.press(OWNER, offer, offer.button("Accept")["custom_id"])).text

    form = (await ui.tap(OTHER, target, "Offer to buy it")).form
    (first,) = (await ui.fill(OTHER, form, on=target, which="BIG", much="1050K")).public
    ask = card_of(await ui.tap(OWNER, first, "Accept"))
    # A new offer replaces the one the question was about.
    form = (await ui.tap(OTHER, target, "Offer to buy it")).form
    (second,) = (await ui.fill(OTHER, form, on=target, which="BIG", much="1100K")).public
    assert "⚠️" in (await ui.press(OWNER, ask, ask.button("Sell it")["custom_id"])).text
    async with ui.db.session() as session:
        assert (await session.scalar(select(Company).where(Company.ticker == "MOON"))).active

    home = card_of(await ui.slash(OWNER, "play"))
    offers = card_of(await ui.tap(OWNER, home, "Answer the offer"))
    ask = card_of(await ui.tap(OWNER, offers, "Accept BIG"))
    seen = await ui.tap(OWNER, ask, "Sell it")
    assert "Deal closed" in seen.private.text and "Deal closed" in seen.public[0].text
    assert "⚠️" in (await ui.tap(OWNER, second, "Accept")).text


async def listed(ui, shares="25%", price="100K") -> Message:
    await found(ui)
    form = (await ui.slash(OWNER, "sell")).form
    seen = await ui.fill(OWNER, form, which="MOON", many=shares, price=price)
    return seen.public[0]


async def test_buying_a_listing_asks_first_and_pays_once(ui):
    post = await listed(ui)
    assert post.buttons[0] == "Buy"
    assert "Accredited" in (await ui.tap(OTHER, post, "Buy")).text
    await make_accredited(ui, OTHER)
    ask = card_of(await ui.tap(OTHER, post, "Buy"))
    assert "Price: **100,000 nug**" in ask.text and "Buy for 100,000" in ask.buttons
    async with ui.db.session() as session:
        assert (await session.get(ShareListing, 1)).status == "open"
    # The confirm belongs to whoever was asked.
    stolen = await ui.press(WORKER, ask, ask.button("Buy for")["custom_id"])
    assert "someone else" in stolen.text

    taps = await ui.double_tap(OTHER, ask, "Buy for 100,000")
    assert len([m for t in taps for m in t.public]) == 1
    async with ui.db.session() as session:
        moon = await session.scalar(select(Company).where(Company.ticker == "MOON"))
        assert (await session.get(Holding, (moon.id, OTHER))).shares == 250_000
        assert (await session.get(User, (GUILD_ID, OTHER))).wallet == 4_900_000
    assert "⚠️" in (await ui.tap(OTHER, post, "Buy")).text  # gone


async def test_a_lot_that_lost_value_since_the_preview_is_not_bought(ui):
    post = await listed(ui, price="1K")
    await ui.fund_treasury("MOON", 1_000_000)
    await make_accredited(ui, OTHER)
    ask = card_of(await ui.tap(OTHER, post, "Buy"))
    async with ui.db.session() as session:  # the owner drains it
        moon = await session.scalar(select(Company).where(Company.ticker == "MOON"))
        (await session.get(ServerState, GUILD_ID)).pool_balance += moon.treasury
        moon.treasury = 0
    seen = await ui.tap(OTHER, ask, "Buy for 1,000")
    assert "⚠️" in seen.text and not seen.public


async def test_the_seller_and_managers_can_take_a_listing_down(ui):
    post = await listed(ui)
    ask = card_of(await ui.tap(OWNER, post, "Buy"))
    assert "This one's yours" in ask.text
    ui.managers.add(WORKER)
    await make_accredited(ui, WORKER)
    card = card_of(await ui.tap(WORKER, post, "Buy"))
    ask = card_of(await ui.tap(WORKER, card, "Take it down"))
    assert "taken down" in (await ui.tap(WORKER, ask, "Take it down")).private.text
    assert "⚠️" in (await ui.forge(OTHER, post, "t:unlist:1")).text


async def test_market_browsing(ui):
    await listed(ui)
    card = card_of(await ui.slash(OTHER, "market"))
    assert "MOON" in card.text and "1 lot from other players" in card.text
    lots = card_of(await ui.tap(OTHER, card, "Shares for sale"))
    assert "250,000 **MOON**" in lots.text
    company = card_of(await ui.choose(OTHER, card, "Look at a company", "MOON"))
    assert "Moon Mining" in company.text and "Post a job" not in company.buttons
    board = await ui.slash(OTHER, "leaderboard")
    seen = await ui.tap(OTHER, board.private, "Show everyone")
    assert "Richest players" in seen.public[0].text and not seen.public[0].pings


async def test_ticker_suggestions(ui):
    await found(ui)
    assert await ui.suggest(OTHER, "company", "ticker", "moo") == ["MOON"]
    assert await ui.suggest(OTHER, "sell", "ticker", "") == []
    assert await ui.suggest(OWNER, "sell", "ticker", "min") == ["MOON"]


async def test_names_cannot_ping_or_format(ui):
    seen = await found(ui, name="@everyone **<@61>**")
    card = card_of(await post_job(ui, seen.private, title="<@61> `x` @here"))
    for text in (seen.public[0].text, card.text):
        assert "@everyone" not in text and "<@61>" not in text.replace("\\<@", "")
        assert "@here" not in text
    ping = (await apply(ui, WORKER, title="<@61>")).public[0]
    assert ping.pings == [OWNER]
    await ui.tap(OWNER, ping, "Pass")


async def test_sixty_jobs_with_long_names_fit(ui):
    await found(ui, name="W" * 50)
    async with ui.db.session() as session:
        moon = await session.scalar(select(Company).where(Company.ticker == "MOON"))
        for i in range(60):
            session.add(Job(
                company_id=moon.id, title=f"{i} " + "*_" * 28,
                description="~|" * 150, daily_wage=10**15, equity_shares=0, vest_days=0,
            ))
    card = card_of(await ui.slash(WORKER, "jobs"))
    seen_values = set()
    for _ in range(20):
        seen_values |= {o["value"] for o in card.menu("Pick a job")["options"]}
        if card.button("Next page").get("disabled"):
            break
        card = card_of(await ui.tap(WORKER, card, "Next page"))
    async with ui.db.session() as session:
        jobs = {str(i) for i in (await session.execute(select(Job.id))).scalars()}
    assert seen_values == jobs and len(jobs) > 60
    assert "and 52 more" in card_of(await ui.slash(OWNER, "company")).text
