"""``/settings``: the Manager panel. Every action checks for Manager itself."""

from __future__ import annotations

import math

import discord

from .. import config, emojis, events, gameday, money
from ..discordutil import embed, parse_amount, parse_percent, safe
from ..errors import BadInput, GameError
from ..formatting import abbr, count, fmt
from ..services import economy, guild_settings
from . import text
from .core import (
    DANGER, PRIMARY, Act, Card, Choice, Form, Pick, Result, _path, action, choice_field,
    confirm, number, tap, text_field,
)


# ---------------------------------------------------------------------------
# Where I post
# ---------------------------------------------------------------------------

def where_i_post(act: Act, prefs: guild_settings.PostSettings) -> str:
    from ..scheduler import _announce_channel

    posting_in = _announce_channel(act.guild, prefs.announce_channel_id, embed=True)
    where = f"<#{posting_in.id}>" if posting_in else "nowhere, I can't post in any channel"
    chosen = prefs.announce_channel_id
    if chosen is None:
        where += " (picked automatically)"
    elif posting_in is None or posting_in.id != chosen:
        where += f" (I can't use <#{chosen}> any more)"
    return (
        f"Channel: {where}\n"
        f"Daily post: **{'on' if prefs.daily_close_enabled else 'off'}**\n"
        "-# Clock-in reminders go to the same channel, even with the daily post off."
    )


def require_postable(act: Act, channel_id: int) -> None:
    from ..scheduler import missing_post_permissions

    channel = next((c for c in act.guild.text_channels if c.id == channel_id), None)
    if channel is None:
        raise BadInput("That isn't a text channel in this server.")
    missing = missing_post_permissions(channel, act.guild.me)
    if missing:
        raise BadInput(
            f"I can't post in <#{channel.id}> yet. Give me "
            f"**{' and '.join(missing)}** there and try again."
        )


@action("settings")
async def panel(act: Act, *, note: str | None = None) -> Card:
    act.require_manager()
    async with act.economy() as (session, state):
        prefs = await guild_settings.get_settings(session, act.guild_id)
        tax = state.tax_rate
        supply = await money.money_supply(session, act.guild_id)
    lines = [note, ""] if note else ["Everything works without touching this.", ""]
    lines += [where_i_post(act, prefs), "", f"Tax: **{tax * 100:g}%**",
              f"Money in the game: {fmt(supply)} nug"]
    channel = Pick(discord.ui.ChannelSelect(
        placeholder="Pick where I post", row=0, custom_id=f"s:{_path('set_channel', [])}",
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
    ))
    on = prefs.daily_close_enabled
    items = [
        channel,
        tap("Turn the daily post off" if on else "Turn the daily post on", "set_close",
            "off" if on else "on", row=1),
        tap("Let me pick the channel", "set_channel", "default", row=1,
            disabled=prefs.announce_channel_id is None),
        tap("Change tax", "tax", row=2), tap("Start an event", "event", row=2),
        tap("Stats", "stats", row=2), tap("Print money", "print", style=DANGER, row=2),
    ]
    return Card(embed("⚙️ Settings", "\n".join(lines)), items=items)


@action("set_channel")
async def set_channel(act: Act, channel_id: str) -> Card:
    act.require_manager()
    chosen = None if channel_id == "default" else number(channel_id)
    if chosen is not None:
        require_postable(act, chosen)
    async with act.economy() as (session, _):
        await guild_settings.set_announce_channel(session, act.guild_id, chosen)
    return await panel(act, note=f"I'll post in <#{chosen}>." if chosen
                       else "I'll pick a channel myself.")


@action("set_close")
async def set_daily_close(act: Act, setting: str) -> Card:
    act.require_manager()
    async with act.economy() as (session, _):
        await guild_settings.set_daily_close(session, act.guild_id, setting == "on")
    return await panel(act, note=f"The daily post is **{setting}**.")


# ---------------------------------------------------------------------------
# Tax and printing
# ---------------------------------------------------------------------------

@action("tax", form=True)
async def tax_form(act: Act) -> Form:
    act.require_manager()
    async with act.economy() as (_, state):
        tax = state.tax_rate

    async def submit(act: Act, percent: str) -> Card:
        return await panel(act, note=await set_tax(act, percent))

    return Form("Change tax", "tax", submit, percent=text_field(
        "New tax, in percent", example="15", max_length=10,
        hint=f"It's {tax * 100:g}% now. Taken from wages, tips, dividends and sales.",
    ))


async def set_tax(act: Act, percent: str) -> str:
    act.require_manager()
    rate = parse_percent(percent, label="tax rate") / 100
    async with act.economy() as (session, state):
        await economy.set_tax_rate(session, state, rate)
    return f"Tax is now **{rate * 100:.4g}%** on everything players earn from here on."


@action("print", form=True)
async def print_form(act: Act) -> Form:
    act.require_manager()

    async def submit(act: Act, amount: str) -> Card:
        return await ask_print(act, parse_amount(amount))

    return Form(
        "Print money", "print", submit,
        note="New money goes into the pool. Everyone's savings buy less afterwards, and it "
             "can't be undone. You'll see how much before it happens.",
        amount=text_field("How much?", example="10B", max_length=30),
    )


async def ask_print(act: Act, amount: int) -> Card:
    act.require_manager()
    async with act.economy() as (session, state):
        supply = await money.money_supply(session, act.guild_id)
        before = state.inflation_index
        after = economy.projected_index(before, amount, supply)
    drop = (1 - before / after) * 100 if after > 0 else 0.0
    return confirm(
        act,
        f"Print **{fmt(amount)} nug** into the pool?\n\n"
        f"Everyone's money will buy about **{drop:.1f}% less**. This can't be undone.",
        "Print it", "print_yes", amount, supply, title="⚠️ Print money?", danger=True,
    )


