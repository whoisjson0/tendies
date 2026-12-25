"""Everything the home card shows, computed in one place. Read-only: looking at
your home card never creates a wallet, profile or shift row."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import config, gameday, money, valuation
from ..lookups import get_employment
from ..models import (
    Application,
    Company,
    Employment,
    Job,
    Offer,
    PlayerProfile,
    ServerState,
    Shift,
    User,
)
from . import acquisitions
from . import companies as companies_mod


@dataclass(frozen=True)
class HomeJob:
    title: str
    company_name: str
    ticker: str
    daily_wage: int
    is_state: bool


@dataclass(frozen=True)
class OwnedCompany:
    ticker: str
    name: str
    treasury: int
    workers_in: int
    workers_total: int
    open_jobs: int
    pending_applicants: int
    pending_offers: int
    acceptable_offers: int  # the ones that could be accepted right now
    insolvent_days: int


@dataclass(frozen=True)
class Goal:
    label: str
    current: int
    target: int


@dataclass(frozen=True)
class HomeView:
    wallet: int  # nominal, what commands accept
    net_worth: float  # real, as on the leaderboard
    job: HomeJob | None
    clocked_in: bool
    streak: int  # 0 once a business day was missed
    next_bonus: tuple[int, int] | None  # (days still to go, gross amount)
    weekend: bool
    shift_ready: bool
    shift_result_tip: int | None  # gross tip if today's shift is done
    owned: tuple[OwnedCompany, ...]
    goal: Goal | None
    next_action: str


async def _count(session: AsyncSession, stmt) -> int:
    return int(await session.scalar(stmt) or 0)


async def _owned_company(
    session: AsyncSession, state: ServerState, company: Company
) -> OwnedCompany:
    workers = select(func.count()).select_from(Employment).where(
        Employment.company_id == company.id
    )
    return OwnedCompany(
        ticker=company.ticker,
        name=company.name,
        treasury=company.treasury,
        workers_in=await _count(
            session, workers.where(Employment.clocked_in == True)  # noqa: E712
        ),
        workers_total=await _count(session, workers),
        open_jobs=await _count(session, select(func.count()).select_from(Job).where(
            Job.company_id == company.id, Job.open == True  # noqa: E712
        )),
        pending_applicants=await _count(
            session,
            select(func.count())
            .select_from(Application)
            .join(Job, Application.job_id == Job.id)
            .where(
                Job.company_id == company.id,
                Application.status == "pending",
                Application.user_id != company.owner_id,
            ),
        ),
        pending_offers=await _count(session, select(func.count()).select_from(Offer).where(
            Offer.target_id == company.id, Offer.status == "open"
        )),
        acceptable_offers=await acquisitions.count_acceptable(session, state, company),
        insolvent_days=company.insolvent_days,
    )


async def _has_hireable_applicant(
    session: AsyncSession, state: ServerState, owner_id: int, company_ids: list[int]
) -> bool:
    """Is anyone waiting who could be hired right now? Someone who has since
    taken another job can't be, and nor can the owner, so they don't count."""
    employed = (
        select(Employment.user_id)
        .join(Company, Employment.company_id == Company.id)
        .where(Company.guild_id == state.guild_id)
    )
    found = await session.scalar(
        select(Application.id)
        .join(Job, Application.job_id == Job.id)
        .where(
            Job.company_id.in_(company_ids),
            Job.open == True,  # noqa: E712
            Application.status == "pending",
            Application.user_id != owner_id,
            Application.user_id.not_in(employed),
        )
        .limit(1)
    )
    return found is not None


async def _goal(
    session: AsyncSession,
    state: ServerState,
    user_id: int,
    wallet: int,
    companies: list[Company],
) -> Goal | None:
    """Cover payroll at a company that is failing, else save for the next
    founding fee. ``current`` stops at ``target`` so it always fits a bar."""
    for company in sorted(companies, key=lambda c: (-c.insolvent_days, c.ticker)):
        if company.insolvent_days <= 0:
            break
        payroll = await money.exact_sum(
            session,
            select(Employment.daily_wage).where(
                Employment.company_id == company.id
            ),
        )
        if company.treasury < payroll:
            return Goal(f"Cover a day's wages at {company.ticker}", company.treasury, payroll)

    fee, _ = await companies_mod.founding_fee(session, state, user_id)
    if not 0 < fee <= money.MAX_INT64:
        return None
    label = "Start another company" if companies else "Start a company"
    return Goal(label, min(wallet, fee), fee)


async def player_home(
    session: AsyncSession, state: ServerState, user_id: int
) -> HomeView:
    """Build the home card for one player.

    ``next_action`` is the first of these that applies:

    1. ``clock_in``: employed, a weekday, not clocked in.
    2. ``work_shift``: clocked in, today's shift not played.
    3. ``answer_offer``: a bid for a company they own that they could accept
       right now. Their own day comes first, so a joke bid can't take it over.
    4. ``review_applicants``: someone they could hire right now is waiting.
    5. ``find_job``: no job and no company. Owners may live off their company.
    6. ``weekend_gig``: the weekend, today's gig not played.
    7. ``found_company``: owns none and can afford the fee.
    8. ``post_job``: a company of theirs has no open jobs and no workers.
    9. ``done``: nothing left today.
    """
    today = state.game_day
    weekend = gameday.is_weekend(today)
    last_business_day = gameday.business_days_before(today, 1)

    user = await session.get(User, (state.guild_id, user_id))
    wallet = user.wallet if user else 0
    worth = await valuation.net_worth(session, state, user_id)

    job: HomeJob | None = None
    employment = await get_employment(session, state.guild_id, user_id)
    if employment is not None:
        employer = await session.get(Company, employment.company_id)
        role = await session.get(Job, employment.job_id)
        job = HomeJob(
            title=role.title,
            company_name=employer.name,
            ticker=employer.ticker,
            daily_wage=employment.daily_wage,
            is_state=employer.is_state,
        )
    clocked_in = employment is not None and employment.clocked_in

    profile = await session.get(PlayerProfile, (state.guild_id, user_id))
    streak = claimed = 0
    if profile is not None:
        claimed = profile.milestone_claimed
        if profile.last_clockin_day in (today, last_business_day):
            streak = profile.clockin_streak
    # A bonus the pool couldn't cover is retried at the next clock-in: 1 day.
    next_bonus = next(
        (
            (max(1, days - streak), amount)
            for days, amount in config.STREAK_MILESTONES
            if days > claimed
        ),
        None,
    )

    shift = await session.get(Shift, (state.guild_id, user_id, today))
    played = shift is not None and shift.choice is not None
    shift_ready = not played and (weekend or clocked_in)

    companies = await companies_mod.owned_companies(session, state, user_id)
    owned = tuple([await _owned_company(session, state, c) for c in companies])

    if job is not None and not weekend and not clocked_in:
        next_action = "clock_in"
    elif shift_ready and not weekend:
        next_action = "work_shift"
    elif any(c.acceptable_offers for c in owned):
        next_action = "answer_offer"
    elif await _has_hireable_applicant(session, state, user_id, [c.id for c in companies]):
        next_action = "review_applicants"
    elif job is None and not owned:
        next_action = "find_job"
    elif shift_ready:
        next_action = "weekend_gig"
    elif not owned and wallet >= state.base_founding_fee:
        next_action = "found_company"
    elif any(not c.open_jobs and not c.workers_total for c in owned):
        next_action = "post_job"
    else:
        next_action = "done"

    return HomeView(
        wallet=wallet,
        net_worth=worth.total,
        job=job,
        clocked_in=clocked_in,
        streak=streak,
        next_bonus=next_bonus,
        weekend=weekend,
        shift_ready=shift_ready,
        shift_result_tip=shift.tip_gross if played else None,
        owned=owned,
        goal=await _goal(session, state, user_id, wallet, companies),
        next_action=next_action,
    )
