"""Starting a company, running it, and buying each other's."""

from __future__ import annotations

from sqlalchemy import select

from .. import config, emojis, lookups
from ..discordutil import embed, mention, parse_amount, parse_percent, plain, safe
from ..errors import BadInput, GameError, InsufficientFunds, NotAllowed
from ..formatting import count, fmt
from ..models import Company, Job, User
from ..services import acquisitions, companies, investment
from . import text
from .core import (
    DANGER, PRIMARY, SECONDARY, SUCCESS, Act, Card, Choice, Form, Result, action,
    choice_field, confirm, number, page_arg, pager, pick, tap, text_field,
)

APPLICANTS_PER_PAGE = 3
STAFF_PER_PAGE = 15
HOLDERS_SHOWN = 5
JOBS_SHOWN = 8


def industry_label(industry: str) -> str:
    return f"{emojis.industry(industry)} {industry.capitalize()}"


def _industries() -> list[Choice]:
    return [Choice(name.capitalize(), name) for name in config.INDUSTRIES]


def whole_number(raw: str, what: str) -> int:
    """A whole number that may be left out, tolerating thousands separators."""
    cleaned = (raw or "").replace(",", "").replace("_", "").strip()
    if not cleaned:
        return 0
    if not (cleaned.isascii() and cleaned.isdigit()):
        raise BadInput(f"{what} has to be a whole number, and I got **{safe(raw, 40)}**.")
    return int(cleaned)


# ---------------------------------------------------------------------------
# Starting one
# ---------------------------------------------------------------------------

@action("found", form=True)
async def found_form(act: Act) -> Form:
    async with act.economy() as (session, state):
        fee, owned = await companies.founding_fee(session, state, act.user_id)
        user = await session.get(User, (state.guild_id, act.user_id))
    wallet = user.wallet if user else 0
    if wallet < fee:
        raise InsufficientFunds(
            f"Starting {'another' if owned else 'a'} company costs **{fmt(fee)} nug** and "
            f"you have **{fmt(wallet)}**. Your **/play** card shows how close you are."
        )
    return Form(
        "Start a company", "found", found,
        note=f"This costs **{fmt(fee)} nug**. You have {fmt(wallet)}. You'll own all of it.",
        name=text_field("Name", example="Moon Mining", max_length=50),
        ticker=text_field("Ticker", hint="1 to 4 letters or numbers. Everyone will call it this.",
                          example="MOON", max_length=4),
        industry=choice_field("What does it do?", _industries(),
                              hint="The news moves one industry at a time."),
    )


async def found(act: Act, name: str, ticker: str, industry: str) -> Result:
    async with act.economy() as (session, state):
        result = await companies.found_company(
            session, state, act.user_id, ticker, name, industry
        )
        company = result.company
        name, ticker, industry = company.name, company.ticker, company.industry
    news = Card(embed(
        f"{emojis.FACTORY} {safe(name)} ({ticker}) is open for business",
        f"{mention(act.user_id)} started a company in {industry_label(industry)} and owns "
        "100% of it.",
    ), items=[tap(f"Look at {ticker}", "co", ticker), tap("Play", "play")])
    card = await company_card(
        act, ticker,
        note=f"**{safe(name)}** is yours. It cost {fmt(result.fee)} nug. "
             "Next, post a job so someone can work there.",
    )
    return Result(card, public=news)


# ---------------------------------------------------------------------------
# The company card
# ---------------------------------------------------------------------------

@action("co")
async def show_company(act: Act, ticker: str | None = None) -> Card:
    if ticker is not None:
        return await company_card(act, ticker)
    async with act.economy() as (session, state):
        mine = [co.ticker for co in await companies.owned_companies(session, state, act.user_id)]
    if not mine:
        return Card(
            embed(f"{emojis.FACTORY} No company yet",
                  "You don't own a company. Start one, or look around the market."),
            items=[tap("Start a company", "found", style=PRIMARY), tap("Market", "market"),
                   tap("Back to your card", "home")],
        )
    return await company_card(act, mine[0])


