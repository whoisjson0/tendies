"""Player-to-player share sales (§11): ``$sell``, ``$listings``, ``$buy``, ``$unlist``.

A seller offers one lot of existing shares at one total price; a buyer takes the
whole lot or leaves it. Shares only change hands, so ``company.total_shares``
never moves. Same contract as every service: mutate ORM objects, route money
through :mod:`tendies.money`, never commit, never import discord.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import lookups, money, valuation
from ..config import MAX_OPEN_LISTINGS
from ..errors import BadInput, InsufficientFunds, NotAllowed, NotFound
from ..formatting import fmt
from ..models import Company, Holding, ServerState, ShareListing
from .investment import require_accredited, require_business_day, require_positive_int64


@dataclass
class ListingView:
    """An open lot plus what a buyer needs to judge its price."""

    listing_id: int
    ticker: str
    company_name: str
    seller_id: int
    shares: int
    pct_of_company: float
    price: int
    #: nominal formula value of the lot, directly comparable to ``price``.
    worth: int


async def _shares_held(session: AsyncSession, company_id: int, user_id: int) -> int:
    holding = await session.get(Holding, (company_id, user_id))
    return int(holding.shares) if holding is not None else 0


async def _shares_listed(session: AsyncSession, company_id: int, user_id: int) -> int:
    return int(
        await session.scalar(
            select(func.coalesce(func.sum(ShareListing.shares), 0)).where(
                ShareListing.company_id == company_id,
                ShareListing.seller_id == user_id,
                ShareListing.status == "open",
            )
        )
        or 0
    )


async def _view(
    session: AsyncSession, state: ServerState, listing: ShareListing, company: Company
) -> ListingView:
    val = await valuation.company_valuation(session, state, company)
    return ListingView(
        listing_id=listing.id,
        ticker=company.ticker,
        company_name=company.name,
        seller_id=listing.seller_id,
        shares=listing.shares,
        pct_of_company=(
            listing.shares / company.total_shares * 100 if company.total_shares else 0.0
        ),
        price=listing.price,
        worth=valuation.lot_worth(val, listing.shares),
    )


async def _find_listing(
    session: AsyncSession, state: ServerState, listing_id: int
) -> tuple[ShareListing, Company]:
    """An *open* lot in this guild, with its company."""
    row = None
    if 0 < listing_id <= money.MAX_INT64:
        row = (
            await session.execute(
                select(ShareListing, Company)
                .join(Company, ShareListing.company_id == Company.id)
                .where(
                    ShareListing.id == listing_id,
                    ShareListing.guild_id == state.guild_id,
                    Company.guild_id == state.guild_id,
                )
            )
        ).first()
    if row is None:
        raise NotFound(f"There's no listing **#{listing_id}** here.")
    listing, company = row
    if listing.status != "open" or not company.active:
        reason = {"sold": "already sold", "cancelled": "already taken down"}.get(
            listing.status, "no longer valid"
        )
        raise NotFound(f"Listing **#{listing_id}** is {reason}.")
    return listing, company


# ---------------------------------------------------------------------------
# $sell — list a lot
# ---------------------------------------------------------------------------

@dataclass
class Position:
    ticker: str
    held: int
    #: shares already tied up in this player's open lots.
    listed: int


async def sellable_position(
    session: AsyncSession, state: ServerState, user_id: int, ticker: str
) -> Position:
    """What the user holds in ``ticker``; refuses if there's nothing to sell."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    held = await _shares_held(session, company.id, user_id)
    if held <= 0:
        raise BadInput(f"You don't hold any shares of **{company.ticker}**.")
    listed = await _shares_listed(session, company.id, user_id)
    return Position(ticker=company.ticker, held=held, listed=listed)


async def create_listing(
    session: AsyncSession,
    state: ServerState,
    seller_id: int,
    ticker: str,
    shares: int,
    price: int,
) -> ListingView:
    """Offer ``shares`` as one lot for ``price`` nuggies in total. Any day."""
    require_positive_int64(shares, "Share count")
    require_positive_int64(price, "Price")
    position = await sellable_position(session, state, seller_id, ticker)
    company = await lookups.get_company(session, state.guild_id, ticker)

    open_count = await session.scalar(
        select(func.count())
        .select_from(ShareListing)
        .where(
            ShareListing.guild_id == state.guild_id,
            ShareListing.seller_id == seller_id,
            ShareListing.status == "open",
        )
    )
    if (open_count or 0) >= MAX_OPEN_LISTINGS:
        raise BadInput(
            f"You already have {MAX_OPEN_LISTINGS} open listings. "
            f"Take one down first: open it from **Shares for sale** on **/market**."
        )

    if shares > position.held - position.listed:
        already = (
            f", {fmt(position.listed)} of them already listed" if position.listed else ""
        )
        raise BadInput(
            f"You hold {fmt(position.held)} **{company.ticker}** shares{already}, "
            f"so you can't list {fmt(shares)} more."
        )

    listing = ShareListing(
        guild_id=state.guild_id,
        company_id=company.id,
        seller_id=seller_id,
        shares=shares,
        price=price,
        status="open",
        listed_on=state.game_day,
    )
    session.add(listing)
    await session.flush()
    return await _view(session, state, listing, company)


# ---------------------------------------------------------------------------
# $listings — browse open lots
# ---------------------------------------------------------------------------

@dataclass
class ListingPage:
    rows: list[ListingView]
    page: int
    pages: int
    ticker: str | None


