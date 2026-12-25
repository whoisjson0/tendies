"""Acquisition services: offers, accepts, declines (§14).

Acquisitions are company-to-company, paid from the acquirer's treasury and
distributed pro-rata to the *target's* entire cap table — the same payout path
as dividends. On accept the acquirer absorbs the target's treasury and open
jobs, the target's employees are laid off, and the target deactivates. Offers
are keyed by the acquirer's ticker (``$accept MOON``), with at most one open
offer per (acquirer, target) pair.

Like every service these take an already-fetched ``ServerState``, mutate ORM
objects, route money through :mod:`tendies.money`, never commit, and never
import discord. User errors are :class:`~tendies.errors.GameError` subclasses.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .. import gameday, lifecycle, lookups, money
from ..errors import BadInput, GameError, InsufficientFunds, NotAllowed, NotFound
from ..formatting import fmt, safe
from ..models import (
    Application,
    Company,
    Employment,
    Job,
    Offer,
    OfferContact,
    ServerState,
    treasury_acct,
)


# ---------------------------------------------------------------------------
# $acquire — send an offer
# ---------------------------------------------------------------------------

@dataclass
class OfferResult:
    acquirer_ticker: str
    target_ticker: str
    amount: int
    target_owner_id: int
    offer_id: int
    #: the target's owner should be pinged about this one.
    notify: bool


async def offer(
    session: AsyncSession,
    state: ServerState,
    acquirer_owner_id: int,
    acquirer_ticker: str,
    target_ticker: str,
    amount: int,
) -> OfferResult:
    """Send (or replace) an open acquisition offer from the acquirer to the
    target. Owner of the acquirer only; paid later from its treasury."""
    acquirer = await lookups.get_company(
        session, state.guild_id, acquirer_ticker, private_only=True
    )
    lookups.require_owner(acquirer, acquirer_owner_id)

    target = await lookups.get_company(
        session, state.guild_id, target_ticker, private_only=True
    )

    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise BadInput("The offer has to be a whole number above zero.")
    if amount > money.MAX_INT64:
        raise BadInput("That offer is too large to store safely.")
    if acquirer.id == target.id:
        raise BadInput("A company can't buy itself.")
    if acquirer.owner_id == target.owner_id:
        raise NotAllowed(
            f"You own both **{acquirer.ticker}** and **{target.ticker}**. "
            "Buying your own company would let you set the price your investors "
            "get, so it isn't allowed."
        )
    # Floor the price at the target's cash on hand: the acquirer absorbs that
    # treasury on close, so anything less cashes the target's shareholders out
    # below book value.
    if amount < target.treasury:
        raise BadInput(
            f"**{target.ticker}** has {fmt(target.treasury)} nug in the bank, so "
            f"an offer must be at least that much. {fmt(amount)} is too low."
        )
    if acquirer.treasury < amount:
        raise InsufficientFunds(
            f"**{acquirer.ticker}** has {fmt(acquirer.treasury)} nug in the bank, "
            f"not enough to offer {fmt(amount)} for **{target.ticker}**."
        )

    contact = await session.get(OfferContact, (acquirer.id, target.id))
    if contact is None:
        contact = OfferContact(acquirer_id=acquirer.id, target_id=target.id)
        session.add(contact)
    if contact.declined_day == state.game_day and amount <= contact.declined_amount:
        raise NotAllowed(
            f"**{target.ticker}** already turned down {fmt(contact.declined_amount)} nug "
            "today. Offer more, or try again tomorrow."
        )
    # A ping is for news: a first offer, or a better one, once a day at most.
    previous = await session.scalar(
        select(Offer.amount)
        .where(Offer.acquirer_id == acquirer.id, Offer.target_id == target.id)
        .order_by(Offer.id.desc())
        .limit(1)
    )
    notify = (previous is None or amount > previous) and contact.pinged_day != state.game_day
    if notify:
        contact.pinged_day = state.game_day

    # Replace any existing open offer for this (acquirer, target) pair.
    existing = (
        await session.execute(
            select(Offer).where(
                Offer.acquirer_id == acquirer.id,
                Offer.target_id == target.id,
                Offer.status == "open",
            )
        )
    ).scalars().all()
    for old in existing:
        old.status = "void"

    new_offer = Offer(
        acquirer_id=acquirer.id,
        target_id=target.id,
        amount=amount,
        status="open",
    )
    session.add(new_offer)
    await session.flush()

    return OfferResult(
        acquirer_ticker=acquirer.ticker,
        target_ticker=target.ticker,
        amount=amount,
        target_owner_id=target.owner_id,
        offer_id=new_offer.id,
        notify=notify,
    )


# ---------------------------------------------------------------------------
# Shared resolution: find the single open offer for (acquirer ticker -> caller)
# ---------------------------------------------------------------------------

async def _find_open_offer(
    session: AsyncSession,
    state: ServerState,
    target_owner_id: int,
    acquirer_ticker: str,
    target_ticker: str | None = None,
) -> tuple[Offer, Company, Company]:
    """Resolve the open offer where the acquirer has ``acquirer_ticker`` and the
    target is active and owned by ``target_owner_id``. Raises :class:`NotFound`
    if none, or :class:`GameError` if more than one matches."""
    acquirer = aliased(Company)
    target = aliased(Company)
    ticker_norm = (acquirer_ticker or "").strip().upper()

    stmt = (
        select(Offer, acquirer, target)
        .join(acquirer, Offer.acquirer_id == acquirer.id)
        .join(target, Offer.target_id == target.id)
        .where(
            Offer.status == "open",
            # §16: guild filter at every lookup boundary. Company ids and
            # tickers are only unique *within* a guild, so without these an
            # $accept in guild A could resolve — and settle — an offer between
            # two companies in guild B.
            acquirer.guild_id == state.guild_id,
            target.guild_id == state.guild_id,
            func.upper(acquirer.ticker) == ticker_norm,
            target.active == True,  # noqa: E712
            target.owner_id == target_owner_id,
        )
    )
    target_norm = (target_ticker or "").strip().upper()
    if target_ticker is not None:
        stmt = stmt.where(func.upper(target.ticker) == target_norm)
    rows = (await session.execute(stmt)).all()

    if not rows:
        raise NotFound(
            f"No open offer from **{safe(ticker_norm, 12)}**"
            + (f" for **{safe(target_norm, 12)}**." if target_ticker is not None
               else " for a company you own.")
        )
    if len(rows) > 1:
        targets = ", ".join(sorted(t.ticker for _, _, t in rows))
        raise GameError(
            f"**{ticker_norm}** has offers for more than one company you own "
            f"({targets}). Choose one from **Buyout offers** on **/company**."
        )

    offer_row, acquirer_co, target_co = rows[0]
    return offer_row, acquirer_co, target_co


# ---------------------------------------------------------------------------
# $accept — close the deal
# ---------------------------------------------------------------------------

@dataclass
class InboundOffer:
    offer_id: int
    acquirer_ticker: str
    acquirer_name: str
    target_ticker: str
    amount: int


async def inbound_offers(
    session: AsyncSession, state: ServerState, owner_id: int, *,
    target_ticker: str | None = None,
) -> list[InboundOffer]:
    """Open offers for companies this player owns, oldest first."""
    acquirer, target = aliased(Company), aliased(Company)
    stmt = (
        select(Offer, acquirer, target.ticker)
        .join(acquirer, Offer.acquirer_id == acquirer.id)
        .join(target, Offer.target_id == target.id)
        .where(
            Offer.status == "open",
            acquirer.guild_id == state.guild_id,
            target.guild_id == state.guild_id,
            target.active == True,  # noqa: E712
            target.owner_id == owner_id,
        )
        .order_by(Offer.id)
    )
    if target_ticker is not None:
        stmt = stmt.where(func.upper(target.ticker) == target_ticker.strip().upper())
    return [
        InboundOffer(o.id, a.ticker, a.name, ticker, o.amount)
        for o, a, ticker in await session.execute(stmt)
    ]


async def find_inbound_offer(
    session: AsyncSession, state: ServerState, owner_id: int, acquirer_ticker: str,
    target_ticker: str | None = None,
) -> InboundOffer:
    """The one open offer from ``acquirer_ticker`` to this owner."""
    row, acquirer, target = await _find_open_offer(
        session, state, owner_id, acquirer_ticker, target_ticker
    )
    return InboundOffer(row.id, acquirer.ticker, acquirer.name, target.ticker, row.amount)


async def get_inbound_offer(
    session: AsyncSession, state: ServerState, user_id: int, offer_id: int
) -> InboundOffer:
    """One offer by id, only for the owner it was made to. A replaced offer has
    a new id, so an old button can never accept a price it didn't show."""
    offers = await inbound_offers(session, state, user_id)
    found = next((o for o in offers if o.offer_id == offer_id), None)
    if found is not None:
        return found
    offer_row = await session.get(Offer, offer_id)
    target = await session.get(Company, offer_row.target_id) if offer_row else None
    if target is None or target.guild_id != state.guild_id:
        raise NotFound("That offer isn't around any more.")
    if target.owner_id != user_id:
        raise NotAllowed(f"Only the owner of **{target.ticker}** can answer that offer.")
    outcome = {"accepted": "already accepted", "declined": "already declined"}.get(
        offer_row.status, "off the table"
    )
    raise NotFound(f"That offer is {outcome}.")