async def company_card(act: Act, ticker: str, *, note: str | None = None) -> Card:
    async with act.economy() as (session, state):
        detail = await companies.company_detail(session, state, ticker)
        company, valuation = detail.company, detail.valuation
        mine = await companies.owned_companies(session, state, act.user_id)
        is_owner = company.owner_id == act.user_id
        open_jobs = (await session.scalars(
            select(Job).where(Job.company_id == company.id, Job.open == True)  # noqa: E712
            .order_by(Job.id)
        )).all()
        round_ = next((r for r in await investment.open_rounds(session, state)
                       if r.ticker == company.ticker), None)
        applicants, offers = [], []
        if is_owner:
            applicants = await companies.list_applicants(
                session, state, act.user_id, company.ticker
            )
            offers = await acquisitions.inbound_offers(
                session, state, act.user_id, target_ticker=company.ticker
            )
        inflation = text.inflation_note(state)

    ticker = company.ticker
    lines = [note, ""] if note else []
    lines.append(f"{industry_label(company.industry)} · owned by "
                 + ("the state" if company.is_state else mention(company.owner_id)))
    if valuation is not None:
        lines.append(f"In the bank: **{fmt(company.treasury)} nug**")
    lines.append(f"Working today: {detail.clocked_in} of {detail.total_employees}")
    if valuation is not None:
        lines.append(f"Brings in about {fmt(valuation.avg_daily_revenue)} nug a workday")
        lines.append(f"Worth about **{fmt(valuation.real_value)} nug**, "
                     f"{valuation.share_price:,.2f} a share")
        holders = [
            f"{mention(uid)} {text.pct(shares / company.total_shares * 100)}"
            for uid, shares in detail.cap_table[:HOLDERS_SHOWN]
        ]
        if len(detail.cap_table) > HOLDERS_SHOWN:
            holders.append(f"{len(detail.cap_table) - HOLDERS_SHOWN} more")
        lines.append("Shareholders: " + ", ".join(holders))
    if company.insolvent_days:
        lines.append(
            f"⚠️ It couldn't cover wages {count(company.insolvent_days, 'day')} running. "
            f"At {config.INSOLVENCY_GRACE_DAYS} it goes bankrupt."
        )
    lines += ["", "**Open jobs**" if open_jobs else "No open jobs right now."]
    for job in open_jobs[:JOBS_SHOWN]:
        lines.append(f"**{safe(job.title)}**, {fmt(job.daily_wage)} nug a day")
        if job.description:
            lines.append(f"-# {safe(job.description, 80)}")
    if len(open_jobs) > JOBS_SHOWN:
        lines.append(f"and {len(open_jobs) - JOBS_SHOWN} more")
    if round_ is not None:
        lines += ["", f"**Raising money:** {fmt(round_.amount)} nug for {round_.equity_pct:g}%, "
                      f"{fmt(round_.remaining)} to go"]
    if offers:
        lines += ["", "**Buyout offers**"]
        lines += [f"**{o.acquirer_ticker}** offers {fmt(o.amount)} nug" for o in offers[:5]]
    if inflation and valuation is not None:
        lines += ["", f"-# {inflation}"]

    items = []
    if is_owner:
        if offers:
            items.append(tap(f"Buyout offers ({len(offers)})", "offers", ticker,
                             style=PRIMARY, row=0))
        items.append(tap("Post a job", "postjob", ticker, row=0,
                         style=PRIMARY if not open_jobs else SECONDARY))
        items.append(tap(f"Applicants ({len(applicants)})", "applicants", 1, ticker, row=0,
                         style=PRIMARY if applicants else SECONDARY))
        items.append(tap("Staff", "staff", 1, ticker, row=0))
        if open_jobs:
            items.append(tap("Take down a job", "closejob", 1, ticker, row=0))
        items.append(tap("Add money", "deposit", ticker, row=1))
        items.append(
            tap("Close the round", "endround", ticker, row=1) if round_ is not None
            else tap("Raise money", "raise", ticker, row=1)
        )
        items.append(tap("Pay dividend", "dividend", ticker, row=1))
        items.append(tap("Sell shares", "sell", ticker, row=1))
    else:
        if open_jobs:
            items.append(tap("Find a job", "jobs", row=0))
        if round_ is not None:
            items.append(tap("Invest", "invest", ticker, style=PRIMARY, row=0))
        if mine and not company.is_state:
            items.append(tap("Offer to buy it", "bid", ticker, row=0))
        if round_ is not None and act.manager:
            items.append(tap("Close the round", "endround", ticker, row=1))
    if len(mine) > 1:
        items.append(pick("Your companies", "co", row=2, choices=[
            Choice(f"{co.ticker}: {plain(co.name, 60)}", co.ticker) for co in mine
        ]))
    if is_owner:
        items.append(tap("Start another company", "found", row=3))
    items.append(tap("Market", "market", row=3))
    items.append(tap("Back to your card", "home", row=3))
    icon = emojis.TREASURY_POOL if company.is_state else emojis.FACTORY
    return Card(embed(f"{icon} {safe(company.name, 80)} ({ticker})", "\n".join(lines)),
                items=items)