@action("print_yes")
async def print_money(act: Act, amount: str, supply: str) -> Card:
    act.require_manager()
    nuggies = number(amount)
    async with act.economy() as (session, state):
        # Only printing changes the supply, so a second tap, or a warning that
        # has gone out of date, never matches.
        if await money.money_supply(session, act.guild_id) != number(supply):
            raise GameError(
                "Money was printed since I asked you that, so the numbers are out of date. "
                "Nothing happened this time. Ask again if you still want to."
            )
        await economy.apply_print(session, state, nuggies)
        pool = state.pool_balance
        inflation = text.inflation_note(state)
    done = embed(f"{emojis.MONEY_PRINTER} Money printed",
                 f"{fmt(nuggies)} new nug went into the pool, which now holds {fmt(pool)}.\n"
                 f"{inflation}")
    return Card(done, items=[tap("Back to settings", "settings")])


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@action("event", form=True)
async def event_form(act: Act) -> Form:
    act.require_manager()
    choices = [Choice("Every industry", "all")]
    choices += [Choice(name.capitalize(), name) for name in config.INDUSTRIES]

    async def submit(act: Act, industry: str, strength: str, headline: str) -> Result:
        card = await start_event(act, industry, strength, headline)
        return Result(await panel(act, note="Your event is live until the day closes."),
                      public=card)

    return Form(
        "Start an event", "event", submit,
        industry=choice_field("Who does it hit?", choices),
        strength=text_field("How hard?", example="2", max_length=10,
                            hint="2 doubles what they make today. 0.5 halves it."),
        headline=text_field("Headline", example="Pipeline rupture in the Gulf",
                            max_length=150),
    )


async def start_event(act: Act, industry: str, strength: str, headline: str) -> Card:
    act.require_manager()
    if industry.strip().lower() in ("all", "market"):
        target, who = events.MARKET_WIDE, "every industry"
        icon = emojis.STOCK_DOWN
    else:
        target = config.normalize_industry(industry)
        if target is None:
            raise BadInput(
                f"I don't know the industry **{safe(industry, 40)}**. Unknown industry; pick "
                f"one of {', '.join(config.INDUSTRIES)}, or `all`."
            )
        who, icon = target, emojis.industry(target)
    try:
        multiplier = float(strength.strip().rstrip("xX×"))
    except ValueError:
        raise BadInput(f"Couldn't read **{safe(strength, 40)}** as a number. Try `2` or `0.5`.")
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise BadInput("The strength has to be above 0. `0.5` halves output, `2` doubles it.")
    if multiplier > 100:
        raise BadInput("That's unrealistically large. The most is 100. A boom is usually 1.5 to 3.")
    if not headline.strip():
        raise BadInput("Give the event a headline.")
    async with act.economy() as (session, state):
        event = await events.create_admin_event(session, state, target, multiplier, headline)
        blurb = event.blurb
        when = text.closes(act.bot, state)
    word = "more" if multiplier > 1 else "less" if multiplier < 1 else "the same"
    return Card(embed(
        f"{emojis.BREAKING_NEWS} Breaking news",
        f"**{safe(blurb, 200)}**\n\n{icon} Companies in {who} make {word} today "
        f"(×{multiplier:g}), and are worth {word} too. It ends {when}.",
    ), items=[tap("Market", "market")])


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

@action("stats")
async def stats(act: Act) -> Card:
    act.require_manager()
    async with act.economy() as (session, state):
        s = await economy.macro_stats(session, state)
        day = gameday.weekday_name(state.game_day).capitalize()
        inflation = text.inflation_note(state)
    card = embed(f"{emojis.TREASURY_POOL} Stats, {day}",
                 "For deciding when to change tax or print.")

    def add(name: str, *lines: str) -> None:
        card.add_field(name=name, value="\n".join(lines), inline=False)

    add("Money supply",
        f"**{abbr(s.money_supply)} nug** in total, {abbr(s.minted_since_start)} of it printed",
        inflation or "No inflation so far")
    add("The pool",
        f"**{abbr(s.pool_balance)} nug**, {s.pool_pct:.1f}% of all money",
        f"Players hold {abbr(s.wallets_total)}, companies {abbr(s.treasuries_total)}",
        f"Recession cap: companies can earn up to {abbr(s.recession_cap)} between them today")
    net = (s.flow_tax + s.flow_printed) - (s.flow_revenue + s.flow_state_wages)
    add(f"Last {s.flow_window_days} workdays",
        f"Companies made {abbr(s.flow_revenue)}",
        f"Wages: {abbr(s.flow_private_wages)} from companies, {abbr(s.flow_state_wages)} "
        "from the state",
        f"Dividends {abbr(s.flow_dividends)}, tax {abbr(s.flow_tax)}, printed "
        f"{abbr(s.flow_printed)}",
        f"From those, the pool went {'up' if net >= 0 else 'down'} **{abbr(abs(net))}**")
    mix = ", ".join(
        f"{emojis.industry(name)} {n}"
        for name, n in sorted(s.industry_counts.items(), key=lambda kv: -kv[1])
    )
    add("Who's playing",
        f"{count(s.players_total, 'player')}, {s.players_employed} with a job, "
        f"{s.players_clocked_in} in today",
        f"{count(s.active_companies, 'company', 'companies')}" + (f": {mix}" if mix else ""))
    add("Who has the money",
        f"The richest player has **{s.top_share:.1f}%** of it",
        f"Gini {s.gini:.2f} (0 is equal, 1 is one person with everything)")
    return Card(card, items=[tap("Back to settings", "settings", style=PRIMARY)])
