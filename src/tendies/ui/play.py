"""``/play`` and everything a player does for themselves: jobs, clocking in,
shifts, the wallet."""

from __future__ import annotations

from collections import OrderedDict

import discord
from sqlalchemy import func, select

from .. import emojis, lookups, money
from ..discordutil import embed, mention, plain, safe
from ..errors import BadInput, GameError
from ..formatting import bar, count, fmt
from ..models import Company, Job, PlayerProfile, Transaction, User
from ..services import companies, employment, home, shifts
from . import text
from .core import (
    PRIMARY, SECONDARY, SUCCESS, Act, Card, Choice, Result, action, confirm, number,
    page_arg, pager, pick, tap,
)

JOBS_PER_PAGE = 10

#: A streak bonus this long is worth telling the channel about.
SOCIAL_STREAK_DAYS = 5

#: What counts as "what you earned" on a given day.
_EARNING_TYPES = ("wage", "state_wage", "streak_bonus")


# ---------------------------------------------------------------------------
# The home card
# ---------------------------------------------------------------------------

def _first(owned, wanted):
    return next((co for co in owned if wanted(co)), owned[0])


async def _hiring_ticker(session, state, user_id: int) -> str | None:
    """The player's company with someone they could hire right now. An applicant
    who has since taken another job doesn't count."""
    for company in await companies.owned_companies(session, state, user_id):
        if await home._has_hireable_applicant(session, state, user_id, [company.id]):
            return company.ticker
    return None


def _next_step(view: home.HomeView, hiring: str | None):
    """``(button, sentence)`` for the one thing worth doing now."""
    step = view.next_action
    if step == "answer_offer":
        co = _first(view.owned, lambda c: c.acceptable_offers)
        return (
            tap("Answer the offer", "offers", co.ticker, style=PRIMARY),
            f"Someone wants to buy **{co.ticker}**.",
        )
    if step == "review_applicants":
        co = _first(view.owned, lambda c: c.ticker == hiring)
        return (
            tap("See who applied", "applicants", 1, co.ticker, style=PRIMARY),
            f"{count(co.pending_applicants, 'person wants', 'people want')} to work "
            f"at **{co.ticker}**.",
        )
    if step == "find_job":
        return (
            tap("Find a job", "jobs", style=PRIMARY),
            "First, get a job. The state hires anyone.",
        )
    if step == "clock_in":
        return (
            tap("Clock in", "clockin", style=PRIMARY),
            "Clock in to get paid for today.",
        )
    if step == "work_shift":
        return (
            tap("Do your shift", "shift", style=PRIMARY),
            "Your shift is waiting, and shifts tip.",
        )
    if step == "weekend_gig":
        return (
            tap("Take the side gig", "shift", style=PRIMARY),
            "It's the weekend, so no clocking in. There's a side gig if you want tips.",
        )
    if step == "found_company":
        return (
            tap("Start a company", "found", style=PRIMARY),
            "You can afford your own company now.",
        )
    if step == "post_job":
        co = _first(view.owned, lambda c: not c.open_jobs and not c.workers_total)
        return (
            tap("Post a job", "postjob", co.ticker, style=PRIMARY),
            f"**{co.ticker}** needs workers before it makes anything.",
        )
    return None, None


def _job_line(view: home.HomeView) -> str:
    if view.job is None:
        return "No job yet"
    line = (
        f"{safe(view.job.title)} at {safe(view.job.company_name)}, "
        f"{fmt(view.job.daily_wage)} nug a day"
    )
    if view.clocked_in:
        line += " · clocked in"
    elif not view.weekend:
        line += " · not clocked in"
    return line


def _streak_line(view: home.HomeView) -> str | None:
    if not view.streak:
        return None
    line = f"{view.streak}-day streak"
    if view.next_bonus is not None:
        days, amount = view.next_bonus
        line += f". {count(days, 'more day')} for a {fmt(amount)} nug bonus before tax"
    return line + "."


def _company_line(co: home.OwnedCompany) -> str:
    line = (
        f"**{co.ticker}** has {fmt(co.treasury)} nug, "
        f"{co.workers_in} of {count(co.workers_total, 'worker')} in today"
    )
    if co.insolvent_days:
        line += f". Short on wages {count(co.insolvent_days, 'day')} running"
    return line