async def _require_mine(act: Act, session, state, ticker: str) -> Company:
    company = await lookups.get_company(session, state.guild_id, ticker, private_only=True)
    lookups.require_owner(company, act.user_id)
    return company


# ---------------------------------------------------------------------------
# Jobs and applicants
# ---------------------------------------------------------------------------

@action("postjob", form=True)
async def post_job_form(act: Act, ticker: str) -> Form:
    async with act.economy() as (session, state):
        company = await _require_mine(act, session, state, ticker)
        most = int(company.total_shares * config.MAX_JOB_GRANT_FRACTION)

    async def submit(act: Act, title, wage, description, shares, days) -> Result:
        return await post_job(
            act, ticker, title, description, parse_amount(wage),
            whole_number(shares, "Shares"), whole_number(days, "Days"),
        )

    return Form(
        f"Post a job at {ticker}", f"postjob:{ticker}", submit,
        title=text_field("Job title", example="Barista", max_length=60),
        wage=text_field("Pay per day", hint=text.wage_hint(), example="5K", max_length=20),
        description=text_field("What do they do? (optional)", required=False, long=True,
                               max_length=300, example="Make coffee. Look busy."),
        shares=text_field("Shares they can earn (optional)", required=False, max_length=20,
                          hint=f"A slice of the company for staying. At most {fmt(most)}.",
                          example="0"),
        days=text_field("Workdays to earn them all (optional)", required=False, max_length=5,
                        hint=f"They get a bit each day. At least "
                             f"{config.MIN_GRANT_VEST_DAYS} if you give shares."),
    )


async def post_job(act: Act, ticker: str, title: str, description: str, wage: int,
                   shares: int, days: int) -> Card:
    async with act.economy() as (session, state):
        job = await companies.post_job(
            session, state, act.user_id, ticker, title, description, wage, shares, days
        )
        title = safe(job.title)
    note = f"Posted: **{title}** for {fmt(wage)} nug a day"
    if shares:
        note += f" plus {fmt(shares)} shares over {days} workdays"
    note += ". It shows up in **/jobs**, and I'll ping you when someone applies. You can hire " \
            "as many people for it as you like."
    return await company_card(act, ticker, note=note)


