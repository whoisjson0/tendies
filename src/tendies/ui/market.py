"""The market: prices, funding rounds, shares for sale, the leaderboard, and
how the server's economy is doing."""

from __future__ import annotations

from .. import emojis, events, gameday, money, valuation
from ..discordutil import embed, mention, parse_amount, parse_shares, plain, safe
from ..errors import BadInput, GameError
from ..formatting import abbr, count, fmt, pct
from ..models import User
from ..services import employment, investment, trading
from . import text
from .core import (
    DANGER, PRIMARY, Act, Card, Choice, Form, Result, action, choice_field, confirm,
    number, page_arg, pager, pick, tap, text_field,
)

COMPANIES_PER_PAGE = 20
LOTS_PER_PAGE = 10
ALL = "-"


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------

@action("market")
async def market(act: Act, page: str = "1") -> Card:
    async with act.economy() as (session, state):
        rows = await valuation.market_table(session, state)
        rounds = await investment.open_rounds(session, state)
        lots = await trading.open_listing_count(session, state.guild_id)
        today = gameday.weekday_name(state.game_day).capitalize()
        closed, inflation = text.weekend(state), text.inflation_note(state)
        moves = {} if closed else await events.active_multipliers(
            session, state.guild_id, state.game_day
        )

    pages = max(1, -(-len(rows) // COMPANIES_PER_PAGE))
    current = min(page_arg(page), pages)
    shown = rows[(current - 1) * COMPANIES_PER_PAGE : current * COMPANIES_PER_PAGE]
    lines = []
    if closed:
        lines += ["The market is closed until Monday. Prices are from Friday.", ""]
    news = sorted(((m, name) for name, m in moves.items() if m != 1.0), reverse=True)
    if news:
        lines += ["Today: " + ", ".join(
            f"{emojis.industry(name)} {name} makes {m:g}x" for m, name in news
        ), ""]
    if rows:
        table = [f"{'':<5}{'PER SHARE':>12} {'TODAY':>8}  INDUSTRY"]
        table += [
            f"{v.ticker:<5}{v.share_price:>12,.2f} "
            f"{('closed' if v.frozen else pct(v.delta_today)):>8}  {v.industry}"
            for v in shown
        ]
        lines.append("```\n" + "\n".join(table) + "\n```")
        if pages > 1:
            lines.append(f"Page {current} of {pages}")
    else:
        lines.append("No player companies yet. The first one gets the place to itself.")
    if inflation:
        lines.append(f"-# {inflation}")

    card = embed(f"{emojis.STOCK_UP} Market, {today}", "\n".join(lines))
    if rounds:
        card.add_field(name="Raising money", inline=False, value="\n".join(
            f"**{r.ticker}** wants {fmt(r.amount)} nug for {r.equity_pct:g}%, "
            f"{fmt(r.remaining)} to go" for r in rounds[:10]
        ))
    if lots:
        card.add_field(name="Shares for sale", inline=False,
                       value=f"{count(lots, 'lot')} from other players")
    items = []
    if shown:
        items.append(pick("Look at a company", "co", row=0, choices=[
            Choice(f"{v.ticker}: {plain(v.name, 60)}", v.ticker) for v in shown
        ]))
    if rounds:
        items.append(pick("Invest in a company", "invest", row=1, choices=[
            Choice(f"{r.ticker}: {fmt(r.remaining)} nug to go", r.ticker) for r in rounds
        ]))
    items += pager("market", page=current, pages=pages, row=2)
    items.append(tap("Shares for sale", "lots", 1, ALL, row=3))
    items.append(tap("Leaderboard", "leaderboard", row=3))
    items.append(tap("The economy", "economy", row=3))
    items.append(tap("Back to your card", "home", row=4))
    return Card(card, items=items)


@action("leaderboard")
async def leaderboard(act: Act) -> Card:
    async with act.economy() as (session, state):
        entries = await valuation.leaderboard(session, state, limit=10)
        inflation = text.inflation_note(state)
    lines = []
    for e in entries:
        holds = ", ".join(safe(label, 40) for label in e.company_labels[:3])
        if len(e.company_labels) > 3:
            holds += f" and {len(e.company_labels) - 3} more"
        lines.append(f"{e.rank}. {mention(e.user_id)} **{abbr(e.net_worth)} nug**"
                     + (f" · {holds}" if holds else ""))
    if not lines:
        lines.append("Nobody's on the board yet. Get a job and it's yours.")
    if inflation:
        lines += ["", f"-# {inflation}"]
    items = [tap("Back to your card", "home")]
    if entries and not act.public:
        items.insert(0, tap("Show everyone", "share"))
    return Card(embed(f"{emojis.LEADERBOARD} Richest players", "\n".join(lines)), items=items)


@action("economy")
async def economy(act: Act) -> Card:
    """What ``$pool`` and ``$today`` show, together."""
    pool, day = await pool_text(act), await today_text(act)
    return Card(embed(f"{emojis.TREASURY_POOL} The economy", f"{day}\n\n{pool}"),
                items=[tap("Market", "market"), tap("Back to your card", "home")])


async def pool_text(act: Act) -> str:
    async with act.economy() as (session, state):
        supply = await money.money_supply(session, state.guild_id)
        pool, tax, inflation = state.pool_balance, state.tax_rate, text.inflation_note(state)
    lines = [
        f"The pool holds **{fmt(pool)} nug**. It pays the state's wages, tips and bonuses, "
        "and buys what companies make.",
        f"Tax is **{tax * 100:g}%** and goes back into the pool.",
        f"All the money there is: {fmt(supply)} nug.",
    ]
    if inflation:
        lines.append(inflation)
    return "\n".join(lines)


async def today_text(act: Act) -> str:
    async with act.economy() as (session, state):
        name = gameday.weekday_name(state.game_day).capitalize()
        closed, when = text.weekend(state), text.closes(act.bot, state)
        week = await events.events_for_week(
            session, state.guild_id, gameday.week_monday(state.game_day)
        )
        coming = [e for e in week if e.game_day >= state.game_day]
        date = state.game_day
    if closed:
        return (
            f"It's **{name}**, so the market is closed until Monday. You can still take the "
            "side gig, start companies, post jobs, hire and make offers."
        )
    lines = [f"It's **{name}**, {date:%B} {date.day}. The market is open and the day "
             f"closes {when}."]
    lines += [
        f"{gameday.weekday_name(e.game_day).capitalize()}: {text.headline(e.blurb)} "
        f"({e.multiplier:g}x)" for e in coming[:10]
    ]
    if not coming:
        lines.append("No news left this week.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Investing
# ---------------------------------------------------------------------------

@action("invest", form=True)
async def invest_form(act: Act, ticker: str) -> Form:
    async with act.economy() as (session, state):
        found = await investment.check_investor(session, state, act.user_id, ticker)
        user = await session.get(User, (state.guild_id, act.user_id))
        have = user.wallet if user else 0

    async def submit(act: Act, amount: str) -> Result:
        return await invest(act, found.ticker, parse_amount(amount))

    return Form(
        f"Invest in {found.ticker}", f"invest:{found.ticker}", submit,
        note=f"**{found.ticker}** wants {fmt(found.amount)} nug for {found.equity_pct:g}% of the "
             "company. You get new shares for what you put in, and a cut of any dividends.",
        amount=text_field("How much?", example="10K", max_length=30,
                          hint=f"{fmt(found.remaining)} still to go. You have {fmt(have)}."),
    )


async def invest(act: Act, ticker: str, amount: int) -> Result:
    async with act.economy() as (session, state):
        result = await investment.invest(session, state, act.user_id, ticker, amount)
    ending = " That fills the round." if result.round_closed else ""
    items = [tap(f"Look at {result.ticker}", "co", result.ticker)]
    return Result(
        Card(embed(f"{emojis.STOCK_UP} You're in",
                   f"You put **{fmt(result.amount_invested)} nug** into **{result.ticker}** for "
                   f"{fmt(result.shares)} shares. You hold "
                   f"{text.pct(result.pct_of_company)} of it now.{ending}"),
             items=[*items, tap("Back to your card", "home")]),
        public=Card(embed(f"{emojis.STOCK_UP} Invested in {result.ticker}",
                          f"{mention(act.user_id)} put **{fmt(result.amount_invested)} nug** into "
                          f"**{result.ticker}** and holds {text.pct(result.pct_of_company)} of "
                          f"it.{ending}"), items=items),
    )


# ---------------------------------------------------------------------------
# Shares for sale
# ---------------------------------------------------------------------------

def _lot_line(lot: trading.ListingView) -> str:
    return (
        f"`#{lot.listing_id}` {fmt(lot.shares)} **{lot.ticker}** "
        f"({text.pct(lot.pct_of_company)}) for **{fmt(lot.price)} nug**, worth about "
        f"{fmt(lot.worth)}, from {mention(lot.seller_id)}"
    )


@action("lots")
async def listings(act: Act, page: str = "1", ticker: str = ALL) -> Card:
    async with act.economy() as (session, state):
        found = await trading.list_listings(
            session, state, ticker=None if ticker == ALL else ticker,
            page=page_arg(page), per_page=LOTS_PER_PAGE,
        )
    lines, items = [], []
    if found.rows:
        lines += [_lot_line(lot) for lot in found.rows]
        lines += ["", f"Page {found.page} of {found.pages}"]
        items.append(pick("Buy a lot", "lot", row=0, choices=[
            Choice(f"#{lot.listing_id}: {fmt(lot.shares)} {lot.ticker}", lot.listing_id,
                   f"{fmt(lot.price)} nug") for lot in found.rows
        ]))
    else:
        lines.append("Nothing for sale right now.")
    items += pager("lots", ticker, page=found.page, pages=found.pages, row=1)
    items.append(tap("Sell shares", "sell", row=2))
    items.append(tap("Back to the market", "market", row=2))
    title = f"{found.ticker} shares for sale" if found.ticker else "Shares for sale"
    return Card(embed(f"{emojis.ACQUISITION} {title}", "\n".join(lines)), items=items)


@action("lot")
async def show_lot(act: Act, listing_id: str) -> Card:
    """The step between tapping Buy and paying. Your own lot can be taken down."""
    lot_id = number(listing_id)
    async with act.economy() as (session, state):
        lot = await trading.get_listing(session, state, lot_id)
        mine, refusal = lot.seller_id == act.user_id, None
        if not mine:
            try:
                lot = await trading.preview_purchase(session, state, act.user_id, lot_id)
            except GameError as error:
                if not act.manager:
                    raise
                refusal = error  # they can still moderate it
    if mine:
        return confirm(act, f"This one's yours:\n{_lot_line(lot)}\n\nTake it down?",
                       "Take it down", "unlist", lot.listing_id, title="Your listing")
    take_down = tap("Take it down", "unlist_ask", lot.listing_id, style=DANGER)
    if refusal is not None:
        return Card(embed(f"{emojis.ACQUISITION} Listing #{lot.listing_id}",
                          f"{_lot_line(lot)}\n\nYou can't buy it: {refusal}"),
                    items=[take_down, tap("Shares for sale", "lots", 1, ALL)])
    card = confirm(
        act,
        f"{fmt(lot.shares)} shares, {text.pct(lot.pct_of_company)} of "
        f"**{safe(lot.company_name)}** ({lot.ticker}), from {mention(lot.seller_id)}.\n\n"
        f"Price: **{fmt(lot.price)} nug**\nWorth about: {fmt(lot.worth)} nug",
        f"Buy for {fmt(lot.price)}", "buy", lot.listing_id,
        min(lot.worth, money.MAX_INT64),
        title=f"Buy {lot.ticker} shares?",
    )
    if act.manager:
        card.items = [*card.items, take_down]
    return card


@action("buy")
async def buy(act: Act, listing_id: str, worth: str) -> Result:
    async with act.economy() as (session, state):
        result = await trading.buy_listing(
            session, state, act.user_id, number(listing_id), min_worth=number(worth)
        )
    lot = result.listing
    look = tap(f"Look at {lot.ticker}", "co", lot.ticker)
    return Result(
        Card(embed(f"{emojis.ACQUISITION} Bought {lot.ticker}",
                   f"You paid {fmt(lot.price)} nug for {fmt(lot.shares)} shares. You hold "
                   f"{fmt(result.buyer_shares)} now, {text.pct(result.buyer_pct)} of the "
                   "company."), items=[look, tap("Back to your card", "home")]),
        public=Card(embed(f"{emojis.ACQUISITION} Bought {lot.ticker}",
                          f"{mention(act.user_id)} bought {fmt(lot.shares)} **{lot.ticker}** "
                          f"shares from {mention(lot.seller_id)} for **{fmt(lot.price)} nug** and "
                          f"holds {text.pct(result.buyer_pct)} of the company."), items=[look]),
    )


@action("unlist_ask")
async def ask_unlist(act: Act, listing_id: str) -> Card:
    async with act.economy() as (session, state):
        lot = await trading.get_listing(session, state, number(listing_id))
    return confirm(act, f"Take this down?\n{_lot_line(lot)}", "Take it down", "unlist",
                   lot.listing_id, title="Take down a listing", danger=True)


@action("unlist")
async def unlist(act: Act, listing_id: str) -> Card:
    async with act.economy() as (session, state):
        lot = await trading.cancel_listing(
            session, state, act.user_id, number(listing_id), manager=act.manager
        )
    return Card(
        embed(f"{emojis.ACQUISITION} Listing #{lot.listing_id} taken down",
              f"{mention(lot.seller_id)} still holds the {fmt(lot.shares)} **{lot.ticker}** "
              "shares."),
        items=[tap("Shares for sale", "lots", 1, ALL), tap("Back to your card", "home")],
    )


@action("sell", form=True)
async def sell_form(act: Act, ticker: str | None = None) -> Form:
    async with act.economy() as (session, state):
        if ticker is not None:
            held = await trading.sellable_position(session, state, act.user_id, ticker)
            ticker = held.ticker
            holdings = []
        else:
            holdings = (await employment.balance(session, state, act.user_id)).holdings
    if ticker is None and not holdings:
        raise BadInput(
            "You don't own any shares yet. You get them by starting a company, investing, or "
            "working a job that comes with some."
        )

    async def submit(act: Act, shares: str, price: str, company: str = "") -> Result:
        return await sell(act, ticker or company, shares, parse_amount(price))

    fields = {}
    if ticker is None:
        fields["company"] = choice_field("Which shares?", [
            Choice(f"{h.ticker}: {plain(h.name, 50)}", h.ticker,
                   f"You hold {fmt(h.shares)}, worth about {fmt(h.value)} nug")
            for h in holdings[:25]
        ])
    fields["shares"] = text_field(
        "How many?", example="25%", max_length=30,
        hint="A number, a percent of what you hold, or all."
        + (f" You hold {fmt(held.held)}." if ticker else ""),
    )
    fields["price"] = text_field("Price for the whole lot", example="10K", max_length=30,
                                 hint="In nug. You pay tax on it, like on a wage.")
    return Form(
        f"Sell {ticker} shares" if ticker else "Sell shares",
        f"sell:{ticker}" if ticker else "sell", submit,
        note="You keep the shares, and their dividends, until someone buys the lot.", **fields,
    )


async def sell(act: Act, ticker: str, shares: str, price: int) -> Result:
    async with act.economy() as (session, state):
        position = await trading.sellable_position(session, state, act.user_id, ticker)
        lot = await trading.create_listing(
            session, state, act.user_id, ticker, parse_shares(shares, position.held), price
        )
    news = Card(embed(
        f"{emojis.ACQUISITION} {lot.ticker} shares for sale",
        f"{mention(act.user_id)} is selling {fmt(lot.shares)} **{lot.ticker}** shares, "
        f"{text.pct(lot.pct_of_company)} of the company, for **{fmt(lot.price)} nug**. They're "
        f"worth about {fmt(lot.worth)}.\n-# Listing #{lot.listing_id}",
    ), items=[tap("Buy", "lot", lot.listing_id, style=PRIMARY),
              tap(f"Look at {lot.ticker}", "co", lot.ticker)])
    return Result(
        Card(embed(f"{emojis.ACQUISITION} Listed",
                   f"Your {fmt(lot.shares)} **{lot.ticker}** shares are up for "
                   f"{fmt(lot.price)} nug. I've told everyone."),
             items=[tap("Take it down", "unlist", lot.listing_id),
                    tap("Back to your card", "home")]),
        public=news,
    )
