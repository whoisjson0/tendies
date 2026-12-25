"""Help: one short screen for ``/help``, and the full ``$`` command list.

``$help`` lists every typed command and ``$help <command>`` explains one. The
numbers here come from :mod:`config` or the server's own state, so help can't
drift away from the game.
"""

from __future__ import annotations

import discord
from discord.ext import commands

from . import config, emojis
from .discordutil import display_prefix, safe
from .formatting import fmt
from .models import ServerState
from .services import companies
from .ui import core, play  # noqa: F401  (play registers the Play button)

NUGGIE_GOLD = 0xF1C40F


# ---------------------------------------------------------------------------
# Curated, authoritative command catalog. Keyed by primary command name.
# ---------------------------------------------------------------------------

#: One-line summary shown in the landing menu.
SUMMARY: dict[str, str] = {
    "play": "your card: money, job, and what to do next",
    "balance": "your wallet, shares and streak",
    "jobs": "who's hiring",
    "apply": "apply for a job by its number in the list",
    "clockin": "show up for work today, so you get paid",
    "clockout": "go home early and give up today's wage",
    "reminders": "get a ping on days you forget to clock in",
    "quit": "leave your job",
    "found": "start your own company",
    "company": "look at a company, or run your own",
    "postjob": "post a job at your company",
    "closejob": "take a job posting down",
    "applicants": "see who applied to your company",
    "hire": "hire someone who applied",
    "fire": "let someone go",
    "promote": "give someone who works for you a raise",
    "raise": "raise money by selling new shares",
    "deposit": "move your own money into your company",
    "closeround": "stop raising money and keep what came in",
    "invest": "put money into a company that's raising",
    "sell": "put some of your shares up for sale",
    "listings": "shares other players are selling",
    "buy": "buy a lot of shares",
    "unlist": "take a listing down",
    "dividend": "pay your company's money out to its shareholders",
    "acquire": "offer to buy another company",
    "accept": "accept a buyout offer",
    "decline": "turn down a buyout offer",
    "market": "company prices, and what moved today",
    "leaderboard": "the richest players here",
    "pool": "the shared pool, tax, and how much money there is",
    "today": "what day it is, and what's in the news",
    "print": "print money into the pool",
    "taxrate": "set the tax",
    "setday": "move the testing calendar (testing mode only)",
    "event": "make news that moves an industry",
    "stats": "how the whole economy is doing",
    "forcetick": "close a testing day (testing mode only)",
    "channel": "choose where I post, or mute the daily post",
    "invite": "add Tendies to another server",
}

#: Friendly usage string (without the prefix). Hand-written because the raw
#: function signatures (e.g. ``*, args``) don't read well.
USAGE: dict[str, str] = {
    "play": "play",
    "balance": "balance",
    "jobs": "jobs [page]",
    "apply": "apply <job_id>",
    "clockin": "clockin",
    "clockout": "clockout",
    "reminders": "reminders <on | off>",
    "quit": "quit [ticker]",
    "found": "found <ticker> <name> <industry>",
    "company": "company [ticker]",
    "postjob": "postjob <ticker>",
    "closejob": "closejob <ticker>",
    "applicants": "applicants <ticker>",
    "hire": "hire <ticker> <letter | @user>",
    "fire": "fire <ticker> <@user>",
    "promote": "promote <@employee> <% raise>",
    "raise": "raise <ticker> <amount> <equity%>",
    "deposit": "deposit <ticker> <amount>",
    "closeround": "closeround <ticker>",
    "invest": "invest <ticker> <amount>",
    "sell": "sell <ticker> <shares> <price>",
    "listings": "listings [ticker] [page]",
    "buy": "buy <listing id>",
    "unlist": "unlist <listing id>",
    "dividend": "dividend <ticker> <amount>",
    "acquire": "acquire <yourTicker> <targetTicker> <offer>",
    "accept": "accept <acquirerTicker>",
    "decline": "decline <acquirerTicker>",
    "market": "market [page]",
    "leaderboard": "leaderboard",
    "pool": "pool",
    "today": "today",
    "print": "print <amount>",
    "taxrate": "taxrate <percent>",
    "setday": "setday <weekday>",
    "event": 'event <industry> <strength> "<headline>"',
    "stats": "stats",
    "forcetick": "forcetick",
    "channel": "channel [#channel | here | on | off | default]",
    "invite": "invite",
}

