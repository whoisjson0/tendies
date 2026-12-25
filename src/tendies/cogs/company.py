"""Starting and running a company."""

from __future__ import annotations

import logging
import re

import discord
from discord import app_commands
from discord.ext import commands
from sqlalchemy import select

from .. import discordutil, emojis
from ..errors import BadInput, NotFound
from ..models import Company, Holding
from ..money import MAX_INT64
from ..services import companies
from ..ui import company, core

log = logging.getLogger("tendies")

#: a/b/c… letters for ``$hire MOON a``, in the order people applied.
_LETTERS = "abcdefghijklmnopqrstuvwxyz"

#: Replies that abort an interactive flow at any prompt.
_CANCEL_WORDS = ("cancel", "abort", "stop", "quit", "nevermind", "never mind")

_JOB_FIELDS = "`<title> | <pay per day> | <shares, or 0> | <workdays to earn them, or 0>`"


# ---------------------------------------------------------------------------
# Ticker suggestions while typing a slash command
# ---------------------------------------------------------------------------

async def _suggest(interaction, current: str, stmt) -> list[app_commands.Choice[str]]:
    if interaction.guild_id is None:
        return []
    typed = current.strip().lower()
    try:
        async with interaction.client.db.session() as session:
            rows = (await session.execute(
                stmt.where(
                    Company.guild_id == interaction.guild_id,
                    Company.active == True,  # noqa: E712
                ).order_by(Company.is_state, Company.ticker)
            )).all()
    except Exception:
        # Suggestions are a nicety: the command works without them.
        log.exception("Ticker suggestions failed in guild %s", interaction.guild_id)
        return []
    return [
        app_commands.Choice(name=discordutil.plain(f"{ticker}: {name}", 100), value=ticker)
        for ticker, name in rows
        if typed in ticker.lower() or typed in name.lower()
    ][:25]


async def suggest_companies(interaction: discord.Interaction, current: str):
    return await _suggest(interaction, current, select(Company.ticker, Company.name))


async def suggest_held(interaction: discord.Interaction, current: str):
    return await _suggest(
        interaction, current,
        select(Company.ticker, Company.name)
        .join(Holding, Holding.company_id == Company.id)
        .where(Holding.user_id == interaction.user.id, Holding.shares > 0),
    )


# ---------------------------------------------------------------------------
# Reading typed arguments
# ---------------------------------------------------------------------------

def _parse_found(raw: str) -> tuple[str, str, str]:
    """``MOON "Moon Mining" materials``: ticker first, industry last, and
    everything between is the name."""
    tokens = (raw or "").split()
    if len(tokens) < 3:
        raise BadInput(
            "**/found** gives you a form for this. Usage here: `<ticker> <name> <industry>`, "
            'like `MOON "Moon Mining" materials`.'
        )
    name = " ".join(tokens[1:-1]).strip().strip('"').strip("'").strip()
    if not name:
        raise BadInput("A company needs a name between the ticker and the industry.")
    return tokens[0], name, tokens[-1]


def _is_cancel(text: str | None) -> bool:
    return (text or "").strip().casefold() in _CANCEL_WORDS


def _parse_user_id(token: str) -> int | None:
    """A mention (``<@123>`` / ``<@!123>``) or a bare numeric id."""
    match = re.fullmatch(r"<@!?(\d+)>|(\d+)", token.strip())
    if not match or len(token) > 30:
        return None
    user_id = int(match.group(1) or match.group(2))
    return user_id if user_id <= MAX_INT64 else None


def _parse_job_fields(raw: str) -> tuple[str, int, int, int]:
    """Parse the 4 pipe-separated job fields into
    ``(title, daily_wage, equity_shares, vest_days)``."""
    parts = [p.strip() for p in (raw or "").split("|")]
    if len(parts) != 4:
        raise BadInput(
            f"I need exactly 4 fields with `|` between them: {_JOB_FIELDS}."
        )
    title = parts[0]
    if not title:
        raise BadInput("The job needs a title (that's the first field).")
    # The wage goes through the shared money parser, so `5K`/`1.5M` work here
    # exactly as they do in `$print`, `$invest`, and `$dividend`.
    daily_wage = discordutil.parse_amount(parts[1])
    equity_shares = company.whole_number(parts[2], "Shares")
    vest_days = company.whole_number(parts[3], "Workdays")
    return title, daily_wage, equity_shares, vest_days


def _resolve_selector(
    selector: str, applicants: list["companies.ApplicantInfo"]
) -> int:
    """Turn a hire selector (letter, mention, or id) into an application_id."""
    sel = selector.strip()

    # Letter selector (a, b, c, ...).
    if len(sel) == 1 and sel.lower() in _LETTERS:
        idx = _LETTERS.index(sel.lower())
        if idx >= len(applicants):
            raise NotFound(f"There's no applicant **{sel}**. {len(applicants)} waiting.")
        return applicants[idx].application_id

    # Mention / id selector.
    uid = _parse_user_id(sel)
    if uid is not None:
        matches = [a for a in applicants if a.user_id == uid]
        if not matches:
            raise NotFound("They haven't applied here.")
        return matches[0].application_id

    raise BadInput(
        "Pick an applicant by letter, like `a` for the first, or by mention."
    )


