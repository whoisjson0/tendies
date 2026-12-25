"""Player-to-player share sales (§11): listing, buying, teardown, and abuse."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from tendies import config, discordutil, gameday, lifecycle, money
from tendies.config import MAX_OPEN_LISTINGS, SHARES_AT_FOUNDING, STARTING_POOL
from tendies.errors import BadInput, InsufficientFunds, NotAllowed, NotFound
from tendies.models import Company, Holding, ServerState, ShareListing, Transaction, User
from tendies.scheduler import TickScheduler
from tendies.services import acquisitions, companies, economy, employment, trading

from cog_harness import GUILD_ID as HARNESS_GUILD
from cog_harness import Harness

OWNER = 7001
BUYER = 7002
OTHER = 7003


async def _found(w, owner=OWNER, ticker="SHR", treasury=1_000_000) -> Company:
    await w.make_rich(owner, 1_000_000)
    company = (
        await companies.found_company(w.session, w.state, owner, ticker, f"{ticker} Co", "tech")
    ).company
    w.state.pool_balance -= treasury
    company.treasury += treasury
    await w.session.flush()
    return company


def _record_income(session, state, user_id, amount=1_000_000):
    """A qualifying wage row, which is all the accreditation gate reads."""
    money.record_tx(
        session, guild_id=state.guild_id, game_day=state.game_day,
        type="state_wage", amount=amount, user_id=user_id,
    )


async def _accredit(w, user_id, wallet=5_000_000):
    await w.make_rich(user_id, wallet)
    _record_income(w.session, w.state, user_id)
    await w.session.flush()


async def _status(w, listing_id) -> str:
    return await w.session.scalar(
        select(ShareListing.status).where(ShareListing.id == listing_id)
    )


async def _assert_cap_table(w, company):
    held = await w.session.scalar(
        select(func.sum(Holding.shares)).where(Holding.company_id == company.id)
    )
    assert held == company.total_shares


# --------------------------------------------------------------------------
# Settlement
# --------------------------------------------------------------------------

async def test_sale_moves_money_tax_and_shares(world):
    w = world
    co = await _found(w)
    await _accredit(w, BUYER)
    seller_before, buyer_before = await w.wallet(OWNER), await w.wallet(BUYER)
    pool_before = w.state.pool_balance

    lot = await trading.create_listing(w.session, w.state, OWNER, "shr", 250_000, 300_001)
    assert lot.pct_of_company == 25.0
    assert lot.worth == 250_000  # a quarter of a 1M treasury, no revenue
    result = await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)

    assert result.tax == 45_000  # 15% of 300,001, floored
    assert await w.wallet(BUYER) == buyer_before - 300_001
    assert await w.wallet(OWNER) == seller_before + 300_001 - 45_000
    assert w.state.pool_balance == pool_before + 45_000
    assert co.treasury == 1_000_000
    assert co.total_shares == SHARES_AT_FOUNDING
    assert await w.holding(co.id, OWNER) == 750_000
    assert await w.holding(co.id, BUYER) == result.buyer_shares == 250_000
    assert result.buyer_pct == 25.0
    assert co.owner_id == OWNER
    assert await _status(w, lot.listing_id) == "sold"
    await _assert_cap_table(w, co)
    await w.assert_supply(STARTING_POOL)

    rows = (await w.session.execute(
        select(Transaction.type, Transaction.amount, Transaction.src, Transaction.dst)
        .where(Transaction.company_id == co.id, Transaction.type.in_(("share_sale", "tax")))
    )).all()
    assert [tuple(r) for r in rows] == [
        ("share_sale", 300_001, f"wallet:{BUYER}", f"wallet:{OWNER}"),
        ("tax", 45_000, f"wallet:{OWNER}", "pool"),
    ]


async def test_one_nug_sale_floors_tax_to_zero(world):
    w = world
    await _found(w)
    await _accredit(w, BUYER)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 1, 1)
    assert (await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)).tax == 0
    await w.assert_supply(STARTING_POOL)


async def test_selling_everything_leaves_no_trace_in_the_cap_table(world):
    w = world
    co = await _found(w)
    await _accredit(w, BUYER)
    lot = await trading.create_listing(
        w.session, w.state, OWNER, "SHR", SHARES_AT_FOUNDING, 1_000
    )
    await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)

    assert await lifecycle.cap_table(w.session, co) == [(BUYER, SHARES_AT_FOUNDING)]
    assert (await employment.balance(w.session, w.state, OWNER)).holdings == []
    with pytest.raises(BadInput, match="don't hold any"):
        await trading.create_listing(w.session, w.state, OWNER, "SHR", 1, 1)

    # ...and the emptied holding can fill up again.
    back = await trading.create_listing(w.session, w.state, BUYER, "SHR", 400, 10)
    await trading.buy_listing(w.session, w.state, OWNER, back.listing_id)
    assert await w.holding(co.id, OWNER) == 400
    await _assert_cap_table(w, co)


async def test_listed_shares_still_earn_dividends(world):
    from tendies.services import investment

    w = world
    await _found(w)
    await trading.create_listing(w.session, w.state, OWNER, "SHR", SHARES_AT_FOUNDING, 99)
    paid = await investment.pay_dividend(w.session, w.state, OWNER, "SHR", 1_000)
    assert [(p.user_id, p.gross) for p in paid.payouts] == [(OWNER, 1_000)]


# --------------------------------------------------------------------------
# Listing rules
# --------------------------------------------------------------------------

@pytest.mark.parametrize("shares, price", [
    (0, 1), (-5, 1), (1, 0), (1, -1), (True, 1),
    (money.MAX_INT64 + 1, 1), (1, money.MAX_INT64 + 1),
])
async def test_listing_rejects_bad_numbers(world, shares, price):
    await _found(world)
    with pytest.raises(BadInput):
        await trading.create_listing(world.session, world.state, OWNER, "SHR", shares, price)


async def test_open_lots_cannot_exceed_the_holding(world):
    w = world
    await _found(w)
    first = await trading.create_listing(w.session, w.state, OWNER, "SHR", 600_000, 10)
    with pytest.raises(BadInput, match="already listed"):
        await trading.create_listing(w.session, w.state, OWNER, "SHR", 400_001, 10)
    await trading.create_listing(w.session, w.state, OWNER, "SHR", 400_000, 10)
    # A cancelled lot frees its shares.
    await trading.cancel_listing(w.session, w.state, OWNER, first.listing_id)
    await trading.create_listing(w.session, w.state, OWNER, "SHR", 600_000, 10)


async def test_open_lot_limit_spans_companies(world):
    w = world
    await _found(w)
    await _found(w, ticker="TWO")
    lots = [
        await trading.create_listing(
            w.session, w.state, OWNER, "SHR" if i % 2 else "TWO", 1, 1
        )
        for i in range(MAX_OPEN_LISTINGS)
    ]
    with pytest.raises(BadInput, match="open listings"):
        await trading.create_listing(w.session, w.state, OWNER, "SHR", 1, 1)
    await trading.cancel_listing(w.session, w.state, OWNER, lots[0].listing_id)
    await trading.create_listing(w.session, w.state, OWNER, "SHR", 1, 1)


async def test_state_and_dead_companies_cannot_be_listed(world):
    w = world
    co = await _found(w)
    state_ticker = await w.session.scalar(
        select(Company.ticker).where(Company.is_state == True)  # noqa: E712
    )
    with pytest.raises(NotFound):
        await trading.create_listing(w.session, w.state, OWNER, state_ticker, 1, 1)
    co.active = False
    await w.session.flush()
    with pytest.raises(NotFound):
        await trading.create_listing(w.session, w.state, OWNER, "SHR", 1, 1)


async def test_listing_works_on_weekends_but_buying_does_not(world):
    w = world
    await _found(w)
    await _accredit(w, BUYER)
    await w.set_weekday("saturday")
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 10, 10)
    with pytest.raises(NotAllowed, match="weekend"):
        await trading.preview_purchase(w.session, w.state, BUYER, lot.listing_id)
    with pytest.raises(NotAllowed, match="weekend"):
        await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)


@pytest.mark.parametrize("text, expected", [
    ("50000", 50_000), ("50K", 50_000), ("25%", 250_000), ("0.5%", 5_000),
    ("100%", 1_000_000), ("all", 1_000_000), ("ALL", 1_000_000),
])
def test_parse_shares(text, expected):
    assert discordutil.parse_shares(text, 1_000_000) == expected


@pytest.mark.parametrize("text", ["0", "0%", "101%", "-5", "-5%", "lots", "", "nan%", "1%"])
def test_parse_shares_rejects(text):
    with pytest.raises(BadInput):
        discordutil.parse_shares(text, 10)


# --------------------------------------------------------------------------
# Buying rules
# --------------------------------------------------------------------------

async def test_buyer_must_be_accredited_unless_buying_back_their_own_company(world):
    w = world
    await _found(w)
    await _accredit(w, BUYER)
    await w.make_rich(OTHER, 1_000_000)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 100, 100)
    with pytest.raises(NotAllowed, match="Accredited"):
        await trading.buy_listing(w.session, w.state, OTHER, lot.listing_id)

    await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)
    back = await trading.create_listing(w.session, w.state, BUYER, "SHR", 100, 100)
    await trading.buy_listing(w.session, w.state, OWNER, back.listing_id)


async def test_wash_trading_does_not_buy_accreditation(world):
    w = world
    await _found(w)
    await _accredit(w, BUYER)
    before = await money.trailing_income(w.session, w.guild_id, OWNER, w.state.game_day, 30)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 100, 4_000_000)
    await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)
    after = await money.trailing_income(w.session, w.guild_id, OWNER, w.state.game_day, 30)
    assert before == after == 0
    assert "share_sale" not in money.INCOME_TX_TYPES


async def test_cannot_buy_your_own_lot_or_one_you_cannot_afford(world):
    w = world
    await _found(w)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 100, 9_000_000)
    with pytest.raises(NotAllowed, match="yours"):
        await trading.buy_listing(w.session, w.state, OWNER, lot.listing_id)
    await _accredit(w, BUYER, wallet=8_999_999)
    with pytest.raises(InsufficientFunds):
        await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)
    assert await _status(w, lot.listing_id) == "open"


async def test_buy_refuses_when_the_seller_no_longer_holds_the_shares(world):
    w = world
    co = await _found(w)
    await _accredit(w, BUYER)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 500, 100)
    (await w.session.get(Holding, (co.id, OWNER))).shares = 499
    await w.session.flush()
    with pytest.raises(NotAllowed, match="no longer holds"):
        await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)


async def test_buy_refuses_when_value_drops_after_the_preview(world):
    """The owner lists a lot, then drains the treasury while the buyer confirms."""
    from tendies.services import investment

    w = world
    await _found(w)
    await _accredit(w, BUYER)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 500_000, 400_000)
    preview = await trading.preview_purchase(w.session, w.state, BUYER, lot.listing_id)
    await investment.pay_dividend(w.session, w.state, OWNER, "SHR", 1_000_000)
    with pytest.raises(BadInput, match="dropped in value"):
        await trading.buy_listing(
            w.session, w.state, BUYER, lot.listing_id, min_worth=preview.worth
        )
    assert await _status(w, lot.listing_id) == "open"


async def test_two_buyers_race_and_only_one_wins(db):
    async with db.session() as session:
        state = await economy.ensure_bootstrapped(session, 1, dt.date(2024, 1, 1))
        for uid in (OWNER, BUYER, OTHER):
            user = await money.get_or_create_user(session, 1, uid)
            user.wallet += 1_000_000
            state.pool_balance -= 1_000_000
        await companies.found_company(session, state, OWNER, "RACE", "Race", "tech")
        _record_income(session, state, BUYER)
        _record_income(session, state, OTHER)
        lot = await trading.create_listing(session, state, OWNER, "RACE", 1_000, 5_000)

    async def buy(uid):
        async with db.session() as session:
            state = await session.get(ServerState, 1)
            await trading.buy_listing(session, state, uid, lot.listing_id)

    results = await asyncio.gather(buy(BUYER), buy(OTHER), return_exceptions=True)
    assert sum(r is None for r in results) == 1
    assert sum(isinstance(r, NotFound) for r in results) == 1
    async with db.session() as session:
        spent = [
            1_000_000 - (await session.get(User, (1, uid))).wallet
            for uid in (BUYER, OTHER)
        ]
        assert sorted(spent) == [0, 5_000]
        assert await money.money_supply(session, 1) == STARTING_POOL


async def test_listing_ids_do_not_cross_guilds(world):
    w = world
    await _found(w)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 100, 100)
    elsewhere = await economy.ensure_bootstrapped(w.session, 555, dt.date(2024, 1, 1))
    _record_income(w.session, elsewhere, BUYER)
    await w.session.flush()

    for call in (trading.preview_purchase, trading.buy_listing):
        with pytest.raises(NotFound, match="no listing"):
            await call(w.session, elsewhere, BUYER, lot.listing_id)
    with pytest.raises(NotFound, match="no listing"):
        await trading.cancel_listing(
            w.session, elsewhere, OWNER, lot.listing_id, manager=True
        )
    assert (await trading.list_listings(w.session, elsewhere)).rows == []
    assert await trading.open_listing_count(w.session, 555) == 0


@pytest.mark.parametrize("listing_id", [0, -1, 999, money.MAX_INT64 + 1])
async def test_unknown_listing_ids(world, listing_id):
    with pytest.raises(NotFound):
        await trading.preview_purchase(world.session, world.state, BUYER, listing_id)


async def test_cancel_is_for_the_seller_or_a_manager(world):
    w = world
    await _found(w)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 100, 100)
    with pytest.raises(NotAllowed):
        await trading.cancel_listing(w.session, w.state, OTHER, lot.listing_id)
    await trading.cancel_listing(w.session, w.state, OTHER, lot.listing_id, manager=True)
    assert await _status(w, lot.listing_id) == "cancelled"
    with pytest.raises(NotFound, match="taken down"):
        await trading.cancel_listing(w.session, w.state, OWNER, lot.listing_id)


# --------------------------------------------------------------------------
# Teardown and reporting
# --------------------------------------------------------------------------

async def test_bankruptcy_voids_open_lots_only(world):
    w = world
    doomed = await _found(w, treasury=0)
    await _found(w, owner=OTHER, ticker="SAFE")
    await _accredit(w, BUYER)
    sold = await trading.create_listing(w.session, w.state, OWNER, "SHR", 10, 10)
    await trading.buy_listing(w.session, w.state, BUYER, sold.listing_id)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 10, 10)
    safe = await trading.create_listing(w.session, w.state, OTHER, "SAFE", 10, 10)

    job = await companies.post_job(w.session, w.state, OWNER, "SHR", "Pricey", "", 9_000_000, 0, 0)
    await w.session.flush()
    await employment.apply_to_job(w.session, w.state, 7100, job.id)
    apps = await companies.list_applicants(w.session, w.state, OWNER, "SHR")
    await companies.hire(w.session, w.state, OWNER, "SHR", apps[0].application_id)
    for _ in range(config.INSOLVENCY_GRACE_DAYS):
        await employment.clock_in(w.session, w.state, 7100)
        await w.session.flush()
        report = await w.tick()
    assert report.bankruptcies == ["SHR"]
    assert doomed.active is False

    assert await _status(w, lot.listing_id) == "void"
    assert await _status(w, sold.listing_id) == "sold"
    assert await _status(w, safe.listing_id) == "open"
    with pytest.raises(NotFound, match="no longer valid"):
        await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)
    await w.assert_supply(STARTING_POOL)


async def test_acquisition_voids_the_targets_lots_only(world):
    w = world
    await _found(w)
    await _found(w, owner=OTHER, ticker="ACQ", treasury=5_000_000)
    target_lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 10, 10)
    acquirer_lot = await trading.create_listing(w.session, w.state, OTHER, "ACQ", 10, 10)
    await acquisitions.offer(w.session, w.state, OTHER, "ACQ", "SHR", 2_000_000)
    await acquisitions.accept(w.session, w.state, OWNER, "ACQ")
    assert await _status(w, target_lot.listing_id) == "void"
    assert await _status(w, acquirer_lot.listing_id) == "open"


async def test_stats_count_the_sale_tax_and_nothing_else(world):
    w = world
    await _found(w)
    await _accredit(w, BUYER)
    before = await economy.macro_stats(w.session, w.state)
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 100, 1_000_000)
    await trading.buy_listing(w.session, w.state, BUYER, lot.listing_id)
    after = await economy.macro_stats(w.session, w.state)

    assert after.flow_tax - before.flow_tax == 150_000
    assert after.pool_balance - before.pool_balance == 150_000
    assert after.money_supply == before.money_supply
    for name in ("flow_revenue", "flow_private_wages", "flow_state_wages",
                 "flow_dividends", "flow_printed"):
        assert getattr(after, name) == getattr(before, name)


async def test_worth_is_nominal_like_the_price(world):
    w = world
    await _found(w)
    await economy.apply_print(w.session, w.state, STARTING_POOL)  # index 2.0
    lot = await trading.create_listing(w.session, w.state, OWNER, "SHR", 500_000, 1)
    assert lot.worth == 500_000


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

async def _harness_with_lot(price="100K", weekday="monday"):
    h = await Harness.create(weekday=weekday)
    await h.fund_wallet(OWNER, 1_000_000)
    await h.fund_wallet(BUYER, 1_000_000)
    async with h.db.session() as session:
        state = await session.get(ServerState, HARNESS_GUILD)
        _record_income(session, state, BUYER)
    await h.invoke(h.ctx(OWNER), "found", args='SHR "Share Co" tech')
    ctx = await h.invoke(h.ctx(OWNER), "sell", "shr", "25%", price)
    assert "Listing #1" in ctx.last_text(), ctx.last_text()
    return h


async def test_sell_list_buy_flow_through_commands():
    h = await _harness_with_lot()
    try:
        text = (await h.invoke(h.ctx(BUYER), "listings")).last_text()
        for part in ("#1", "SHR", "250,000", "25%", "100,000", f"<@{OWNER}>"):
            assert part in text
        assert "Shares for sale\n1 lot" in (await h.invoke(h.ctx(BUYER), "market")).last_text()

        ctx = await h.invoke(h.ctx(BUYER), "buy", "1")
        await h.tap(ctx, "Cancel")
        assert "Nothing changed" in ctx.last_text()
        async with h.db.session() as session:
            assert (await session.get(ShareListing, 1)).status == "open"

        ctx = await h.invoke(h.ctx(BUYER), "buy", "#1")
        await h.tap(ctx, "Buy for 100,000")
        assert "Bought SHR" in ctx.last_text()
        assert "Shares for sale\n" not in (await h.invoke(h.ctx(1), "market")).last_text()
        assert await h.money_supply() == STARTING_POOL
    finally:
        await h.close()


async def test_unlist_command_honours_manager():
    h = await _harness_with_lot()
    try:
        assert "Only the seller" in (await h.invoke(h.ctx(OTHER), "unlist", "1")).last_text()
        ctx = await h.invoke(h.ctx(OTHER, manager=True), "unlist", "1")
        assert "taken down" in ctx.last_text()
    finally:
        await h.close()


async def test_bad_listing_arguments_are_explained():
    h = await _harness_with_lot()
    try:
        for command, args in (
            ("buy", ("abc",)), ("buy", ("9" * 40,)), ("unlist", ("-1",)),
            ("listings", ("SHR", "x")), ("sell", ("SHR", "10", "0")),
        ):
            assert "⚠️" in (await h.invoke(h.ctx(BUYER), command, *args)).last_text()
    finally:
        await h.close()


async def test_listings_lone_number_is_a_page_not_a_ticker():
    h = await _harness_with_lot()
    try:
        await h.fund_wallet(OTHER, 1_000_000)
        await h.invoke(h.ctx(OTHER), "found", args='2 "Number Two" tech')
        await h.invoke(h.ctx(OTHER), "sell", "2", "10", "10")

        both = (await h.invoke(h.ctx(1), "listings", "2")).last_text()
        assert "SHR" in both and "Page 1 of 1" in both  # clamped page 2 of everything
        only = (await h.invoke(h.ctx(1), "listings", "2", "1")).last_text()
        assert "2 shares for sale" in only and "SHR" not in only
        assert "#1" in (await h.invoke(h.ctx(1), "listings", "SHR")).last_text()
    finally:
        await h.close()


async def test_listings_page_fits_an_embed_at_the_largest_values():
    h = await Harness.create()
    try:
        async with h.db.session() as session:
            state = await session.get(ServerState, HARNESS_GUILD)
            big = money.MAX_INT64
            company = Company(
                guild_id=HARNESS_GUILD, ticker="HUGE", name="H" * 128, owner_id=1,
                industry="tech", treasury=0, total_shares=big,
            )
            session.add(company)
            await session.flush()
            for _ in range(25):
                session.add(ShareListing(
                    guild_id=HARNESS_GUILD, company_id=company.id, seller_id=big,
                    shares=big, price=big, listed_on=state.game_day,
                ))
        ctx = await h.invoke(h.ctx(1), "listings", "HUGE", "2")
        assert "Page 2 of 3" in ctx.last_text()  # last line survived: nothing was cut
        assert len(ctx.last.embed) < 6000
    finally:
        await h.close()


async def test_confirming_after_friday_midnight_is_refused(monkeypatch):
    """Previewed Friday, confirmed Saturday, before the scheduler has closed
    the day: the purchase itself must notice the date changed."""
    h = await _harness_with_lot(weekday="friday")
    try:
        async with h.db.session() as session:
            friday = (await session.get(ServerState, HARNESS_GUILD)).game_day
        ctx = await h.invoke(h.ctx(BUYER), "buy", "1")
        h.bot.settings = SimpleNamespace(
            command_prefix="$", manager_role="x", accelerated_mode=False,
            calendar_timezone="UTC", tick_interval_seconds=60,
        )
        h.bot.scheduler = TickScheduler(h.bot)
        monkeypatch.setattr(
            gameday, "local_date", lambda name=None: friday + dt.timedelta(days=1)
        )
        await h.tap(ctx, "Buy for 100,000")
        assert "closed for the weekend" in ctx.last_text()
        async with h.db.session() as session:
            assert (await session.get(ShareListing, 1)).status == "open"
    finally:
        await h.close()
