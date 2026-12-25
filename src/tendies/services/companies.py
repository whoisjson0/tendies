"""Companies & jobs service (SLICE B, DESIGN §8/§9).

Founding a private company, inspecting it, posting jobs, reviewing applicants,
and hiring / firing. Every money movement flows through :mod:`tendies.money`
and every teardown through :mod:`tendies.lifecycle`; this module only mutates
ORM objects and never commits (the caller's session context does that). User
errors are raised as :class:`~tendies.errors.GameError` subclasses with
player-facing messages.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import lifecycle, lookups, money
from .. import valuation as valuation_mod
from ..config import (
    DEFAULT_PRODUCTIVITY,
    INDUSTRIES,
    MAX_DAILY_WAGE,
    MAX_GRANT_VEST_DAYS,
    MAX_JOB_GRANT_FRACTION,
    MIN_GRANT_VEST_DAYS,
    SHARES_AT_FOUNDING,
    normalize_industry,
)
from ..errors import BadInput, GameError, InsufficientFunds, NotAllowed, NotFound
from ..formatting import fmt, safe
from ..models import (
    Application,
    Company,
    Employment,
    EquityGrant,
    Holding,
    Job,
    ServerState,
)
from ..valuation import CompanyValuation


# ---------------------------------------------------------------------------
# Founding
# ---------------------------------------------------------------------------

#: What the ``name`` and ``title`` columns hold.
MAX_NAME_LENGTH = 128


@dataclass
class FoundResult:
    company: Company
    fee: int
    companies_owned_after: int


def _valid_ticker(ticker: str) -> str | None:
    """Normalize + validate a ticker. Returns the UPPERCASE ticker or ``None``."""
    t = (ticker or "").strip().upper()
    if not (1 <= len(t) <= 4) or not t.isalnum():
        return None
    return t


async def found_company(
    session: AsyncSession,
    state: ServerState,
    owner_id: int,
    ticker: str,
    name: str,
    industry: str,
) -> FoundResult:
    """Create a private company owned by ``owner_id`` and mint its founding
    shares (100% to the founder). Charges the scaling founding fee to the pool.
    """
    ticker_norm = _valid_ticker(ticker)
    if ticker_norm is None:
        raise BadInput(
            "A ticker is 1 to 4 letters or numbers, like `MOON`."
        )

    name_clean = (name or "").strip()
    if not name_clean:
        raise BadInput("Your company needs a name.")
    if len(name_clean) > MAX_NAME_LENGTH:
        raise BadInput(f"Keep the name to {MAX_NAME_LENGTH} characters.")

    industry_norm = normalize_industry(industry)
    if industry_norm is None:
        raise BadInput(
            f"I don't know the industry **{safe(industry, 40)}**. Pick one of: "
            f"{', '.join(INDUSTRIES)}."
        )

    # Ticker must be unique per server, active or not.
    existing = (
        await session.execute(
            select(Company).where(
                Company.guild_id == state.guild_id,
                func.upper(Company.ticker) == ticker_norm,
            )
        )
    ).scalars().first()
    if existing is not None:
        raise BadInput(f"**{ticker_norm}** is taken. Try another ticker.")

    fee, owned = await founding_fee(session, state, owner_id)
    if fee > money.MAX_INT64:
        raise BadInput("The founding fee is too large to store safely.")

    user = await money.get_or_create_user(session, state.guild_id, owner_id)
    if user.wallet < fee:
        raise InsufficientFunds(
            f"Starting your {_ordinal(owned + 1)} company costs **{fmt(fee)} nug** "
            f"and you have **{fmt(user.wallet)}**."
        )

    await money.charge_fee(
        session,
        state,
        user,
        fee,
        state.game_day,
        note=f"founding {ticker_norm}",
    )

    company = Company(
        guild_id=state.guild_id,
        ticker=ticker_norm,
        name=name_clean,
        owner_id=user.user_id,
        industry=industry_norm,
        treasury=0,
        total_shares=SHARES_AT_FOUNDING,
        is_state=False,
        active=True,
    )
    session.add(company)
    await session.flush()

    session.add(
        Holding(
            company_id=company.id,
            user_id=user.user_id,
            shares=SHARES_AT_FOUNDING,
        )
    )
    await session.flush()

    return FoundResult(
        company=company,
        fee=fee,
        companies_owned_after=owned + 1,
    )


async def owned_companies(
    session: AsyncSession, state: ServerState, user_id: int
) -> list[Company]:
    """The active companies this player runs, oldest first."""
    return list((
        await session.execute(
            select(Company)
            .where(
                Company.guild_id == state.guild_id,
                Company.owner_id == user_id,
                Company.is_state == False,  # noqa: E712
                Company.active == True,  # noqa: E712
            )
            .order_by(Company.id)
        )
    ).scalars())


async def founding_fee(
    session: AsyncSession, state: ServerState, user_id: int
) -> tuple[int, int]:
    """``(what the next company costs this player, how many they run now)``."""
    owned = len(await owned_companies(session, state, user_id))
    return int(state.base_founding_fee * (state.fee_multiplier ** owned)), owned


def _ordinal(n: int) -> str:
    """1 -> '1st', 2 -> '2nd', 11 -> '11th', etc."""
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


# ---------------------------------------------------------------------------
# Company detail
# ---------------------------------------------------------------------------

@dataclass
class CompanyDetail:
    company: Company
    cap_table: list[tuple[int, int]]
    clocked_in: int
    total_employees: int
    valuation: "CompanyValuation | None"  # None for state companies


async def company_detail(
    session: AsyncSession, state: ServerState, ticker: str
) -> CompanyDetail:
    """Assemble the full picture for ``$company`` (DESIGN §8)."""
    company = await lookups.get_company(session, state.guild_id, ticker)

    cap = await lifecycle.cap_table(session, company)

    total_employees = int(
        await session.scalar(
            select(func.count())
            .select_from(Employment)
            .where(Employment.company_id == company.id)
        )
        or 0
    )
    clocked_in = int(
        await session.scalar(
            select(func.count())
            .select_from(Employment)
            .where(
                Employment.company_id == company.id,
                Employment.clocked_in == True,  # noqa: E712
            )
        )
        or 0
    )

    valuation: CompanyValuation | None = None
    if not company.is_state:
        valuation = await valuation_mod.company_valuation(session, state, company)

    return CompanyDetail(
        company=company,
        cap_table=cap,
        clocked_in=clocked_in,
        total_employees=total_employees,
        valuation=valuation,
    )


# ---------------------------------------------------------------------------
# Posting jobs
# ---------------------------------------------------------------------------

async def post_job(
    session: AsyncSession,
    state: ServerState,
    owner_id: int,
    ticker: str,
    title: str,
    description: str,
    daily_wage: int,
    equity_shares: int,
    vest_days: int,
) -> Job:
    """Owner posts a new open job at their private company."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)

    title_clean = (title or "").strip()
    if not title_clean:
        raise BadInput("A job needs a title.")
    if len(title_clean) > MAX_NAME_LENGTH:
        raise BadInput(f"Keep the job title to {MAX_NAME_LENGTH} characters.")

    if isinstance(daily_wage, bool) or not isinstance(daily_wage, int) or daily_wage <= 0:
        raise BadInput("The daily wage has to be a whole number above zero.")
    if daily_wage > MAX_DAILY_WAGE:
        raise BadInput(f"The most a job can pay is {fmt(MAX_DAILY_WAGE)} nug a day.")
    if isinstance(equity_shares, bool) or not isinstance(equity_shares, int) or equity_shares < 0:
        raise BadInput("Shares have to be a whole number, or 0 for none.")
    if equity_shares > money.MAX_INT64:
        raise BadInput("That many shares is too large to store safely.")
    if isinstance(vest_days, bool) or not isinstance(vest_days, int):
        raise BadInput("Days to earn the shares has to be a whole number.")
    if equity_shares > 0 and vest_days <= 0:
        raise BadInput("If the job comes with shares, say how many workdays it takes to earn them.")
    if equity_shares > 0:
        # §10: a grant dilutes every existing shareholder, so one posting can
        # only ever hand out a slice of the current cap table, and it has to
        # vest over enough closes that investors can react.
        max_grant = int(company.total_shares * MAX_JOB_GRANT_FRACTION)
        if equity_shares > max_grant:
            raise BadInput(
                f"One job can't give away more than {MAX_JOB_GRANT_FRACTION:.0%} of "
                f"**{company.ticker}**. That's {fmt(max_grant)} shares and you put "
                f"{fmt(equity_shares)}."
            )
        if vest_days < MIN_GRANT_VEST_DAYS:
            raise BadInput(
                f"Shares have to take at least {MIN_GRANT_VEST_DAYS} workdays to earn."
            )
        if vest_days > MAX_GRANT_VEST_DAYS:
            raise BadInput(
                f"Shares can take at most {fmt(MAX_GRANT_VEST_DAYS)} workdays to earn."
            )
        await lifecycle.require_share_room(session, company, equity_shares)

    stored_equity = equity_shares if equity_shares > 0 else None
    stored_vest = vest_days if equity_shares > 0 else None

    job = Job(
        company_id=company.id,
        title=title_clean,
        description=(description or "").strip(),
        daily_wage=int(daily_wage),
        productivity=DEFAULT_PRODUCTIVITY,
        equity_shares=stored_equity,
        vest_days=stored_vest,
        open=True,
    )
    session.add(job)
    await session.flush()
    return job