def _investor_rule() -> str:
    needed = (config.ACCREDITED_THRESHOLD * config.INCOME_WINDOW_DAYS
              / config.BUSINESS_DAYS_PER_YEAR)
    return (
        f"You have to be an **accredited investor**, which means at least {fmt(needed)} nug of "
        f"pay in your last {config.INCOME_WINDOW_DAYS} workdays (that's "
        f"{fmt(config.ACCREDITED_THRESHOLD)} a year). Dividends from a company you own don't "
        "count."
    )


#: Shown under "Good to know". ``found`` also gets live numbers (below).
EXTRAS: dict[str, str] = {
    "apply": "State jobs hire you on the spot. Anywhere else, the owner decides.",
    "clockin": (
        "You aren't paid when you clock in. You're paid when the day closes at midnight, and "
        "only if you showed up. Then you get one short shift, which can tip. No clocking in on "
        "weekends, but there's a side gig.\n"
        "Clock in every workday and you get a one-time bonus at "
        f"{', '.join(str(d) for d, _ in config.STREAK_MILESTONES)} days."
    ),
    "promote": (
        "It comes out of your company from the next close on. `10`, `10%` and `0.5` all work, "
        "and a number is always a percent."
    ),
    "postjob": (
        "I'll ask two questions. Reply `cancel` to stop. One job can give away at most "
        f"{config.MAX_JOB_GRANT_FRACTION:.0%} of the company, over at least "
        f"{config.MIN_GRANT_VEST_DAYS} workdays. You can hire as many people for it as you like."
    ),
    "closejob": (
        "Nobody new can apply, and whoever was waiting gets a no. People you already hired keep "
        "working. If several jobs are open, I'll ask which."
    ),
    "quit": (
        "You keep the shares you've earned and lose the rest. If you're clocked in, clock out "
        "first or wait for the day to close. I'll ask before you go."
    ),
    "raise": (
        "People put in money and get new shares, so everyone's slice shrinks, yours included. "
        f"One round can sell at most {config.MAX_ROUND_EQUITY_PCT}%. "
        "`10`, `10%` and `0.5` all work, and a number is always a percent."
    ),
    "invest": (
        f"{_investor_rule()} You can't invest in your own company. Move money in with "
        "`deposit` instead."
    ),
    "sell": (
        "Shares can be a number (`50K`), a percent of what you hold (`25%`), or `all`. The price "
        "is for the whole lot. You keep the shares, and their dividends, until someone buys. "
        f"You pay tax on the sale. Up to {config.MAX_OPEN_LISTINGS} at a time. Selling shares "
        "doesn't give up control of a company."
    ),
    "listings": (
        "**Worth about** is what the game thinks the lot is worth today. A number on its own is "
        "a page; for a company called 123, put the page after it, like `123 1`."
    ),
    "buy": (
        f"Workdays only. {_investor_rule()} The owner can always buy their own company back. "
        "You see the price before you decide."
    ),
    "unlist": "You can take your own down. Managers can take down any.",
    "channel": (
        "**Manager only.** Pick a channel, or `here`. `off` and `on` mute and unmute the daily "
        "post. `default` lets me pick. Reminders still go there when the daily post is off."
    ),
    "dividend": "Split by how many shares each person holds. Taxed like a wage. Workdays only.",
    "acquire": (
        "Your company pays the other company's shareholders, so it needs the money in the bank. "
        "Offer at least what they have in theirs. You get their money and open jobs; their "
        "staff have to apply again."
    ),
    "market": "Prices move with what companies make and what's in the news. They hold still on "
              "weekends.",
    "print": (
        "**Manager only.** New money goes into the pool and everyone's savings buy less. It "
        "can't be undone, so I ask first."
    ),
    "taxrate": (
        "**Manager only.** Taken from wages, tips, dividends and sales, and put back in the "
        "pool. A number is always a percent, so `0.15` means 0.15%, not 15%."
    ),
    "event": (
        "**Manager only.** `2` doubles what an industry makes today, `0.5` halves it, and `all` "
        "hits everyone. A second event for the same industry today replaces the first."
    ),
    "forcetick": "**Manager only.** For testing. Closes the day right away.",
    "stats": "**Manager only.** Helps you decide when to change tax or print.",
}

#: Ordered categories for the landing menu: (emoji, heading, command names).
CATEGORIES: list[tuple[str, str, list[str]]] = [
    (emojis.HIRING, "You",
     ["play", "balance", "jobs", "apply", "clockin", "clockout", "reminders", "quit"]),
    (emojis.FACTORY, "Your company",
     ["found", "company", "postjob", "closejob", "applicants",
      "hire", "fire", "promote"]),
    (emojis.STOCK_UP, "Money and shares",
     ["deposit", "raise", "closeround", "invest", "sell", "listings", "buy",
      "unlist", "dividend", "acquire", "accept", "decline"]),
    (emojis.LEADERBOARD, "Looking around",
     ["market", "leaderboard", "pool", "today", "invite"]),
    (emojis.MONEY_PRINTER, "Managers",
     ["print", "taxrate", "setday", "event", "stats", "forcetick", "channel"]),
]

