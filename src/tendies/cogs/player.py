"""Playing for yourself: ``/play``, jobs, clocking in, your wallet.

The commands only pick an action from :mod:`tendies.ui.play`. ``$`` versions
answer in the channel; slash versions answer privately.
"""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from .. import discordutil
from ..ui import core, play


class PlayerCog(commands.Cog, name="Player"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # -- slash ------------------------------------------------------------
    @app_commands.command(name="play", description="Your card: money, job, and what to do next")
    async def slash_play(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, play.show_home)

    @app_commands.command(name="jobs", description="See who's hiring and pick a job")
    async def slash_jobs(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, play.jobs)

    @app_commands.command(name="clockin", description="Clock in for today")
    async def slash_clockin(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, play.clock_in)

    @app_commands.command(name="balance", description="Your wallet, shares and streak")
    async def slash_balance(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, play.wallet)

    # -- $ ----------------------------------------------------------------
    @commands.command(name="play")
    async def play(self, ctx: commands.Context) -> None:
        """Your card: money, job, and what to do next."""
        await core.reply(ctx, await play.show_home(core.Act.from_ctx(ctx)))

    @commands.command(name="balance", aliases=["bal"])
    async def balance(self, ctx: commands.Context) -> None:
        """Your wallet, job, net worth, and shares."""
        await core.reply(ctx, await play.wallet(core.Act.from_ctx(ctx)))

    @commands.command(name="jobs")
    async def jobs(self, ctx: commands.Context, page: int = 1) -> None:
        """Everyone who's hiring."""
        await core.reply(ctx, await play.jobs(core.Act.from_ctx(ctx), str(max(1, page))))

    @commands.command(name="apply")
    async def apply(self, ctx: commands.Context, job_id: str) -> None:
        """Apply for a job by the number shown in the jobs list."""
        wanted = core.number(
            str(job_id).strip().lstrip("#"),
            "Give me a job's number from the list, like `12`. **/jobs** has them all.",
        )
        await core.reply(ctx, await play.apply(core.Act.from_ctx(ctx), str(wanted)))

    @commands.command(name="clockin")
    async def clockin(self, ctx: commands.Context) -> None:
        """Clock in, so you get paid when the day closes."""
        await core.reply(ctx, await play.clock_in(core.Act.from_ctx(ctx)))

    @commands.command(name="clockout")
    async def clockout(self, ctx: commands.Context) -> None:
        """Go home early and give up today's wage."""
        await core.reply(ctx, await play.clock_out(core.Act.from_ctx(ctx)))

    @commands.command(name="reminders")
    async def reminders(self, ctx: commands.Context, setting: str = "") -> None:
        """Turn the forgot-to-clock-in ping on or off."""
        choice = setting.strip().lower()
        if choice in ("on", "yes", "enable", "true"):
            choice = "on"
        elif choice in ("off", "no", "disable", "false"):
            choice = "off"
        else:
            prefix = discordutil.display_prefix(ctx)
            await ctx.send(
                f"Use `{prefix}reminders on` or `{prefix}reminders off`. When they're on, I "
                "ping you on workdays you forget to clock in."
            )
            return
        await core.reply(ctx, await play.remind(core.Act.from_ctx(ctx), choice))

    @commands.command(name="quit")
    async def quit(self, ctx: commands.Context, ticker: str | None = None) -> None:
        """Leave your job. You keep the shares you've earned."""
        await core.reply(ctx, await play.ask_quit(core.Act.from_ctx(ctx), ticker))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PlayerCog(bot))