@dataclass
class OpenJob:
    job_id: int
    title: str
    daily_wage: int
    applicants: int


async def open_jobs(
    session: AsyncSession, state: ServerState, owner_id: int, ticker: str
) -> list[OpenJob]:
    """The company's open postings and how many people wait on each (owner-only)."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)
    rows = await session.execute(
        select(Job, func.count(Application.id))
        .outerjoin(
            Application,
            (Application.job_id == Job.id) & (Application.status == "pending"),
        )
        .where(Job.company_id == company.id, Job.open == True)  # noqa: E712
        .group_by(Job.id)
        .order_by(Job.id)
    )
    return [OpenJob(job.id, job.title, job.daily_wage, n) for job, n in rows]


async def close_job(
    session: AsyncSession, state: ServerState, owner_id: int, ticker: str, job_id: int
) -> OpenJob:
    """Take a posting down (owner-only). Nobody new can apply, whoever was
    waiting is turned down, and people already hired from it stay."""
    found = next(
        (j for j in await open_jobs(session, state, owner_id, ticker) if j.job_id == job_id),
        None,
    )
    if found is None:
        raise NotFound("That job is already down.")
    company = await lookups.get_company(session, state.guild_id, ticker)
    await lifecycle.close_jobs(session, company, job_id)
    return found


# ---------------------------------------------------------------------------
# Applicants
# ---------------------------------------------------------------------------

@dataclass
class ApplicantInfo:
    application_id: int
    user_id: int
    job_id: int
    job_title: str
    net_worth: float
    current_label: str


async def _current_label(
    session: AsyncSession, state: ServerState, user_id: int
) -> str:
    """The user's current job as ``Title @ Company``, or ``unemployed``."""
    emp = await lookups.get_employment(session, state.guild_id, user_id)
    if emp is None:
        return "unemployed"
    job = await session.get(Job, emp.job_id)
    company = await session.get(Company, emp.company_id)
    title = job.title if job is not None else "Worker"
    name = company.name if company is not None else "?"
    return f"{title} @ {name}"