#: Commands that only work when the bot runs an accelerated/testing calendar.
#: Hidden from the ``$help`` landing page on a normal (wall-clock) server so
#: Managers aren't pointed at controls that will just refuse them.
ACCELERATED_ONLY: frozenset[str] = frozenset({"setday", "forcetick"})


#: Title-bar emoji per command (falls back to the nuggie).
_TITLE_EMOJI: dict[str, str] = {
    name: emoji
    for emoji, _heading, names in CATEGORIES
    for name in names
}


# ---------------------------------------------------------------------------
# Pure builders (unit-testable; no Discord state, no DB).
# ---------------------------------------------------------------------------

_ORDINALS = ("1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th")


def _ordinal(n: int) -> str:
    return _ORDINALS[n - 1] if 1 <= n <= len(_ORDINALS) else f"{n}th"


def fee_ladder(base: int, multiplier: int, *, rungs: int = 5) -> list[tuple[str, int]]:
    """The founding-fee schedule: ``[(ordinal, fee), ...]`` for the first
    ``rungs`` companies, using the same formula as the founding service
    (``fee = base * multiplier ** owned``)."""
    return [(_ordinal(i + 1), int(base * (multiplier ** i))) for i in range(rungs)]


def industries_field() -> str:
    """Every industry, and a hint that common aliases work."""
    cells = [f"{emojis.industry(i)} {i.capitalize()}" for i in config.INDUSTRIES]
    return (f"{', '.join(cells)}\n-# Common aliases work too, like `mining` for materials or "
            "`retail` for consumer.")


def help_buttons() -> list:
    return [core.tap("Play", "play", style=core.PRIMARY)]


def build_help_embed(prefix: str) -> discord.Embed:
    """``/help``: the whole game on one screen."""
    bonuses = ", ".join(str(days) for days, _ in config.STREAK_MILESTONES)
    return discord.Embed(
        title=f"{emojis.NUGGIE} Tendies",
        description=(
            "Everyone in this server shares one economy. You start with nothing, get a job, "
            "start a company, and hire each other.\n\n"
            "**How a day works**\n"
            "Clock in. Do your shift, which can tip. When the day closes at midnight, you get "
            "your wage. Weekends have a side gig instead.\n"
            f"Clock in {bonuses} workdays in a row for bonuses.\n\n"
            "**What to type**\n"
            "**/play** is your card, and it always shows the next step\n"
            "**/jobs** and **/clockin** for work, **/balance** for your money\n"
            "**/found** to start a company, **/company** to run it\n"
            "**/market**, **/sell** and **/leaderboard** once you have some money\n"
            "**/settings** for Managers, **/invite** to share me, **/bug** if I break\n\n"
            f"-# Rather type? `{prefix}help` lists every `{prefix}` command."
        ),
        color=NUGGIE_GOLD,
    )


def build_landing_embed(prefix: str, *, accelerated: bool = False) -> discord.Embed:
    """``$help``: every typed command. Testing-only ones are left out unless
    the bot runs in accelerated mode, since they'd just refuse."""
    embed = discord.Embed(
        title=f"{emojis.NUGGIE} Every typed command",
        description=(
            "New here? Type **/play** and follow the buttons. You never need anything below.\n\n"
            f"`{prefix}help <command>` explains one, like `{prefix}help found`. Found a bug? "
            "Use **/bug**."
        ),
        color=NUGGIE_GOLD,
    )
    for emoji, heading, names in CATEGORIES:
        lines = [
            f"`{prefix}{name}` {SUMMARY[name]}"
            for name in names
            if accelerated or name not in ACCELERATED_ONLY
        ]
        embed.add_field(name=f"{emoji} {heading}", value="\n".join(lines), inline=False)
    return embed


def build_welcome_embed() -> discord.Embed:
    """Posted once when the bot joins a server, above a Start playing button."""
    return discord.Embed(
        title=f"{emojis.NUGGIE} Tendies is here",
        description=(
            "Everyone in this server is now broke, and in the same economy. Get a job, start a "
            "company, hire your friends.\n\n"
            "Tap the button, or type **/play** any time. There's nothing to set up. Managers can "
            "choose where I post with **/settings**."
        ),
        color=NUGGIE_GOLD,
    )