async def home_card(act: Act, note: str | None = None, *, extra=()) -> Card:
    """The player's card. After an action it opens with ``note``, what just
    happened. In a public reply it's only that note and the next step."""
    async with act.economy() as (session, state):
        view = await home.player_home(session, state, act.user_id)
        hiring = None
        if view.next_action == "review_applicants":
            hiring = await _hiring_ticker(session, state, act.user_id)
        when, inflation = text.closes(act.bot, state), text.inflation_note(state)

    button, sentence = _next_step(view, hiring)
    if sentence is None:
        sentence = (
            f"Nothing left to do today. Your wage lands {when}."
            if view.clocked_in else "Nothing left to do today."
        )
    items = [button] if button else []
    if view.job is None and view.owned:
        wage = f"You don't have a job. A wage would help fund **{view.owned[0].ticker}**."
        sentence = f"{sentence} {wage}" if button else wage
        items.append(tap("Find a job", "jobs", style=SECONDARY if button else PRIMARY))
    title = f"{emojis.NUGGIE} {safe(act.user.display_name, 60)}"
    if act.public and note:
        return Card(embed(title, f"{note}\n\n{sentence}"), items=[*items, *extra])

    lines = [note, ""] if note else []
    fresh = not view.wallet and view.job is None and not view.owned
    if fresh and not note:
        lines += ["You start with nothing. That's normal.", ""]
    lines.append(f"**{fmt(view.wallet)} nug** in your wallet")
    lines.append(_job_line(view))
    lines += filter(None, [_streak_line(view)])
    lines += [_company_line(co) for co in view.owned[:5]]
    if len(view.owned) > 5:
        lines.append(f"and {len(view.owned) - 5} more companies")
    if view.goal is not None:
        goal = view.goal
        lines += ["", f"**Goal: {goal.label}**",
                  f"{bar(goal.current, goal.target)} {fmt(goal.current)} / {fmt(goal.target)}"]
    lines += ["", sentence]
    if inflation:
        lines += ["", f"-# {inflation}"]
    items += [
        *extra,
        tap("Wallet", "wallet", row=1), tap("Market", "market", row=1),
    ]
    if view.owned:
        items.append(tap("My company", "co", row=1))
    # In the channel it would clock out whoever else taps it.
    if view.clocked_in and not act.public:
        items.append(tap("Clock out", "clockout", row=2))
    elif view.job is not None and not view.clocked_in:
        items.append(tap("Leave job", "quit", row=2))
    return Card(embed(title, "\n".join(lines)), items=items)


@action("home")
@action("play")
async def show_home(act: Act) -> Card:
    return await home_card(act)


# ---------------------------------------------------------------------------
# Finding a job
# ---------------------------------------------------------------------------

