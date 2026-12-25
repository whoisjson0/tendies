"""Raising money, trading shares, dividends and buyouts."""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from .. import discordutil, emojis
from ..discordutil import parse_amount
from ..errors import BadInput
from ..ui import company, core, market
from .company import suggest_held


def _parse_listing_id(raw: str) -> str:
    return str(core.number(
        str(raw).strip().lstrip("#"),
        "Give me a listing number, like `12`. **Shares for sale** on **/market** has them all.",
    ))


def _parse_listings_args(first: str | None, second: str | None) -> tuple[str, str]:
    """``[ticker] [page]``. Tickers can be all digits, so a lone number is a
    page; ``$listings 123 1`` is how you ask for the company **123**."""
    if first is None:
        return market.ALL, "1"
    if second is None:
        if first.isascii() and first.isdigit():
            return market.ALL, first[:9]
        return first, "1"
    if not (second.isascii() and second.isdigit()):
        raise BadInput("Put the ticker first and the page second, like `MOON 2`.")
    return first, second[:9]


class CapitalCog(commands.Cog, name="Capital"):
    """Raising money, trading shares, dividends and buyouts."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="sell", description="Put some of your shares up for sale")
    @app_commands.describe(ticker="Whose shares? Leave it out to pick from a list")
    @app_commands.autocomplete(ticker=suggest_held)
    async def slash_sell(self, interaction: discord.Interaction, ticker: str | None = None) -> None:
        await core.run(interaction, lambda act: market.sell_form(act, ticker), form=True)

    # -- funding rounds ---------------------------------------------------
    @commands.command(name="raise", aliases=["fundraise"])
    async def raise_round(
        self, ctx: commands.Context, ticker: str, amount: str, equity_pct: str
    ) -> None:
        """Raise money for your company by selling new shares."""
        await core.reply(ctx, await company.open_round(
            core.Act.from_ctx(ctx), ticker, amount, equity_pct
        ))

    @commands.command(name="closeround")
    async def close_round(self, ctx: commands.Context, ticker: str) -> None:
        """Stop raising money. What's in stays in. Asks first."""
        await core.reply(ctx, await company.ask_close_round(core.Act.from_ctx(ctx), ticker))

    @commands.command(name="invest")
    async def invest(self, ctx: commands.Context, ticker: str, amount: str) -> None:
        """Put money into a company that's raising."""
        await core.reply(ctx, await market.invest(
            core.Act.from_ctx(ctx), ticker, parse_amount(amount)
        ))

    # -- trading shares ---------------------------------------------------
    @commands.command(name="sell")
    async def sell(self, ctx: commands.Context, ticker: str, shares: str, price: str) -> None:
        """Put shares up for sale as one lot."""
        await core.reply(ctx, await market.sell(
            core.Act.from_ctx(ctx), ticker, shares, parse_amount(price)
        ))

    @commands.command(name="listings")
    async def listings(
        self, ctx: commands.Context, ticker: str | None = None, page: str | None = None
    ) -> None:
        """Shares other players are selling."""
        wanted, number = _parse_listings_args(ticker, page)
        await core.reply(ctx, await market.listings(core.Act.from_ctx(ctx), number, wanted))

    @commands.command(name="buy")
    async def buy(self, ctx: commands.Context, listing_id: str) -> None:
        """Buy a lot of shares."""
        await core.reply(ctx, await market.show_lot(
            core.Act.from_ctx(ctx), _parse_listing_id(listing_id)
        ))

    @commands.command(name="unlist")
    async def unlist(self, ctx: commands.Context, listing_id: str) -> None:
        """Take a listing down."""
        await core.reply(ctx, await market.unlist(
            core.Act.from_ctx(ctx), _parse_listing_id(listing_id)
        ))

    # -- company money ----------------------------------------------------
    @commands.command(name="deposit")
    async def deposit(self, ctx: commands.Context, ticker: str, amount: str) -> None:
        """Move money from your wallet into your company."""
        await core.reply(ctx, await company.deposit(
            core.Act.from_ctx(ctx), ticker, parse_amount(amount)
        ))

    @commands.command(name="dividend", aliases=["div"])
    async def dividend(self, ctx: commands.Context, ticker: str, amount: str) -> None:
        """Pay your company's money out to its shareholders."""
        paid = await company.pay_dividend(core.Act.from_ctx(ctx), ticker, parse_amount(amount))
        await ctx.send(embed=discordutil.embed(f"{emojis.DIVIDEND} Dividend paid", paid))

    # -- buyouts ----------------------------------------------------------
    @commands.command(name="acquire")
    async def acquire(
        self, ctx: commands.Context, acquirer: str, target: str, offer: str
    ) -> None:
        """Offer to buy another company with your company's money."""
        result = await company.bid(
            core.Act.from_ctx(ctx), acquirer, target, parse_amount(offer)
        )
        await core.reply(ctx, result)

    @commands.command(name="accept")
    async def accept(
        self, ctx: commands.Context, acquirer: str, target: str | None = None
    ) -> None:
        """Accept a buyout offer for your company. Asks first."""
        await core.reply(ctx, await company.accept(core.Act.from_ctx(ctx), acquirer, target))

    @commands.command(name="decline")
    async def decline(
        self, ctx: commands.Context, acquirer: str, target: str | None = None
    ) -> None:
        """Turn down a buyout offer."""
        await core.reply(ctx, await company.decline(core.Act.from_ctx(ctx), acquirer, target))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CapitalCog(bot))