def build_command_embed(
    prefix: str,
    name: str,
    *,
    aliases: list[str] | None = None,
    full_help: str | None = None,
    extra_fields: list[tuple[str, str]] | None = None,
) -> discord.Embed:
    """Per-command detail page."""
    title_emoji = _TITLE_EMOJI.get(name, emojis.NUGGIE)
    summary = SUMMARY.get(name, "")
    if not summary and full_help:
        summary = full_help.strip().splitlines()[0]
    embed = discord.Embed(
        title=f"{title_emoji} {prefix}{name}",
        description=summary or None,
        color=NUGGIE_GOLD,
    )
    usage = USAGE.get(name, name)
    embed.add_field(name="Usage", value=f"`{prefix}{usage}`", inline=False)
    if aliases:
        embed.add_field(
            name="Aliases",
            value=", ".join(f"`{prefix}{a}`" for a in aliases),
            inline=False,
        )
    note = EXTRAS.get(name)
    if note:
        embed.add_field(name="Good to know", value=note, inline=False)
    for fname, fvalue in (extra_fields or []):
        embed.add_field(name=fname, value=fvalue, inline=False)
    return embed


def build_cog_embed(prefix: str, heading: str, names: list[str]) -> discord.Embed:
    embed = discord.Embed(title=f"{emojis.NUGGIE} {heading}", color=NUGGIE_GOLD)
    for name in names:
        if name not in SUMMARY:
            continue
        embed.add_field(
            name=f"`{prefix}{USAGE.get(name, name)}`",
            value=SUMMARY[name],
            inline=False,
        )
    return embed


# ---------------------------------------------------------------------------
# The HelpCommand subclass wired into the bot.
# ---------------------------------------------------------------------------

class TendiesHelp(commands.HelpCommand):
    """Custom help. ``$help`` → landing page; ``$help <cmd>`` → detail."""

    def __init__(self) -> None:
        super().__init__(
            command_attrs={"help": "Show how to play, or details for a command."}
        )

    async def send_bot_help(self, mapping) -> None:  # noqa: ARG002
        prefix = display_prefix(self.context)
        settings = getattr(self.context.bot, "settings", None)
        accelerated = bool(getattr(settings, "accelerated_mode", False))
        card = core.Card(
            build_landing_embed(prefix, accelerated=accelerated), items=help_buttons()
        )
        await self.get_destination().send(**card.sendable())

    async def send_command_help(self, command: commands.Command) -> None:
        prefix = display_prefix(self.context)
        extra_fields = await self._dynamic_fields(command.name)
        await self.get_destination().send(
            embed=build_command_embed(
                prefix,
                command.name,
                aliases=list(command.aliases),
                full_help=command.help,
                extra_fields=extra_fields,
            )
        )

    async def send_cog_help(self, cog: commands.Cog) -> None:
        prefix = display_prefix(self.context)
        names = [c.name for c in cog.get_commands()]
        heading = cog.qualified_name
        await self.get_destination().send(
            embed=build_cog_embed(prefix, heading, names)
        )

    async def send_group_help(self, group) -> None:  # pragma: no cover - no groups
        await self.send_command_help(group)

    async def send_error_message(self, error: str) -> None:
        await self.get_destination().send(f"⚠️ {error}")

    async def command_not_found(self, string: str) -> str:
        prefix = display_prefix(self.context)
        return (
            f"No command called **{safe(string, 40)}**. Type `{prefix}help` for the full "
            "list, or **/play** to just play."
        )

    async def _dynamic_fields(self, name: str) -> list[tuple[str, str]]:
        """Live, server-specific fields. Only ``$found`` needs them: the real
        industry set and the actual fee ladder for this guild + caller."""
        if name != "found":
            return []
        fields: list[tuple[str, str]] = [("Industries", industries_field())]

        ctx = self.context
        if ctx.guild is None:
            return fields  # DMs have no economy; show the static industry list only

        async with ctx.bot.db.session() as session:
            state = await session.get(ServerState, ctx.guild.id)
            if state is None:
                return fields
            next_fee, owned = await companies.founding_fee(session, state, ctx.author.id)
            base, mult = int(state.base_founding_fee), int(state.fee_multiplier)

        ladder = fee_ladder(base, mult)
        ladder_str = ", ".join(f"{nth}: {fmt(fee)}" for nth, fee in ladder)
        fee_value = (
            f"Each one costs {mult} times the last:\n{ladder_str} nug\n"
            f"You own **{owned}**, so your next costs **{fmt(next_fee)} nug**. You get all "
            f"**{fmt(config.SHARES_AT_FOUNDING)}** shares."
        )
        fields.append(("What it costs", fee_value))
        return fields