class CompanyCog(commands.Cog, name="Companies"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # -- slash ------------------------------------------------------------
    @app_commands.command(name="company", description="Look at a company, or run your own")
    @app_commands.describe(ticker="Leave it out to see your own")
    @app_commands.autocomplete(ticker=suggest_companies)
    async def slash_company(
        self, interaction: discord.Interaction, ticker: str | None = None
    ) -> None:
        await core.run(interaction, lambda act: company.show_company(act, ticker))

    @app_commands.command(name="found", description="Start your own company")
    async def slash_found(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, company.found_form, form=True)

    # -- $ ----------------------------------------------------------------
    @commands.command(name="found")
    async def found(self, ctx: commands.Context, *, args: str = "") -> None:
        """Start your own company."""
        ticker, name, industry = _parse_found(args)
        await core.reply(ctx, await company.found(
            core.Act.from_ctx(ctx), name, ticker, industry
        ))

    @commands.command(name="company")
    async def company(self, ctx: commands.Context, ticker: str | None = None) -> None:
        """Look at a company, or your own if you don't say which."""
        await core.reply(ctx, await company.show_company(core.Act.from_ctx(ctx), ticker))

    @commands.command(name="postjob")
    async def postjob(self, ctx: commands.Context, ticker: str) -> None:
        """Post a job at your company, by answering two questions."""
        act = core.Act.from_ctx(ctx)
        async with act.economy() as (session, state):  # don't question a non-owner
            ticker = (await company._require_mine(act, session, state, ticker)).ticker

        answer = await self._ask(
            ctx,
            f"Reply with {_JOB_FIELDS}, like `Barista | 5K | 0 | 0`. Reply `cancel` to stop.\n"
            "-# Tapping **Post a job** on **/company** gives you a form instead.",
        )
        if answer is None:
            return
        try:
            fields = _parse_job_fields(answer)
        except BadInput as error:
            # One typo shouldn't throw the whole thing away. A second one does.
            answer = await self._ask(ctx, f"⚠️ {error}\nTry again: {_JOB_FIELDS} (or `cancel`).")
            if answer is None:
                return
            fields = _parse_job_fields(answer)
        description = await self._ask(ctx, "Now describe the job (or `cancel`).")
        if description is None:
            return
        title, wage, shares, days = fields
        await core.reply(ctx, await company.post_job(
            act, ticker, title, description, wage, shares, days
        ))

    async def _ask(self, ctx: commands.Context, question: str) -> str | None:
        """The author's answer, or ``None`` once they've been told it's off."""
        answer = await discordutil.prompt_text(ctx, question)
        if answer is None:
            await ctx.send("⌛ Timed out. No job was posted.")
        elif _is_cancel(answer):
            await ctx.send("Cancelled. No job was posted.")
            answer = None
        return answer

    @commands.command(name="closejob")
    async def closejob(self, ctx: commands.Context, ticker: str) -> None:
        """Take down one of your job postings. Asks first."""
        await core.reply(ctx, await company.ask_close_job(core.Act.from_ctx(ctx), "1", ticker))

    @commands.command(name="applicants")
    async def applicants(self, ctx: commands.Context, ticker: str) -> None:
        """Who applied to your company."""
        await core.reply(ctx, await company.applicants(core.Act.from_ctx(ctx), "1", ticker))

    @commands.command(name="hire")
    async def hire(self, ctx: commands.Context, ticker: str, selector: str) -> None:
        """Hire an applicant, by letter (first is a) or by mention."""
        act = core.Act.from_ctx(ctx)
        async with act.economy() as (session, state):
            waiting = await companies.list_applicants(session, state, act.user_id, ticker)
        application_id = _resolve_selector(selector, waiting)
        await core.reply(ctx, await company.hire(act, str(application_id)))

    @commands.command(name="fire")
    async def fire(self, ctx: commands.Context, ticker: str, target: str) -> None:
        """Let someone go from your company. Asks first."""
        target_id = _parse_user_id(target)
        if target_id is None:
            raise BadInput("Mention the person you want to let go, after the ticker.")
        await core.reply(ctx, await company.ask_fire(
            core.Act.from_ctx(ctx), ticker, str(target_id)
        ))

    @commands.command(name="promote")
    async def promote(self, ctx: commands.Context, target: str, pct: str) -> None:
        """Give someone who works for you a raise."""
        target_id = _parse_user_id(target)
        if target_id is None:
            raise BadInput("Mention the person first, then the raise in percent, like `10`.")
        note = await company.promote(core.Act.from_ctx(ctx), target_id, pct)
        await ctx.send(embed=discordutil.embed(f"{emojis.STOCK_UP} Raise granted", note))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CompanyCog(bot))