async def _why_not(
    session: AsyncSession, state: ServerState, offer_row: Offer, acquirer: Company,
    target: Company,
) -> GameError | None:
    """What stops this offer from being accepted right now, if anything."""
    if not gameday.is_business_day(state.game_day):
        return NotAllowed("The market is closed for the weekend. Try again Monday.")
    clocked_in = int(
        await session.scalar(
            select(func.count())
            .select_from(Employment)
            .where(
                Employment.company_id == target.id,
                Employment.clocked_in == True,  # noqa: E712
            )
        )
        or 0
    )
    if clocked_in:
        return NotAllowed(
            f"**{target.ticker}** has {clocked_in} "
            f"{'person' if clocked_in == 1 else 'people'} clocked in today, and they "
            "get paid first. Accept once the day closes."
        )
    if acquirer.treasury < offer_row.amount:
        return InsufficientFunds(
            f"**{acquirer.ticker}** only has {fmt(acquirer.treasury)} nug left, not "
            f"enough for its {fmt(offer_row.amount)} nug offer."
        )
    # Re-check the book-value floor at acceptance, not just at offer time: the
    # target can deposit into its treasury after the offer, which would
    # otherwise let its own shareholders be cashed out below cash on hand.
    if offer_row.amount < target.treasury:
        return BadInput(
            f"**{target.ticker}** now has {fmt(target.treasury)} nug in the bank, so "
            f"an offer must be at least that much. This one is for "
            f"{fmt(offer_row.amount)}."
        )
    return None


