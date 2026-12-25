"""Looking around: prices, the leaderboard, and how the economy is doing."""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from .. import emojis
from ..discordutil import embed
from ..ui import core, market


class Market(commands.Cog):
    """Prices, rankings and the state of the economy."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="market", description="Company prices, and shares you can buy")
    async def slash_market(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, market.market)

    @app_commands.command(name="leaderboard", description="The richest players here")
    async def slash_leaderboard(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, market.leaderboard)

    @commands.command(name="market", aliases=["stocks"])
    async def market(self, ctx: commands.Context, page: int = 1) -> None:
        """Company prices, and what moved today."""
        await core.reply(ctx, await market.market(core.Act.from_ctx(ctx), str(max(1, page))))

    @commands.command(name="leaderboard", aliases=["rich"])
    async def leaderboard(self, ctx: commands.Context) -> None:
        """The richest players here."""
        await core.reply(ctx, await market.leaderboard(core.Act.from_ctx(ctx)))

    @commands.command(name="pool")
    async def pool(self, ctx: commands.Context) -> None:
        """The shared pool, tax, and how much money there is."""
        body = await market.pool_text(core.Act.from_ctx(ctx))
        await ctx.send(embed=embed(f"{emojis.TREASURY_POOL} The pool", body))

    @commands.command(name="today")
    async def today(self, ctx: commands.Context) -> None:
        """What day it is, and what's in the news."""
        body = await market.today_text(core.Act.from_ctx(ctx))
        await ctx.send(embed=embed("📅 Today", body))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Market(bot))