async def open_listing_count(session: AsyncSession, guild_id: int) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(ShareListing)
            .join(Company, ShareListing.company_id == Company.id)
            .where(
                ShareListing.guild_id == guild_id,
                ShareListing.status == "open",
                Company.active == True,  # noqa: E712
            )
        )
        or 0
    )


async def list_listings(
    session: AsyncSession,
    state: ServerState,
    *,
    ticker: str | None = None,
    page: int = 1,
    per_page: int = 10,
) -> ListingPage:
    """One page of open lots, newest first; ``page`` is clamped to what exists."""
    stmt = (
        select(ShareListing, Company)
        .join(Company, ShareListing.company_id == Company.id)
        .where(
            ShareListing.guild_id == state.guild_id,
            ShareListing.status == "open",
            Company.active == True,  # noqa: E712
        )
        .order_by(ShareListing.id.desc())
    )
    if ticker is not None:
        company = await lookups.get_company(
            session, state.guild_id, ticker, private_only=True
        )
        ticker = company.ticker
        stmt = stmt.where(ShareListing.company_id == company.id)
    rows = (await session.execute(stmt)).all()

    pages = max(1, (len(rows) + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    shown = rows[(page - 1) * per_page : page * per_page]
    return ListingPage(
        rows=[await _view(session, state, lot, company) for lot, company in shown],
        page=page,
        pages=pages,
        ticker=ticker,
    )


# ---------------------------------------------------------------------------
# $buy — take a lot
# ---------------------------------------------------------------------------

@dataclass
class PurchaseResult:
    listing: ListingView
    tax: int
    #: the buyer's whole position in the company after the purchase.
    buyer_shares: int
    buyer_pct: float


async def _check_purchase(
    session: AsyncSession, state: ServerState, buyer_id: int, listing_id: int
) -> tuple[ShareListing, Company]:
    """Every rule for buying a lot. Run for the preview and again to settle."""
    require_business_day(state)
    listing, company = await _find_listing(session, state, listing_id)
    if listing.seller_id == buyer_id:
        raise NotAllowed(
            f"Listing **#{listing.id}** is yours. You can take it down from "
            f"**Shares for sale** on **/market**."
        )
    # An owner buying back their own company isn't an outside investor.
    if company.owner_id != buyer_id:
        await require_accredited(session, state, buyer_id)
    if await _shares_held(session, company.id, listing.seller_id) < listing.shares:
        raise NotAllowed(
            f"The seller of **#{listing.id}** no longer holds those shares."
        )
    buyer = await money.get_or_create_user(session, state.guild_id, buyer_id)
    if buyer.wallet < listing.price:
        raise InsufficientFunds(
            f"That lot costs {fmt(listing.price)} nug and you have "
            f"{fmt(buyer.wallet)}."
        )
    return listing, company


async def get_listing(
    session: AsyncSession, state: ServerState, listing_id: int
) -> ListingView:
    """An open lot, for anyone looking at it."""
    listing, company = await _find_listing(session, state, listing_id)
    return await _view(session, state, listing, company)


async def preview_purchase(
    session: AsyncSession, state: ServerState, buyer_id: int, listing_id: int
) -> ListingView:
    listing, company = await _check_purchase(session, state, buyer_id, listing_id)
    return await _view(session, state, listing, company)


async def buy_listing(
    session: AsyncSession,
    state: ServerState,
    buyer_id: int,
    listing_id: int,
    *,
    min_worth: int = 0,
) -> PurchaseResult:
    """Settle a lot: buyer pays the seller, seller pays tax, shares move.

    Pass the previewed ``worth`` as ``min_worth``: an owner could otherwise
    empty the treasury with a dividend while the buyer is confirming.
    """
    listing, company = await _check_purchase(session, state, buyer_id, listing_id)
    view = await _view(session, state, listing, company)
    if view.worth < min_worth:
        raise BadInput(
            f"**{company.ticker}** dropped in value while you were deciding: "
            f"that lot now works out to {fmt(view.worth)} nug, not "
            f"{fmt(min_worth)}. Nothing was bought."
        )

    buyer = await money.get_or_create_user(session, state.guild_id, buyer_id)
    seller = await money.get_or_create_user(session, state.guild_id, listing.seller_id)
    tax = await money.settle_share_sale(
        session, state, buyer, seller, company, listing.price, state.game_day,
        note=f"listing {listing.id}",
    )

    seller_holding = await session.get(Holding, (company.id, listing.seller_id))
    seller_holding.shares -= listing.shares
    buyer_holding = await session.get(Holding, (company.id, buyer_id))
    if buyer_holding is None:
        buyer_holding = Holding(company_id=company.id, user_id=buyer_id, shares=0)
        session.add(buyer_holding)
    buyer_holding.shares += listing.shares
    listing.status = "sold"
    await session.flush()

    return PurchaseResult(
        listing=view,
        tax=tax,
        buyer_shares=int(buyer_holding.shares),
        buyer_pct=buyer_holding.shares / company.total_shares * 100,
    )


# ---------------------------------------------------------------------------
# $unlist — take a lot down
# ---------------------------------------------------------------------------

async def cancel_listing(
    session: AsyncSession,
    state: ServerState,
    actor_id: int,
    listing_id: int,
    *,
    manager: bool = False,
) -> ListingView:
    """Cancel an open lot. Manager authority is passed in by the command layer."""
    listing, company = await _find_listing(session, state, listing_id)
    if listing.seller_id != actor_id and not manager:
        raise NotAllowed("Only the seller or a Manager can take that listing down.")
    view = await _view(session, state, listing, company)
    listing.status = "cancelled"
    await session.flush()
    return view