async def check_acceptable(
    session: AsyncSession, state: ServerState, offer: InboundOffer
) -> None:
    """Say why an offer can't be accepted before asking someone to confirm it."""
    row = await session.get(Offer, offer.offer_id)
    refusal = await _why_not(
        session, state, row, await session.get(Company, row.acquirer_id),
        await session.get(Company, row.target_id),
    )
    if refusal is not None:
        raise refusal


async def count_acceptable(
    session: AsyncSession, state: ServerState, target: Company
) -> int:
    rows = await session.execute(
        select(Offer, Company)
        .join(Company, Offer.acquirer_id == Company.id)
        .where(Offer.target_id == target.id, Offer.status == "open")
    )
    return sum([
        await _why_not(session, state, row, acquirer, target) is None
        for row, acquirer in rows.all()
    ])


@dataclass
class AcceptResult:
    acquirer_ticker: str
    target_ticker: str
    amount: int
    payouts: list[tuple[int, int, int]]  # (user_id, gross, tax)
    treasury_absorbed: int
    jobs_transferred: int
    employees_laid_off: int


async def accept(
    session: AsyncSession,
    state: ServerState,
    target_owner_id: int,
    acquirer_ticker: str,
    target_ticker: str | None = None,
) -> AcceptResult:
    """Accept an open offer (caller is the target owner). Executes the M&A close
    in the load-bearing order from §14."""
    if not gameday.is_business_day(state.game_day):
        raise NotAllowed(
            "The market is closed for the weekend. Try again Monday."
        )
    offer_row, acquirer, target = await _find_open_offer(
        session, state, target_owner_id, acquirer_ticker, target_ticker
    )

    refusal = await _why_not(session, state, offer_row, acquirer, target)
    if refusal is not None:
        raise refusal

    amount = offer_row.amount

    # 1) Pay the offer pro-rata to the target's entire cap table (taxed).
    holders = await lifecycle.cap_table(session, target)
    if not holders:
        raise GameError(f"**{target.ticker}** has no shareholders to pay.")
    payouts = await money.payout_prorata(
        session, state, acquirer, holders, amount, state.game_day, tx_type="acquisition"
    )

    # 2) Absorb the target's treasury into the acquirer.
    treasury_absorbed = target.treasury
    if treasury_absorbed > 0:
        if acquirer.treasury > money.MAX_INT64 - treasury_absorbed:
            raise BadInput("The combined treasury is too large to store safely.")
        acquirer.treasury += treasury_absorbed
        target.treasury = 0
        money.record_tx(
            session,
            guild_id=state.guild_id,
            game_day=state.game_day,
            type="acquisition",
            amount=treasury_absorbed,
            src=treasury_acct(target.id),
            dst=treasury_acct(acquirer.id),
            company_id=acquirer.id,
            note="treasury absorbed",
        )

    # 3) Transfer the target's open jobs (production capacity) to the acquirer.
    #    Its owner may have applied to one, and can't work for themselves.
    await session.execute(
        update(Application)
        .where(
            Application.job_id.in_(select(Job.id).where(Job.company_id == target.id)),
            Application.user_id == acquirer.owner_id,
            Application.status == "pending",
        )
        .values(status="withdrawn")
    )
    jobs_transferred = await lifecycle.transfer_open_jobs(session, target, acquirer)

    # 4) Mark the offer accepted; void the target's other offers and share lots.
    offer_row.status = "accepted"
    await lifecycle.void_offers_involving(session, target)
    await lifecycle.close_funding_rounds(session, target)
    await lifecycle.void_share_listings(session, target)

    # 5) Lay off all of the target's employees (forfeiting unvested grants).
    employees_laid_off = await lifecycle.end_all_employment(session, target)

    # 6) The cap table was just cashed out, so the target's shares cease to
    #    exist (mirrors the bankruptcy path; keeps total_shares == Σ holdings).
    await lifecycle.wipe_holdings(session, target)

    # 7) The target ceases to exist.
    target.active = False

    return AcceptResult(
        acquirer_ticker=acquirer.ticker,
        target_ticker=target.ticker,
        amount=amount,
        payouts=payouts,
        treasury_absorbed=treasury_absorbed,
        jobs_transferred=jobs_transferred,
        employees_laid_off=employees_laid_off,
    )


# ---------------------------------------------------------------------------
# $decline — reject an offer
# ---------------------------------------------------------------------------

async def decline(
    session: AsyncSession,
    state: ServerState,
    target_owner_id: int,
    acquirer_ticker: str,
    target_ticker: str | None = None,
) -> None:
    """Decline an open offer (caller is the target owner)."""
    offer_row, acquirer, target = await _find_open_offer(
        session, state, target_owner_id, acquirer_ticker, target_ticker
    )
    offer_row.status = "declined"
    contact = await session.get(OfferContact, (acquirer.id, target.id))
    if contact is None:  # an offer from before contacts were kept
        contact = OfferContact(acquirer_id=acquirer.id, target_id=target.id)
        session.add(contact)
    # Later offers today have to beat this, so it is also the highest refused.
    contact.declined_day = state.game_day
    contact.declined_amount = offer_row.amount