async def list_applicants(
    session: AsyncSession, state: ServerState, owner_id: int, ticker: str
) -> list[ApplicantInfo]:
    """Pending applications across all of the company's jobs (owner-only),
    in stable application-id order."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)

    rows = (
        await session.execute(
            select(Application, Job.title)
            .join(Job, Application.job_id == Job.id)
            .where(
                Job.company_id == company.id,
                Application.status == "pending",
                Application.user_id != company.owner_id,
            )
            .order_by(Application.id.asc())
        )
    ).all()

    # Compute net worth once over the shared price map.
    price_map = await valuation_mod.valuation_map(session, state)

    result: list[ApplicantInfo] = []
    for application, job_title in rows:
        nw = await valuation_mod.net_worth(
            session, state, application.user_id, price_map=price_map
        )
        label = await _current_label(session, state, application.user_id)
        result.append(
            ApplicantInfo(
                application_id=application.id,
                user_id=application.user_id,
                job_id=application.job_id,
                job_title=job_title,
                net_worth=nw.total,
                current_label=label,
            )
        )
    return result


@dataclass
class ApplicationView:
    application_id: int
    ticker: str
    company_name: str
    owner_id: int
    user_id: int
    job_title: str
    daily_wage: int
    status: str


async def get_application(
    session: AsyncSession, state: ServerState, application_id: int
) -> ApplicationView:
    """One application in this guild, whatever its status."""
    row = None
    if 0 < application_id <= money.MAX_INT64:
        row = (
            await session.execute(
                select(Application, Job, Company)
                .join(Job, Application.job_id == Job.id)
                .join(Company, Job.company_id == Company.id)
                .where(
                    Application.id == application_id,
                    Company.guild_id == state.guild_id,
                    Company.is_state == False,  # noqa: E712
                )
            )
        ).first()
    if row is None:
        raise NotFound("That application isn't around any more.")
    application, job, company = row
    return ApplicationView(
        application_id=application.id, ticker=company.ticker,
        company_name=company.name, owner_id=company.owner_id,
        user_id=application.user_id, job_title=job.title,
        daily_wage=job.daily_wage, status=application.status,
    )


async def jobs_applied_to(session: AsyncSession, user_id: int) -> set[int]:
    """Jobs this player is waiting to hear back about."""
    return set((await session.execute(
        select(Application.job_id).where(
            Application.user_id == user_id, Application.status == "pending"
        )
    )).scalars())


async def pending_application_id(
    session: AsyncSession, job_id: int, user_id: int
) -> int | None:
    return await session.scalar(
        select(Application.id).where(
            Application.job_id == job_id,
            Application.user_id == user_id,
            Application.status == "pending",
        )
    )


def _require_pending(application: Application | ApplicationView) -> None:
    if application.status != "pending":
        outcome = {"accepted": "already hired", "rejected": "already turned down"}.get(
            application.status, "withdrawn"
        )
        raise BadInput(f"That application is no longer pending: {outcome}.")


async def pass_on(
    session: AsyncSession, state: ServerState, owner_id: int, application_id: int
) -> ApplicationView:
    """Turn an applicant down (owner-only). They may apply again."""
    view = await get_application(session, state, application_id)
    company = await lookups.get_company(
        session, state.guild_id, view.ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)
    _require_pending(view)
    application = await session.get(Application, application_id)
    application.status = "rejected"
    await session.flush()
    return view


# ---------------------------------------------------------------------------
# Hiring
# ---------------------------------------------------------------------------

@dataclass
class HireResult:
    user_id: int
    job_title: str
    daily_wage: int
    equity_shares: int
    vest_days: int


async def hire(
    session: AsyncSession,
    state: ServerState,
    owner_id: int,
    ticker: str,
    application_id: int,
) -> HireResult:
    """Accept an application and start the employee (owner-only). Snapshots wage
    + productivity from the job and opens an equity grant if the job carries one."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)

    application = await session.get(Application, application_id)
    if application is None:
        raise NotFound("That application isn't around any more.")
    _require_pending(application)

    job = await session.get(Job, application.job_id)
    if job is None or job.company_id != company.id:
        raise NotFound(f"That application isn't for **{company.ticker}**.")
    if not job.open:
        raise BadInput(f"The **{safe(job.title)}** role is closed.")

    # An owner can't be their own employee (self-dealt grant + company-funded
    # wage). Mirrored in ``employment.apply_to_job`` so neither path admits it.
    if application.user_id == company.owner_id:
        raise BadInput(
            f"You own **{company.ticker}**, so you can't hire yourself."
        )

    # The applicant must be currently unemployed.
    existing = await lookups.get_employment(session, state.guild_id, application.user_id)
    if existing is not None:
        raise GameError(
            "They already have a job. They have to quit it before you can hire them."
        )

    # Several people can be hired for one posting, so its own check isn't enough.
    if job.equity_shares:
        await lifecycle.require_share_room(session, company, int(job.equity_shares))

    employment = Employment(
        company_id=company.id,
        user_id=application.user_id,
        job_id=job.id,
        daily_wage=job.daily_wage,
        productivity=job.productivity,
        clocked_in=False,
        hired_at=state.game_day,
    )
    session.add(employment)
    await session.flush()

    application.status = "accepted"

    equity_shares = 0
    vest_days = 0
    if job.equity_shares:
        equity_shares = int(job.equity_shares)
        vest_days = int(job.vest_days)
        session.add(
            EquityGrant(
                employment_id=employment.id,
                total_shares=equity_shares,
                vest_days=vest_days,
                days_elapsed=0,
                vested_shares=0,
                daily_vest=equity_shares / vest_days,
            )
        )
        await session.flush()

    return HireResult(
        user_id=application.user_id,
        job_title=job.title,
        daily_wage=int(job.daily_wage),
        equity_shares=equity_shares,
        vest_days=vest_days,
    )