@action("closejob")
async def ask_close_job(act: Act, page: str, ticker: str) -> Card:
    async with act.economy() as (session, state):
        ticker = (await _require_mine(act, session, state, ticker)).ticker
        jobs = await companies.open_jobs(session, state, act.user_id, ticker)
    if not jobs:
        raise GameError(f"**{ticker}** has no open jobs to take down.")
    if len(jobs) == 1:
        return _confirm_close_job(act, ticker, jobs[0])
    pages = -(-len(jobs) // 25)
    current = min(page_arg(page), pages)
    return Card(
        embed(f"{emojis.HIRING} Take down a job",
              f"Which one at **{ticker}**? People already hired keep working."),
        items=[
            pick("Pick a job", "closejob_ask", ticker, row=0, choices=[
                Choice(plain(j.title, 80), j.job_id,
                       f"{fmt(j.daily_wage)} nug a day, {count(j.applicants, 'applicant')}")
                for j in jobs[(current - 1) * 25 : current * 25]
            ]),
            *pager("closejob", ticker, page=current, pages=pages, row=1),
            tap(f"Back to {ticker}", "co", ticker, row=2),
        ],
    )


def _confirm_close_job(act: Act, ticker: str, job: companies.OpenJob) -> Card:
    question = f"Take down **{safe(job.title)}** at **{ticker}**? Nobody new can apply"
    if job.applicants:
        question += f", and {count(job.applicants, 'applicant gets', 'applicants get')} a no"
    return confirm(
        act, f"{question}. People already hired keep working.", "Take it down",
        "closejob_yes", ticker, job.job_id, title="Take down a job?",
    )


@action("closejob_ask")
async def ask_close_one(act: Act, ticker: str, job_id: str) -> Card:
    async with act.economy() as (session, state):
        jobs = await companies.open_jobs(session, state, act.user_id, ticker)
    job = next((j for j in jobs if j.job_id == number(job_id)), None)
    if job is None:
        raise GameError("That job is already down.")
    return _confirm_close_job(act, ticker, job)


@action("closejob_yes")
async def close_job(act: Act, ticker: str, job_id: str) -> Card:
    async with act.economy() as (session, state):
        job = await companies.close_job(session, state, act.user_id, ticker, number(job_id))
    return await company_card(act, ticker, note=f"**{safe(job.title)}** is down.")


@action("applicants")
async def applicants(act: Act, page: str, ticker: str, *, note: str | None = None) -> Card:
    async with act.economy() as (session, state):
        ticker = (await _require_mine(act, session, state, ticker)).ticker
        everyone = await companies.list_applicants(session, state, act.user_id, ticker)
    pages = max(1, -(-len(everyone) // APPLICANTS_PER_PAGE))
    current = min(page_arg(page), pages)
    start = (current - 1) * APPLICANTS_PER_PAGE
    shown = everyone[start : start + APPLICANTS_PER_PAGE]

    lines = [note, ""] if note else []
    if not shown:
        lines.append("Nobody's waiting. I'll ping you when someone applies.")
    items = []
    for row, person in enumerate(shown):
        place = "no job right now"
        if person.current_label != "unemployed":
            job = safe(person.current_label.replace(" @ ", " at "), 80)
            place = f"works as {job}, so they'd have to leave first"
        lines.append(
            f"{mention(person.user_id)} wants to be your **{safe(person.job_title)}**. "
            f"Net worth {fmt(person.net_worth)} nug, {place}."
        )
        name = act.name_of(person.user_id)
        items += [
            tap(f"Hire {name}", "hire", person.application_id, style=SUCCESS, row=row),
            tap(f"Pass on {name}", "pass", person.application_id, row=row),
        ]
    if pages > 1:
        lines += ["", f"Page {current} of {pages}"]
    items += pager("applicants", ticker, page=current, pages=pages, row=3)
    items.append(tap(f"Back to {ticker}", "co", ticker, row=4))
    return Card(embed(f"{emojis.HIRING} {ticker}: who applied", "\n".join(lines)), items=items)


def _still_waiting(ticker: str, waiting: list) -> list:
    """A settled public message may have listed several people."""
    if not waiting:
        return []
    return [tap(f"Other applicants ({len(waiting)})", "applicants", 1, ticker)]


@action("hire", settles=True)
async def hire(act: Act, application_id: str) -> Result:
    async with act.economy() as (session, state):
        application = await companies.get_application(session, state, number(application_id))
        result = await companies.hire(
            session, state, act.user_id, application.ticker, application.application_id
        )
        waiting = await companies.list_applicants(
            session, state, act.user_id, application.ticker
        )
    who, title, ticker = mention(result.user_id), safe(result.job_title), application.ticker
    terms = f"{fmt(result.daily_wage)} nug a day"
    if result.equity_shares:
        terms += f" plus {fmt(result.equity_shares)} shares over {result.vest_days} workdays"
    news = Card(
        embed(f"{emojis.HIRING} {ticker} is growing",
              f"Hired: {who} is the new **{title}** at **{safe(application.company_name, 40)}**, "
              f"{terms}."),
        text=f"{who}, you got the job.", ping=[result.user_id],
        items=[tap("Clock in", "clockin", style=PRIMARY)],
    )
    return Result(
        await applicants(act, "1", ticker, note=f"You hired {who} as **{title}**."),
        public=news,
        settled=Card(text=f"{mention(act.user_id)} hired {who} as **{title}** at **{ticker}**.",
                     items=_still_waiting(ticker, waiting)),
    )


@action("pass", settles=True)
async def pass_on(act: Act, application_id: str) -> Result:
    async with act.economy() as (session, state):
        application = await companies.pass_on(
            session, state, act.user_id, number(application_id)
        )
        waiting = await companies.list_applicants(
            session, state, act.user_id, application.ticker
        )
    who, ticker = mention(application.user_id), application.ticker
    return Result(
        await applicants(act, "1", ticker, note=f"You passed on {who}."),
        settled=Card(text=f"**{ticker}** passed on {who} for "
                          f"**{safe(application.job_title)}** this time.",
                     items=_still_waiting(ticker, waiting)),
    )


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------

@action("staff")
async def staff(act: Act, page: str, ticker: str, *, note: str | None = None) -> Card:
    async with act.economy() as (session, state):
        ticker = (await _require_mine(act, session, state, ticker)).ticker
        everyone = await companies.list_staff(session, state, act.user_id, ticker)
    pages = max(1, -(-len(everyone) // STAFF_PER_PAGE))
    current = min(page_arg(page), pages)
    shown = everyone[(current - 1) * STAFF_PER_PAGE : current * STAFF_PER_PAGE]
    lines = [note, ""] if note else []
    if not shown:
        lines.append("Nobody works here yet.")
    lines += [
        f"{mention(p.user_id)} **{safe(p.title)}**, {fmt(p.daily_wage)} nug a day · "
        f"{'in today' if p.clocked_in else 'not in today'}"
        for p in shown
    ]
    items = []
    if shown:
        items.append(pick("Give a raise or let someone go", "worker", ticker, row=0, choices=[
            Choice(act.name_of(p.user_id), p.user_id,
                   f"{plain(p.title, 50)}, {fmt(p.daily_wage)} nug a day")
            for p in shown
        ]))
    items += pager("staff", ticker, page=current, pages=pages, row=1)
    items.append(tap(f"Back to {ticker}", "co", ticker, row=2))
    return Card(embed(f"{emojis.FACTORY} {ticker}: staff", "\n".join(lines)), items=items)


@action("worker")
async def worker(act: Act, ticker: str, user_id: str) -> Card:
    async with act.economy() as (session, state):
        everyone = await companies.list_staff(session, state, act.user_id, ticker)
    person = next((p for p in everyone if p.user_id == number(user_id)), None)
    if person is None:
        raise GameError(f"They don't work at **{ticker}** any more.")
    return Card(
        embed(f"{emojis.FACTORY} {ticker}: staff",
              f"{mention(person.user_id)} is your **{safe(person.title)}** for "
              f"{fmt(person.daily_wage)} nug a day."),
        items=[tap("Give a raise", "payrise", person.user_id, style=PRIMARY),
               tap("Let them go", "fire", ticker, person.user_id, style=DANGER),
               tap("Back to staff", "staff", 1, ticker)],
    )


@action("payrise", form=True)
async def raise_form(act: Act, user_id: str) -> Form:
    target = number(user_id)
    async with act.economy() as (session, state):
        job = await lookups.get_employment(session, state.guild_id, target)
        company = await session.get(Company, job.company_id) if job else None
        if company is None or company.owner_id != act.user_id:
            raise NotAllowed("They don't work for you.")
        wage, ticker = job.daily_wage, company.ticker

    async def submit(act: Act, percent: str) -> Card:
        return await staff(act, "1", ticker, note=await promote(act, target, percent))

    return Form(
        f"A raise for {act.name_of(target)}", f"payrise:{target}", submit,
        percent=text_field("How much more, in percent?", example="10", max_length=10,
                           hint=f"They make {fmt(wage)} nug a day now. It comes out of {ticker}."),
    )


async def promote(act: Act, target: int, percent: str) -> str:
    async with act.economy() as (session, state):
        result = await companies.promote(
            session, state, act.user_id, target, parse_percent(percent, label="raise percentage")
        )
    return (
        f"Raise granted. {mention(target)} at **{result.ticker}** goes from "
        f"{fmt(result.old_wage)} to **{fmt(result.new_wage)} nug a day**, starting with "
        "today's pay."
    )


@action("fire")
async def ask_fire(act: Act, ticker: str, user_id: str) -> Card:
    async with act.economy() as (session, state):
        ticker = (await _require_mine(act, session, state, ticker)).ticker
        staffed = await companies.list_staff(session, state, act.user_id, ticker)
    if not any(p.user_id == number(user_id) for p in staffed):
        raise GameError(f"They don't work at **{ticker}**.")
    return confirm(
        act,
        f"Let {mention(number(user_id))} go from **{ticker}**? They keep the shares they've "
        "earned and lose the rest.",
        "Let them go", "fire_yes", ticker, user_id, danger=True,
    )


@action("fire_yes")
async def fire_yes(act: Act, ticker: str, user_id: str) -> Card:
    return await staff(act, "1", ticker, note=await fire(act, ticker, number(user_id)))


async def fire(act: Act, ticker: str, target: int) -> str:
    async with act.economy() as (session, state):
        await companies.fire(session, state, act.user_id, ticker, target)
    return (f"{mention(target)} no longer works at **{safe(ticker, 4).upper()}**. They keep the "
            "shares they've earned.")


# ---------------------------------------------------------------------------
# Money in, money out
# ---------------------------------------------------------------------------

@action("deposit", form=True)
async def deposit_form(act: Act, ticker: str) -> Form:
    async with act.economy() as (session, state):
        company = await _require_mine(act, session, state, ticker)
        user = await session.get(User, (state.guild_id, act.user_id))
        have, bank = user.wallet if user else 0, company.treasury

    async def submit(act: Act, amount: str) -> Card:
        return await deposit(act, ticker, parse_amount(amount))

    return Form(
        f"Add money to {ticker}", f"deposit:{ticker}", submit,
        note=f"It goes from your wallet to **{ticker}**. You can't just take it back out: it "
             "comes back as wages, dividends or a sale.",
        amount=text_field("How much?", example="10K", max_length=30,
                          hint=f"You have {fmt(have)}. {ticker} has {fmt(bank)}."),
    )


async def deposit(act: Act, ticker: str, amount: int) -> Card:
    async with act.economy() as (session, state):
        result = await investment.deposit(session, state, act.user_id, ticker, amount)
    return await company_card(
        act, result.ticker,
        note=f"You added **{fmt(result.amount)} nug** to **{result.ticker}**. It has "
             f"{fmt(result.treasury_after)} in the bank now.",
    )


@action("raise", form=True)
async def raise_round_form(act: Act, ticker: str) -> Form:
    async with act.economy() as (session, state):
        await _require_mine(act, session, state, ticker)

    async def submit(act: Act, amount: str, percent: str) -> Result:
        return await open_round(act, ticker, amount, percent)

    return Form(
        f"Raise money for {ticker}", f"raise:{ticker}", submit,
        note="Other players put in money and get new shares, so everyone's slice shrinks a bit, "
             "yours included.",
        amount=text_field("How much do you want?", example="100K", max_length=30),
        percent=text_field("For what percent of the company?", example="10", max_length=10),
    )


async def open_round(act: Act, ticker: str, amount: str, percent: str) -> Result:
    async with act.economy() as (session, state):
        result = await investment.open_round(
            session, state, act.user_id, ticker, parse_amount(amount),
            parse_percent(percent, label="equity percentage"),
        )
    news = Card(embed(
        f"{emojis.STOCK_UP} {result.ticker} is raising money",
        f"{mention(act.user_id)} wants **{fmt(result.amount)} nug** for "
        f"**{result.equity_pct:g}%** of **{result.ticker}**. That prices the whole company at "
        f"{fmt(result.implied_valuation)} nug.",
    ), items=[tap("Invest", "invest", result.ticker, style=PRIMARY),
              tap(f"Look at {result.ticker}", "co", result.ticker)])
    card = await company_card(act, result.ticker, note="Your round is open. I told everyone.")
    return Result(card, public=news)


@action("endround")
async def ask_close_round(act: Act, ticker: str) -> Card:
    async with act.economy() as (session, state):
        company = await lookups.get_company(session, state.guild_id, ticker, private_only=True)
        rounds = await investment.open_rounds(session, state)
    ticker = company.ticker
    if company.owner_id != act.user_id and not act.manager:
        raise NotAllowed(f"Only the owner of **{ticker}** or a Manager can close that round.")
    if not any(r.ticker == ticker for r in rounds):
        raise GameError(f"**{ticker}** isn't raising money right now.")
    return confirm(
        act,
        f"Stop raising money for **{ticker}**? What people already put in stays, and they keep "
        "their shares.",
        "Close the round", "endround_yes", ticker,
    )


@action("endround_yes")
async def close_round(act: Act, ticker: str) -> Card:
    async with act.economy() as (session, state):
        result = await investment.close_round(
            session, state, act.user_id, ticker, manager=act.manager
        )
    return await company_card(
        act, result.ticker,
        note=f"Round closed. **{result.ticker}** raised {fmt(result.amount_raised)} of "
             f"{fmt(result.target_amount)} nug.",
    )


@action("dividend", form=True)
async def dividend_form(act: Act, ticker: str) -> Form:
    async with act.economy() as (session, state):
        company = await _require_mine(act, session, state, ticker)
        investment.require_business_day(state)
        bank, tax = company.treasury, state.tax_rate

    async def submit(act: Act, amount: str) -> Card:
        amount = parse_amount(amount)
        return await company_card(act, ticker, note=await pay_dividend(act, ticker, amount))

    return Form(
        f"Pay a dividend from {ticker}", f"dividend:{ticker}", submit,
        note="Split between everyone who holds shares, by how much they hold. "
             f"Tax takes {tax * 100:g}%.",
        amount=text_field("How much in total?", example="10K", max_length=30,
                          hint=f"{ticker} has {fmt(bank)} nug. Leave enough for wages."),
    )


async def pay_dividend(act: Act, ticker: str, amount: int) -> str:
    async with act.economy() as (session, state):
        result = await investment.pay_dividend(session, state, act.user_id, ticker, amount)
    lines = [f"**{result.ticker}** paid out {fmt(result.amount)} nug. After tax:"]
    lines += [f"{mention(p.user_id)} got **{fmt(p.net)} nug**" for p in result.payouts[:10]]
    if len(result.payouts) > 10:
        lines.append(f"and {len(result.payouts) - 10} more")
    lines.append(f"Tax took {fmt(result.total_tax)}.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Buyouts
# ---------------------------------------------------------------------------

@action("bid", form=True)
async def bid_form(act: Act, target: str) -> Form:
    async with act.economy() as (session, state):
        company = await lookups.get_company(session, state.guild_id, target, private_only=True)
        mine = await companies.owned_companies(session, state, act.user_id)
        bank = company.treasury
    if company.owner_id == act.user_id:
        raise NotAllowed(f"**{target}** is already yours.")
    if not mine:
        raise GameError("A company buys a company. You need to own one first.")

    async def submit(act: Act, buyer: str, amount: str) -> Result:
        return await bid(act, buyer, target, parse_amount(amount))

    return Form(
        f"Offer to buy {target}", f"bid:{target}", submit,
        note=f"**{target}** has {fmt(bank)} nug in the bank, so offer at least that. The money "
             "comes from your company and goes to its shareholders.",
        buyer=choice_field("Which of your companies is buying?", [
            Choice(f"{co.ticker}: {plain(co.name, 50)}", co.ticker,
                   f"{fmt(co.treasury)} nug in the bank") for co in mine
        ]),
        amount=text_field("How much?", example="1M", max_length=30),
    )


async def bid(act: Act, buyer: str, target: str, amount: int) -> Result:
    async with act.economy() as (session, state):
        result = await acquisitions.offer(session, state, act.user_id, buyer, target, amount)
    offer_id = result.offer_id
    owner = result.target_owner_id
    news = Card(
        embed(f"{emojis.ACQUISITION} Buyout offer",
              f"**{result.acquirer_ticker}** offers **{fmt(result.amount)} nug** for "
              f"**{result.target_ticker}**. If {mention(owner)} accepts, its shareholders split "
              f"the money and **{result.target_ticker}** is gone."),
        text=f"{mention(owner)}, someone wants to buy **{result.target_ticker}**."
        if result.notify else None,
        ping=[owner] if result.notify else (),
        items=[tap("Accept", "accept", offer_id, style=SUCCESS),
               tap("Decline", "decline", offer_id)],
    )
    told = "I've told the owner." if result.notify else "It's on their **/company** card."
    return Result(
        Card(embed(f"{emojis.ACQUISITION} Offer sent",
                   f"You offered {fmt(result.amount)} nug for **{result.target_ticker}**. "
                   f"{told} Nothing is paid until they accept."),
             items=[tap(f"Back to {result.acquirer_ticker}", "co", result.acquirer_ticker)]),
        public=news,
    )


@action("offers")
async def offers(act: Act, ticker: str, *, note: str | None = None) -> Card:
    async with act.economy() as (session, state):
        ticker = (await _require_mine(act, session, state, ticker)).ticker
        found = await acquisitions.inbound_offers(
            session, state, act.user_id, target_ticker=ticker
        )
    lines = [note, ""] if note else []
    if not found:
        lines.append("Nobody's trying to buy it right now.")
    items = []
    # Best offers first; four fit above the back button.
    for row, o in enumerate(sorted(found, key=lambda o: -o.amount)[:4]):
        lines.append(f"**{o.acquirer_ticker}** ({safe(o.acquirer_name, 40)}) offers "
                     f"**{fmt(o.amount)} nug**")
        items += [
            tap(f"Accept {o.acquirer_ticker}", "accept", o.offer_id, style=SUCCESS, row=row),
            tap(f"Decline {o.acquirer_ticker}", "decline", o.offer_id, row=row),
        ]
    if len(found) > 4:
        lines.append(f"and {len(found) - 4} lower ones. Decline some to see them.")
    items.append(tap(f"Back to {ticker}", "co", ticker, row=4))
    return Card(embed(f"{emojis.ACQUISITION} Offers for {ticker}", "\n".join(lines)),
                items=items)


@action("accept")
async def ask_accept(act: Act, offer_id: str) -> Card:
    async with act.economy() as (session, state):
        offer = await acquisitions.get_inbound_offer(
            session, state, act.user_id, number(offer_id)
        )
        await acquisitions.check_acceptable(session, state, offer)
        staffed = len(await companies.list_staff(
            session, state, act.user_id, offer.target_ticker
        ))
    question = (
        f"Sell **{offer.target_ticker}** to **{offer.acquirer_ticker}** for "
        f"**{fmt(offer.amount)} nug**? Its shareholders split that, minus tax, and the company "
        "is gone for good."
    )
    if staffed:
        question += f" {count(staffed, 'person loses', 'people lose')} their job."
    return confirm(act, question, "Sell it", "accept_yes", offer.offer_id,
                   title="Sell the company?", danger=True)


@action("accept_yes")
async def accept_yes(act: Act, offer_id: str) -> Result:
    # Same transaction, so the price can't change between the check and the sale.
    async with act.economy() as (session, state):
        offer = await acquisitions.get_inbound_offer(
            session, state, act.user_id, number(offer_id)
        )
        result = await acquisitions.accept(
            session, state, act.user_id, offer.acquirer_ticker, offer.target_ticker
        )
    return _sold(result)


async def accept(act: Act, acquirer: str, target: str | None) -> Card:
    """``$accept`` asks the same question as the button."""
    async with act.economy() as (session, state):
        offer = await acquisitions.find_inbound_offer(
            session, state, act.user_id, acquirer, target
        )
    return await ask_accept(act, str(offer.offer_id))


def _sold(result: acquisitions.AcceptResult) -> Result:
    lines = [f"**{result.acquirer_ticker}** bought **{result.target_ticker}** for "
             f"**{fmt(result.amount)} nug**.", ""]
    lines += [f"{mention(uid)} got {fmt(gross - tax)} nug after tax"
              for uid, gross, tax in result.payouts[:10]]
    if len(result.payouts) > 10:
        lines.append(f"and {len(result.payouts) - 10} more")
    lines += ["", f"**{result.acquirer_ticker}** takes over {fmt(result.treasury_absorbed)} nug "
                  f"and {count(result.jobs_transferred, 'open job')}."]
    if result.employees_laid_off:
        lines.append(f"{count(result.employees_laid_off, 'person', 'people')} lost their job "
                     f"and can apply again at **{result.acquirer_ticker}**.")
    body = "\n".join(lines)
    title = f"{emojis.ACQUISITION} Deal closed"
    return Result(
        Card(embed(title, body), items=[tap("Back to your card", "home", style=PRIMARY)]),
        public=Card(embed(title, body), items=[
            tap(f"Look at {result.acquirer_ticker}", "co", result.acquirer_ticker)]),
    )


@action("decline", settles=True)
async def decline_offer(act: Act, offer_id: str) -> Result:
    async with act.economy() as (session, state):
        offer = await acquisitions.get_inbound_offer(
            session, state, act.user_id, number(offer_id)
        )
        await acquisitions.decline(
            session, state, act.user_id, offer.acquirer_ticker, offer.target_ticker
        )
    said = (f"declined **{offer.acquirer_ticker}**'s {fmt(offer.amount)} nug offer for "
            f"**{offer.target_ticker}**.")
    return Result(
        await offers(act, offer.target_ticker, note=f"You {said}"),
        settled=Card(text=f"{mention(act.user_id)} {said}"),
    )


async def decline(act: Act, acquirer: str, target: str | None) -> Card:
    async with act.economy() as (session, state):
        await acquisitions.decline(session, state, act.user_id, acquirer, target)
    return Card(embed(f"{emojis.ACQUISITION} Offer declined",
                      f"You declined **{safe(acquirer, 4).upper()}**'s offer."))