@action("jobs")
async def jobs(act: Act, page: str = "1", *, note: str | None = None) -> Card:
    async with act.economy() as (session, state):
        listings = await employment.list_open_jobs(session, state)
        current = await lookups.get_employment(session, state.guild_id, act.user_id)
        applied = await companies.jobs_applied_to(session, act.user_id)

    pages = max(1, -(-len(listings) // JOBS_PER_PAGE))
    current_page = min(page_arg(page), pages)
    shown = listings[(current_page - 1) * JOBS_PER_PAGE : current_page * JOBS_PER_PAGE]
    lines = [note, ""] if note else []
    if not listings:
        lines.append("Nobody's hiring. Start a company and fix that.")
    elif current is not None:
        lines += ["You already have a job. Leave it before you start another.", ""]
    else:
        lines += ["Pick one below. State jobs hire you on the spot. "
                  "For the rest, the owner decides.", ""]
    if listings and act.public:
        prefix = act.bot.settings.command_prefix
        lines[-1:] = [f"-# Typing works too: `{prefix}apply` and the number.", ""]
    for job in shown:
        typed = f"`{job.job_id}` " if act.public else ""
        extras = ""
        if job.equity_shares and job.vest_days:
            extras = f", plus {fmt(job.equity_shares)} shares over {job.vest_days} workdays"
        if job.is_state:
            extras += " · state"
        if job.job_id in applied:
            extras += " · **you applied**"
        lines.append(
            f"{typed}**{safe(job.title)}** at {safe(job.company_name, 40)} "
            f"({job.ticker}), {fmt(job.daily_wage)} nug a day{extras}"
        )
    if pages > 1:
        lines += ["", f"Page {current_page} of {pages}"]

    items = []
    if shown:
        items.append(pick("Pick a job", "apply", row=0, choices=[
            Choice(
                f"{plain(job.title, 50)} at {plain(job.company_name, 40)}", job.job_id,
                f"{fmt(job.daily_wage)} nug a day · "
                + ("hires you on the spot" if job.is_state else "the owner decides"),
            )
            for job in shown
        ]))
    items += pager("jobs", page=current_page, pages=pages, row=1)
    if current is not None and not current.clocked_in:
        items.append(tap("Leave job", "quit", row=2))
    elif current is not None and not act.public:
        items.append(tap("Clock out", "clockout", row=2))
    items.append(tap("Start a company", "found", row=2))
    items.append(tap("Back to your card", "home", row=2))
    return Card(embed(f"{emojis.HIRING} Who's hiring", "\n".join(lines)), items=items)


@action("apply")
async def apply(act: Act, job_id: str) -> Result | Card:
    wanted = number(job_id)
    async with act.economy() as (session, state):
        result = await employment.apply_to_job(session, state, act.user_id, wanted)
        application_id = owner_id = None
        if not result.auto_accepted:
            application_id = await companies.pending_application_id(
                session, wanted, act.user_id
            )
            owner_id = await session.scalar(
                select(Company.owner_id)
                .join(Job, Job.company_id == Company.id)
                .where(Job.id == wanted)
            )

    title, company = safe(result.title), safe(result.company_name, 40)
    if result.auto_accepted:
        return await home_card(
            act,
            f"You're hired. **{title}** at **{company}**, "
            f"{fmt(result.daily_wage)} nug a day.",
        )
    ping = Card(
        text=(
            f"{mention(owner_id)}, {mention(act.user_id)} wants to be your **{title}** at "
            f"**{result.ticker}** ({fmt(result.daily_wage)} nug a day)."
        ),
        items=[
            tap("Hire", "hire", application_id, style=SUCCESS),
            tap("Pass", "pass", application_id),
        ],
        ping=[owner_id],
    )
    note = f"You applied to be **{title}** at **{company}**."
    if not result.notify:
        # They heard about you once today. It's on their /play card.
        return await home_card(act, f"{note} The owner can see it on their **/play** card.")
    return Result(await home_card(act, f"{note} I've told the owner."), public=ping)


# ---------------------------------------------------------------------------
# Clocking in and working the shift
# ---------------------------------------------------------------------------

@action("clockin")
async def clock_in(act: Act) -> Result | Card:
    async with act.economy() as (session, state):
        has_job = await lookups.get_employment(session, state.guild_id, act.user_id)
        weekend = text.weekend(state)
        if has_job is not None and not weekend:
            result = await employment.clock_in(session, state, act.user_id)
        when = text.closes(act.bot, state)
    if weekend:
        return await home_card(act, "No clocking in on weekends. Work starts again Monday.")
    if has_job is None:
        return await jobs(act, note="You need a job before you can clock in.")

    company, wage = safe(result.company_name, 40), fmt(result.daily_wage)
    extra = []
    if result.ask_reminder:
        extra.append(tap("Remind me on days I forget", "remind", "on"))
    if result.already:
        note = f"You're already clocked in at **{company}**. Your {wage} nug lands {when}."
        return await home_card(act, note, extra=extra)

    note = f"You're clocked in at **{company}**. Your {wage} nug lands {when}."
    if result.streak > 1:
        note += f"\nThat's {result.streak} days in a row."
    public = None
    if result.bonus_milestone:
        net = fmt(result.bonus_gross - result.bonus_tax)
        note += (f"\n**{result.bonus_milestone}-day streak bonus: +{net} nug** after tax. "
                 "It's in your wallet.")
        if result.bonus_milestone >= SOCIAL_STREAK_DAYS:
            public = Card(embed(
                f"{emojis.CLOCK_IN} {result.bonus_milestone} days straight",
                f"{mention(act.user_id)} hasn't missed a workday in "
                f"{result.bonus_milestone}. That's worth {net} nug.",
            ), items=[tap("Play", "play")])
    card = await home_card(act, note, extra=extra)
    # In a public reply the note already says it.
    return Result(card, None if act.public else public)


@action("clockout")
async def clock_out(act: Act) -> Card:
    async with act.economy() as (session, state):
        company = await employment.clock_out(session, state, act.user_id)
    return await home_card(
        act, f"You left **{safe(company, 40)}** early. No wage for today unless you "
             "clock back in."
    )


@action("remind")
async def remind(act: Act, setting: str) -> Card:
    on = setting == "on"
    async with act.economy() as (session, state):
        await employment.set_reminder_opt_in(session, state, act.user_id, on)
    return await home_card(
        act,
        "Reminders are **on**. I'll ping you on workdays you forget to clock in."
        if on else "Reminders are **off**. I won't ping you.",
    )


@action("shift")
async def shift(act: Act) -> Card:
    async with act.economy() as (session, state):
        prompt = await shifts.deal_shift(session, state, act.user_id)
    title = "Side gig" if prompt.weekend else "On shift"
    return Card(
        embed(title, prompt.text),
        items=[
            tap(label, "work", prompt.scenario_id, i, style=PRIMARY, row=min(i, 4))
            for i, label in enumerate(prompt.choices)
        ],
    )


@action("work")
async def work(act: Act, *path: str) -> Card:
    if len(path) < 2:
        raise GameError("That shift is over. Type **/play** to see what's next.")
    scenario_id, choice = ":".join(path[:-1]), number(path[-1])
    async with act.economy() as (session, state):
        result = await shifts.play_shift(session, state, act.user_id, scenario_id, choice)
        user = await session.get(User, (state.guild_id, act.user_id))
        wallet = user.wallet if user else 0
    net = result.tip_gross - result.tip_tax
    card = embed(
        "Side gig" if result.weekend else "On shift",
        f"{result.prompt}\n\n**{result.choice_label}**\n{result.text}",
    )
    card.add_field(name="Tip", value=f"+{fmt(net)} nug after tax" if net else "Nothing")
    card.add_field(name="Your wallet", value=f"{fmt(wallet)} nug")
    return Card(card, items=[
        tap("Back to your card", "home", style=PRIMARY),
        tap("Show everyone", "share"),
    ])


#: What's already been shared, so a double tap posts once. Private cards are
#: edited in place, so one message can hold several things worth sharing.
_shared: OrderedDict[tuple, None] = OrderedDict()


def _shared_key(message: discord.Message) -> tuple:
    source = message.embeds[0]
    return (message.id, source.title, source.description,
            *((f.name, f.value) for f in source.fields))


@action("share")
async def share(act: Act) -> Result:
    """Repost a private card in the channel, minus anything personal."""
    message = act.message
    if message is None or not message.embeds:
        raise BadInput("There's nothing on that message to show.")
    source, key = message.embeds[0], _shared_key(message)
    if key in _shared:
        raise BadInput("You already showed everyone that one.")
    _shared[key] = None
    if len(_shared) > 1000:
        _shared.popitem(last=False)
    copy = discord.Embed(
        title=source.title, colour=source.colour,
        description=f"{mention(act.user_id)}\n\n{source.description}",
    )
    for item in source.fields:
        if item.name == "Tip":
            copy.add_field(name=item.name, value=item.value)
    return Result(
        Card(source, items=[tap("Back to your card", "home", style=PRIMARY)]),
        public=Card(copy, items=[tap("Play", "play", style=PRIMARY)]),
    )


# ---------------------------------------------------------------------------
# The wallet
# ---------------------------------------------------------------------------

async def _last_payday(session, state, user_id: int):
    """``(day, amount before tax)`` of the most recent *closed* day that paid.

    A streak bonus lands on the day that's still open, so only days before the
    open one count."""
    mine = (
        Transaction.guild_id == state.guild_id,
        Transaction.user_id == user_id,
        Transaction.type.in_(_EARNING_TYPES),
    )
    day = await session.scalar(
        select(func.max(Transaction.game_day)).where(
            *mine, Transaction.game_day < state.game_day
        )
    )
    if day is None:
        return None, 0
    return day, await money.exact_sum(
        session, select(Transaction.amount).where(*mine, Transaction.game_day == day)
    )


@action("wallet")
async def wallet(act: Act) -> Card:
    async with act.economy() as (session, state):
        info = await employment.balance(session, state, act.user_id)
        job = await lookups.get_employment(session, state.guild_id, act.user_id)
        user = await session.get(User, (state.guild_id, act.user_id))
        profile = await session.get(PlayerProfile, (state.guild_id, act.user_id))
        paid_day, paid = await _last_payday(session, state, act.user_id)
        when, inflation = text.closes(act.bot, state), text.inflation_note(state)
        weekend = text.weekend(state)

    streak = profile.clockin_streak if profile else 0
    reminders = bool(profile and profile.reminder_opt_in)
    lines = [f"**{fmt(user.wallet if user else 0)} nug** to spend",
             f"Net worth: **{fmt(info.net_worth)} nug**", ""]
    if job is None:
        lines.append("No job yet")
    else:
        label = safe(info.employment_label.replace(" @ ", " at "), 120)
        lines.append(f"{label}, {fmt(job.daily_wage)} nug a day")
        if job.clocked_in:
            lines.append(f"Clocked in today. Your wage lands {when}.")
        elif weekend:
            lines.append("It's the weekend. No clocking in, no wage.")
        else:
            lines.append(f"**Not clocked in today.** The day closes {when}.")
    lines.append(f"Streak: **{count(streak, 'workday')}**")
    if paid_day is not None:
        lines.append(f"Last payday, {paid_day:%A}: {fmt(paid)} nug before tax")
    lines.append("")
    if info.holdings:
        lines.append("**Shares**")
        lines += [
            f"**{h.ticker}** {fmt(h.shares)}, worth about {fmt(h.value)} nug"
            for h in info.holdings[:15]
        ]
        if len(info.holdings) > 15:
            lines.append(f"and {len(info.holdings) - 15} more")
    else:
        lines.append("You don't own any shares.")
    if inflation:
        lines += ["", f"-# {inflation}"]

    items = []
    if job is None:
        items.append(tap("Find a job", "jobs", style=PRIMARY, row=0))
    elif job.clocked_in:
        if not act.public:
            items.append(tap("Clock out", "clockout", row=0))
    elif not weekend:
        items.append(tap("Clock in", "clockin", style=PRIMARY, row=0))
    if info.holdings:
        items.append(tap("Sell shares", "sell", row=0))
    items.append(tap(
        "Turn reminders off" if reminders else "Turn reminders on",
        "remind", "off" if reminders else "on", row=1,
    ))
    if job is not None and not job.clocked_in:
        items.append(tap("Leave job", "quit", row=1))
    items.append(tap("Back to your card", "home", row=1))
    return Card(embed(f"{emojis.NUGGIE} {safe(act.user.display_name, 60)}",
                      "\n".join(lines)), items=items)


# ---------------------------------------------------------------------------
# Quitting
# ---------------------------------------------------------------------------

@action("quit")
async def ask_quit(act: Act, ticker: str | None = None) -> Card:
    async with act.economy() as (session, state):
        summary = await employment.employment_summary(session, state, act.user_id, ticker)
        job = await lookups.get_employment(session, state.guild_id, act.user_id)
    question = f"Leave **{safe(summary.title)}** at **{safe(summary.company_name, 40)}**?"
    if summary.total_grant:
        question += (
            f"\nYou keep the {fmt(summary.vested)} **{summary.ticker}** shares you've "
            f"earned and lose the other {fmt(summary.unvested)}."
        )
    else:
        question += " Your wage stops."
    return confirm(act, question, "Leave job", "quit_yes", job.job_id, job.hired_at.toordinal(),
                   title="Leave your job?", danger=True)


@action("quit_yes")
async def quit_job(act: Act, job_id: str, hired: str) -> Card:
    async with act.economy() as (session, state):
        job = await lookups.get_employment(session, state.guild_id, act.user_id)
        # The job on the question, not one taken since. SQLite reuses the id of
        # a deleted employment, so that alone wouldn't tell them apart.
        asked = (number(job_id), number(hired))
        if job is None or (job.job_id, job.hired_at.toordinal()) != asked:
            raise GameError("You already left that job.")
        result = await employment.quit_job(session, state, act.user_id)
    note = f"You left **{safe(result.company_name, 40)}**."
    if result.vested:
        note += f" Your {fmt(result.vested)} **{result.ticker}** shares are still yours."
    if result.forfeited:
        note += f" The {fmt(result.forfeited)} you hadn't earned yet are gone."
    return await home_card(act, note)