# ---------------------------------------------------------------------------
# Firing
# ---------------------------------------------------------------------------

@dataclass
class StaffInfo:
    user_id: int
    title: str
    daily_wage: int
    clocked_in: bool


async def list_staff(
    session: AsyncSession, state: ServerState, owner_id: int, ticker: str
) -> list[StaffInfo]:
    """Everyone on the payroll (owner-only), longest-serving first."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)
    rows = await session.execute(
        select(Employment, Job.title)
        .join(Job, Employment.job_id == Job.id)
        .where(Employment.company_id == company.id)
        .order_by(Employment.id)
    )
    return [
        StaffInfo(emp.user_id, title, emp.daily_wage, emp.clocked_in)
        for emp, title in rows
    ]


async def fire(
    session: AsyncSession,
    state: ServerState,
    owner_id: int,
    ticker: str,
    target_user_id: int,
) -> None:
    """Owner ends a target's employment at this company. Deletes the employment
    and its equity grant (vested shares already live in holdings; unvested are
    forfeit via the cascade)."""
    company = await lookups.get_company(
        session, state.guild_id, ticker, private_only=True
    )
    lookups.require_owner(company, owner_id)

    employment = (
        await session.execute(
            select(Employment).where(
                Employment.company_id == company.id,
                Employment.user_id == target_user_id,
            )
        )
    ).scalars().first()
    if employment is None:
        raise NotFound(
            f"They don't work at **{company.ticker}**."
        )

    if employment.clocked_in:
        raise NotAllowed(
            "They're clocked in today, so they get paid for it first. You can let "
            "them go once the day closes."
        )

    await session.delete(employment)
    await session.flush()


@dataclass
class PromoteResult:
    ticker: str
    company_name: str
    user_id: int
    old_wage: int
    new_wage: int
    pct: float


async def promote(
    session: AsyncSession,
    state: ServerState,
    owner_id: int,
    target_user_id: int,
    pct: float,
) -> PromoteResult:
    """Give an employee a raise of ``pct`` percent on their daily wage.

    The company is resolved from the target's (single) employment, and the
    caller must own it. Only the wage changes — future payroll is paid from the
    treasury at the new rate from the next close. Raises are positive; the new
    wage must round up to a real increase.
    """
    if not math.isfinite(pct) or pct <= 0:
        raise BadInput("A raise has to be above zero. `10` means 10% more.")
    if pct > 1000:
        raise BadInput("That's an absurd raise. The most you can give at once is 1000%.")

    employment = await lookups.get_employment(session, state.guild_id, target_user_id)
    if employment is None:
        raise NotFound("They don't have a job, so there's nothing to raise.")

    company = await session.get(Company, employment.company_id)
    if company is None or company.is_state:
        raise NotAllowed("State wages are fixed. You can only give raises at your own company.")
    lookups.require_owner(company, owner_id)

    old_wage = employment.daily_wage
    new_wage = int(round(old_wage * (1 + pct / 100)))
    if new_wage > MAX_DAILY_WAGE:
        raise BadInput(f"The most a job can pay is {fmt(MAX_DAILY_WAGE)} nug a day.")
    if new_wage <= old_wage:
        raise BadInput(
            "That raise rounds down to nothing at this wage. Make it bigger."
        )
    employment.daily_wage = new_wage
    await session.flush()

    return PromoteResult(
        ticker=company.ticker,
        company_name=company.name,
        user_id=target_user_id,
        old_wage=old_wage,
        new_wage=new_wage,
        pct=pct,
    )
