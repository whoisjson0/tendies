"""Shared company-lifecycle teardown helpers.

Both bankruptcy (the tick) and acquisition (a target dissolving into the
acquirer) tear a company down, and they must agree on the mechanics — what
happens to its employment, equity grants, open offers, jobs, and holdings. They
differ only in *which* steps apply:

* **Bankruptcy** (§9 step 5): treasury → pool, void offers and share lots,
  close jobs, wipe holdings, end employment, deactivate.
* **Acquisition** (§14): cap table already cashed out and treasury already
  transferred, so the target voids offers and share lots, ends employment
  (layoffs), forfeits unvested grants, transfers *open jobs* to the acquirer,
  then deactivates.

Centralizing the primitives keeps the two paths from drifting apart.
"""

from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import MAX_COMPANY_SHARES
from .errors import BadInput
from .formatting import fmt
from .models import (
    Application,
    Company,
    EquityGrant,
    Employment,
    FundingRound,
    Holding,
    Job,
    Offer,
    ShareListing,
)


async def end_all_employment(session: AsyncSession, company: Company) -> int:
    """End every employment at ``company``. Equity grants tied to those jobs are
    deleted (unvested shares forfeit; vested shares already live in holdings).
    Returns the number of employments ended."""
    emp_ids = (
        await session.execute(
            select(Employment.id).where(Employment.company_id == company.id)
        )
    ).scalars().all()
    if emp_ids:
        await session.execute(
            delete(EquityGrant).where(EquityGrant.employment_id.in_(emp_ids))
        )
        await session.execute(
            delete(Employment).where(Employment.id.in_(emp_ids))
        )
    return len(emp_ids)


async def void_offers_involving(session: AsyncSession, company: Company) -> None:
    """Void every open acquisition offer where ``company`` is acquirer or target."""
    await session.execute(
        update(Offer)
        .where(
            Offer.status == "open",
            (Offer.acquirer_id == company.id) | (Offer.target_id == company.id),
        )
        .values(status="void")
    )


async def close_jobs(
    session: AsyncSession, company: Company, job_id: int | None = None
) -> None:
    """Close ``company``'s job postings, or just one, and turn down whoever was
    still waiting to hear back. People already hired keep their jobs."""
    jobs = select(Job.id).where(Job.company_id == company.id)
    if job_id is not None:
        jobs = jobs.where(Job.id == job_id)
    await session.execute(
        update(Application)
        .where(Application.job_id.in_(jobs), Application.status == "pending")
        .values(status="rejected")
    )
    await session.execute(update(Job).where(Job.id.in_(jobs)).values(open=False))


async def require_share_room(session: AsyncSession, company: Company, extra: int) -> None:
    """Refuse to promise ``extra`` more shares if they could take the company
    past the limit once everything already granted has vested."""
    grants = await session.execute(
        select(EquityGrant.total_shares, EquityGrant.vested_shares)
        .join(Employment, EquityGrant.employment_id == Employment.id)
        .where(Employment.company_id == company.id)
    )
    promised = sum(max(0, total - vested) for total, vested in grants)
    if company.total_shares + promised + extra > MAX_COMPANY_SHARES:
        raise BadInput(
            f"That would take **{company.ticker}** past {fmt(MAX_COMPANY_SHARES)} shares, "
            "the most a company can have."
        )


async def close_funding_rounds(session: AsyncSession, company: Company) -> None:
    """Close fundraising when a company is being dissolved."""
    await session.execute(
        update(FundingRound)
        .where(FundingRound.company_id == company.id, FundingRound.status == "open")
        .values(status="closed")
    )


async def void_share_listings(session: AsyncSession, company: Company) -> None:
    """Void every open share lot in ``company``; its shares are about to vanish."""
    await session.execute(
        update(ShareListing)
        .where(ShareListing.company_id == company.id, ShareListing.status == "open")
        .values(status="void")
    )


async def wipe_holdings(session: AsyncSession, company: Company) -> None:
    """Destroy all equity in ``company`` (shares cease to exist).

    Zeros ``total_shares`` alongside deleting the holdings so the per-company
    invariant ``total_shares == Σ holdings`` stays true even for a dissolved
    company — both teardown paths (bankruptcy and acquisition) rely on this so
    no stale share count survives on a dead row.
    """
    await session.execute(
        delete(Holding).where(Holding.company_id == company.id)
    )
    company.total_shares = 0


async def transfer_open_jobs(
    session: AsyncSession, source: Company, dest: Company
) -> int:
    """Re-point ``source``'s open jobs to ``dest`` (acquisition: the acquirer
    absorbs the target's open positions / production capacity). Returns count."""
    job_ids = (
        await session.execute(
            select(Job.id).where(Job.company_id == source.id, Job.open == True)  # noqa: E712
        )
    ).scalars().all()
    if job_ids:
        await session.execute(
            update(Job).where(Job.id.in_(job_ids)).values(company_id=dest.id)
        )
    return len(job_ids)


async def cap_table(session: AsyncSession, company: Company) -> list[tuple[int, int]]:
    """The company's holders as ``[(user_id, shares), ...]`` (shares > 0),
    sorted by shares descending. The basis for every pro-rata payout."""
    rows = (
        await session.execute(
            select(Holding.user_id, Holding.shares)
            .where(Holding.company_id == company.id, Holding.shares > 0)
            .order_by(Holding.shares.desc())
        )
    ).all()
    return [(int(uid), int(sh)) for uid, sh in rows]
