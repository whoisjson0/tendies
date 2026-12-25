"""Manager controls typed as ``$`` commands. ``/settings`` has the same ones as
buttons; both run the actions in :mod:`tendies.ui.settings`, which check for
Manager themselves."""

from __future__ import annotations

import shlex

from discord.ext import commands

from .. import emojis, gameday, tick
from ..discordutil import embed, parse_amount
from ..errors import BadInput
from ..scheduler import daily_post
from ..services import economy
from ..ui import core, settings


def _require_accelerated_mode(bot) -> None:
    """Keep calendar rewrites out of production's wall-clock economy."""
    if not bool(getattr(bot.settings, "accelerated_mode", False)):
        raise BadInput(
            "This command is available only when accelerated/testing mode is enabled."
        )


def _parse_event_args(raw: str) -> tuple[str, str, str]:
    """``<industry> <strength> "<headline>"``, the headline optionally quoted."""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    if len(tokens) < 3:
        raise BadInput(
            "**/settings** has a form for this. Usage here: `<industry> <strength> <headline>`, "
            'like `energy 0.4 "Pipeline rupture in the Gulf"`.'
        )
    return tokens[0], tokens[1], " ".join(tokens[2:])


class AdminCog(commands.Cog, name="Manager"):
    """Tax, printing, events and stats, for Managers."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.command(name="print")
    async def print_money_cmd(self, ctx: commands.Context, amount: str) -> None:
        """Print money into the pool. Asks first."""
        act = core.Act.from_ctx(ctx)
        act.require_manager()
        await core.reply(ctx, await settings.ask_print(act, parse_amount(amount)))

    @commands.command(name="taxrate")
    async def taxrate_cmd(self, ctx: commands.Context, percent: str) -> None:
        """Set the tax on everything players earn."""
        note = await settings.set_tax(core.Act.from_ctx(ctx), percent)
        await ctx.send(embed=embed(f"{emojis.TREASURY_POOL} Tax changed", note))

    @commands.command(name="setday")
    async def setday_cmd(self, ctx: commands.Context, weekday: str) -> None:
        """Move the testing calendar to a weekday."""
        act = core.Act.from_ctx(ctx)
        act.require_manager()
        _require_accelerated_mode(self.bot)
        async with act.economy() as (session, state):
            await economy.set_day(session, state, weekday)
            day, is_open = state.game_day, gameday.is_business_day(state.game_day)
        await ctx.send(embed=embed(
            "📅 Calendar moved",
            f"It's now **{day:%A}** ({day.isoformat()}). The market is "
            f"{'open' if is_open else 'closed'}.",
        ))

    @commands.command(name="event")
    async def event_cmd(self, ctx: commands.Context, *, raw: str = "") -> None:
        """Make news that moves an industry for the rest of the day."""
        act = core.Act.from_ctx(ctx)
        act.require_manager()
        await core.reply(ctx, await settings.start_event(act, *_parse_event_args(raw)))

    @commands.command(name="stats", aliases=["macro", "dashboard"])
    async def stats_cmd(self, ctx: commands.Context) -> None:
        """How the whole economy is doing."""
        await core.reply(ctx, await settings.stats(core.Act.from_ctx(ctx)))

    @commands.command(name="forcetick")
    async def forcetick_cmd(self, ctx: commands.Context) -> None:
        """Close a testing day now."""
        act = core.Act.from_ctx(ctx)
        act.require_manager()
        _require_accelerated_mode(self.bot)
        async with act.economy() as (session, state):
            report = await tick.run_tick(session, state)
        if report.closed:
            await ctx.send(embed=embed(
                f"🌙 {report.weekday.capitalize()} closed",
                "It was a weekend, so nobody got paid and nothing was made.",
            ))
            return
        await core.reply(ctx, await daily_post(self.bot, report))


async def setup(bot) -> None:
    await bot.add_cog(AdminCog(bot))
