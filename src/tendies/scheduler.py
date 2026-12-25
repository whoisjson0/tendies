"""Tick scheduler.

Settles each guild at midnight in the configured server-local IANA timezone.
The persisted ``game_day`` is the open-date cursor, so startup and periodic
catch-up can recover missed closes without paying the same date twice.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

import discord
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.calendarinterval import CalendarIntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import func, select, text as sql, update

from . import config, emojis, gameday, tick, valuation
from .discordutil import embed, mention
from .formatting import abbr, count, fmt
from .models import Company, MarketClose, ServerState
from .services import economy, employment, guild_settings
from .tick import TickReport
from .ui import core, play, text  # noqa: F401  (play registers the buttons used here)

log = logging.getLogger("tendies.scheduler")

#: How late a job may start and still run. APScheduler's default is one second,
#: which this host regularly misses, and the noon reminder has no second chance.
#: Late is always safe here: closes and reminders are both once per game day.
MISFIRE_GRACE_SECONDS = 3600

#: People per reminder. A mention takes up to 24 characters of a 2,000 character
#: message, and one message can ping at most 100 people.
REMINDERS_PER_MESSAGE = 50


def midnight_trigger(timezone, *, start_date: dt.date | None = None):
    """The DST-aware production close trigger (kept testable in isolation).

    APScheduler 3's ``CronTrigger`` can skip the midnight after a spring DST
    change when used with ``zoneinfo``.  ``CalendarIntervalTrigger`` advances
    by civil dates and reliably emits every local midnight.
    """
    return CalendarIntervalTrigger(
        days=1,
        hour=0,
        minute=0,
        start_date=start_date or (dt.datetime.now(timezone).date() + dt.timedelta(days=1)),
        timezone=timezone,
    )


class TickScheduler:
    def __init__(self, bot):
        self.bot = bot
        self.timezone = gameday.calendar_timezone(
            getattr(bot.settings, "calendar_timezone", None)
        )
        self.accelerated = bool(getattr(bot.settings, "accelerated_mode", False))
        self._sched = AsyncIOScheduler(
            timezone=self.timezone,
            job_defaults={"misfire_grace_time": MISFIRE_GRACE_SECONDS},
        )
        self._announcements: set[asyncio.Task] = set()

    def start(self) -> None:
        if self.accelerated:
            interval = max(5, int(self.bot.settings.tick_interval_seconds))
            self._sched.add_job(
                self.tick_all_guilds,
                "interval",
                seconds=interval,
                id="tendies-tick",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            self._sched.add_job(
                self.remind_all_guilds,
                "interval",
                seconds=interval,
                id="tendies-reminder",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                next_run_time=dt.datetime.now(self.timezone)
                + dt.timedelta(seconds=max(5, interval // 2)),
            )
            description = f"accelerated every {interval}s"
        else:
            # CalendarIntervalTrigger advances by local civil dates and follows
            # 23/25-hour DST days. A fixed 86,400-second interval does not.
            self._sched.add_job(
                self.tick_all_guilds,
                midnight_trigger(self.timezone),
                id="tendies-tick",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            # Retry/reconcile frequently as well. The midnight trigger is the
            # exact close, while this sweep recovers a transient midnight DB or
            # process failure without waiting for another day or user command.
            self._sched.add_job(
                self.tick_all_guilds,
                "interval",
                seconds=60,
                id="tendies-catchup",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            self._sched.add_job(
                self.remind_all_guilds,
                CronTrigger(day_of_week="mon-fri", hour=12, minute=0,
                            timezone=self.timezone),
                id="tendies-reminder",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            description = f"calendar midnight in {self.timezone.key}"
        self._sched.start()
        log.info("Tick scheduler started (%s).", description)

    def shutdown(self) -> None:
        if self._sched.running:
            self._sched.shutdown(wait=False)

    async def tick_all_guilds(self) -> None:
        """Settle every guild through the current local calendar date."""
        async with self.bot.db.session() as session:
            guild_ids = (await session.execute(select(ServerState.guild_id))).scalars().all()

        for guild_id in guild_ids:
            try:
                if self.accelerated:
                    report = await self.run_one(guild_id)
                    self._announce_later(guild_id, [report] if report else [])
                else:
                    await self.synchronize_guild(guild_id)
            except Exception:
                log.exception("Tick failed for guild %s", guild_id)

    async def catch_up_all_guilds(self) -> None:
        """Startup recovery for every persisted guild (calendar mode only).

        Readiness waits until every missed close has been tried. A server whose
        close fails is logged and left for the 60-second sweep to retry, so it
        can't keep every other server offline. A database that no longer works
        at all still aborts startup visibly.
        """
        if self.accelerated:
            return
        async with self.bot.db.session() as session:
            guild_ids = (
                await session.execute(select(ServerState.guild_id))
            ).scalars().all()
        for guild_id in guild_ids:
            try:
                await self.synchronize_guild(guild_id)
            except Exception:
                log.exception("Startup close failed for guild %s; will retry", guild_id)
                await self._require_working_database(guild_id)

    async def _require_working_database(self, guild_id: int) -> None:
        """Raise if the database can't take a write at all, such as on a full
        disk. Then the fault isn't this server's data.

        SQLite skips an UPDATE that leaves a row as it was, so there this bumps
        ``user_version``, a spare number in the file header nothing else uses."""
        async with self.bot.db.session() as session:
            if self.bot.db.engine.dialect.name == "sqlite":
                version = await session.scalar(sql("PRAGMA user_version"))
                bumped = (version + 1) % 2**31
                await session.execute(sql(f"PRAGMA user_version = {bumped}"))
                return
            await session.execute(
                update(ServerState)
                .where(ServerState.guild_id == guild_id)
                .values(weekday=ServerState.weekday)
            )

    async def synchronize_guild(
        self, guild_id: int, *, target_day: dt.date | None = None
    ) -> list[TickReport]:
        """Idempotently settle missed dates until ``target_day`` is open, then
        post about it in the background.

        Whoever gets here first closes the day: this job, a command, a button.
        The cursor lets exactly one of them settle a date, and that one posts it.
        """
        reports = await self._settle(guild_id, target_day)
        self._announce_later(guild_id, reports)
        return reports

    async def _settle(
        self, guild_id: int, target_day: dt.date | None
    ) -> list[TickReport]:
        """Close every finished date in one transaction.

        Only recorded attendance on the first missed business date can be paid;
        each settlement clocks everyone out, so downtime never fabricates work.
        """
        target = target_day or gameday.local_date(
            getattr(self.bot.settings, "calendar_timezone", None)
        )
        async with self.bot.db.session() as session:
            state = (
                await session.execute(
                    select(ServerState)
                    .where(ServerState.guild_id == guild_id)
                    .with_for_update()
                )
            ).scalars().first()
            if state is None:
                return []
            if not self.accelerated and state.game_day > target:
                # A playtest in accelerated mode (or a $setday) can leave the
                # cursor in the future. In calendar mode that cursor would never
                # reach "today" again, so no date would ever close — silently.
                # Snap back to today WITHOUT settling anything: no payouts, no
                # invented attendance, just the cursor.
                #
                # Unless a *settled* date is already later than local today: a
                # westward GAME_TIMEZONE change can move "today" behind dates
                # this guild has already closed. Snapping then would rewind onto
                # a settled date and re-close it — double-advancing vesting and
                # overwriting its immutable market closes. Leave the cursor be;
                # local today will catch up on its own.
                #
                # market_closes is the only per-guild record written *only* by a
                # close, so it is the trustworthy "this date is settled" marker.
                # (It covers private companies only; a guild that has never had
                # one has no quotes or vesting to damage anyway.)
                newest_close = await session.scalar(
                    select(func.max(MarketClose.game_day))
                    .select_from(MarketClose)
                    .join(Company, Company.id == MarketClose.company_id)
                    .where(Company.guild_id == guild_id)
                )
                if newest_close is not None and newest_close >= target:
                    log.warning(
                        "Guild %s calendar cursor is ahead of local today "
                        "(game_day=%s, today=%s) but %s is already settled; "
                        "NOT snapping back — rewinding would re-close a settled "
                        "date. The cursor stays put until today catches up.",
                        guild_id,
                        state.game_day,
                        target,
                        newest_close,
                    )
                    return []
                log.warning(
                    "Guild %s calendar cursor is in the future (game_day=%s, "
                    "today=%s); snapping back to today without settling. "
                    "No wages, production, or attendance are generated by this.",
                    guild_id,
                    state.game_day,
                    target,
                )
                state.game_day = target
                state.weekday = gameday.weekday_name(target)
                return []
            reports: list[TickReport] = []
            while state.game_day < target:
                reports.append(await tick.run_tick(session, state))
            return reports

    async def run_one(self, guild_id: int) -> TickReport | None:
        async with self.bot.db.session() as session:
            # Row-lock the guild so a manual $forcetick can't double-advance the
            # same economy concurrently with the scheduled tick (Postgres).
            state = (
                await session.execute(
                    select(ServerState)
                    .where(ServerState.guild_id == guild_id)
                    .with_for_update()
                )
            ).scalars().first()
            if state is None:
                return None
            return await tick.run_tick(session, state)

    def _announce_later(self, guild_id: int, reports: list[TickReport]) -> None:
        """Post the latest eventful close without holding up the caller.

        After a long outage many dates close at once; only the last one that
        had any activity is news."""
        report = next((r for r in reversed(reports) if r.had_activity), None)
        if report is None:
            return
        task = asyncio.create_task(
            self._announce_when_ready(guild_id, report),
            name=f"tendies-close-{guild_id}-{report.game_day}",
        )
        self._announcements.add(task)
        task.add_done_callback(self._announcements.discard)

    async def _announce_when_ready(self, guild_id: int, report: TickReport) -> None:
        try:
            # Startup recovery closes days before we've connected to Discord.
            wait_until_ready = getattr(self.bot, "wait_until_ready", None)
            if wait_until_ready is not None:
                await wait_until_ready()
            await self.announce(guild_id, report)
        except Exception:
            log.exception("Announce failed for guild %s", guild_id)

    async def finish_announcements(self, timeout: float = 5) -> None:
        """Let posts already on their way out finish, then drop the rest."""
        pending = set(self._announcements)
        if not pending:
            return
        _, unfinished = await asyncio.wait(pending, timeout=timeout)
        for task in unfinished:
            log.warning("Shutting down before posting %s", task.get_name())
            task.cancel()
        await asyncio.gather(*unfinished, return_exceptions=True)

    async def announce(self, guild_id: int, report: TickReport) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        async with self.bot.db.session() as session:
            prefs = await guild_settings.get_settings(session, guild_id)
        if not prefs.daily_close_enabled:
            return
        channel = _announce_channel(guild, prefs.announce_channel_id, embed=True)
        if channel is None:
            log.warning("No channel in guild %s allows the daily close embed", guild_id)
            return
        card = await daily_post(self.bot, report)
        try:
            await channel.send(**card.sendable())
        except Exception:
            log.warning("Could not post tick announcement in guild %s", guild_id,
                        exc_info=True)

    async def remind_all_guilds(self) -> None:
        """Ping opted-in players who haven't clocked in yet today (business days)."""
        async with self.bot.db.session() as session:
            states = (await session.execute(select(ServerState))).scalars().all()
            due: dict[int, list[int]] = {}
            for state in states:
                try:
                    user_ids = await employment.due_for_reminder(session, state)
                except Exception:
                    log.exception("Reminder query failed for guild %s", state.guild_id)
                    continue
                if user_ids:
                    due[state.guild_id] = user_ids
                    await employment.mark_reminded(session, state, user_ids)
            channels = await guild_settings.announce_channels(session)
            # Commit the marks before sending, so a failed send can't cause a
            # re-ping next sweep (best-effort, like the tick announcement).

        for guild_id, user_ids in due.items():
            try:
                await self._ping_forgetful(
                    guild_id, user_ids, channel_id=channels.get(guild_id)
                )
            except Exception:
                log.exception("Reminder ping failed for guild %s", guild_id)

    async def _ping_forgetful(
        self, guild_id: int, user_ids: list[int], *, channel_id: int | None = None
    ) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        channel = _announce_channel(guild, channel_id)
        if channel is None:
            return
        for start in range(0, len(user_ids), REMINDERS_PER_MESSAGE):
            batch = user_ids[start : start + REMINDERS_PER_MESSAGE]
            card = core.Card(
                text=(
                    f"{' '.join(map(mention, batch))}\nYou haven't clocked in today. No "
                    "clock-in, no wage, and your streak starts over."
                ),
                items=[core.tap("Clock in", "clockin", style=core.PRIMARY)],
                # Pinging is the whole point here, and only of people who asked.
                ping=batch,
            )
            try:
                await channel.send(**card.sendable())
            except Exception:
                log.warning("Could not post clock-in reminder in guild %s", guild_id,
                            exc_info=True)


def missing_post_permissions(channel, me) -> list[str]:
    """What the bot still needs to post in ``channel``. discord.py already
    reports no Send Messages for a channel the bot can't see."""
    perms = channel.permissions_for(me)
    needed = (("Send Messages", "send_messages"), ("Embed Links", "embed_links"))
    return [label for label, attr in needed if not getattr(perms, attr)]


def _announce_channel(
    guild: discord.Guild, preferred_id: int | None = None, *, embed: bool = False
) -> discord.TextChannel | None:
    """Where unprompted posts go: the channel a Manager chose, else the
    system channel, else the first text channel that works. A choice that was
    deleted or locked is skipped. ``embed`` also requires Embed Links."""
    me = guild.me
    if me is None:  # member object not cached yet — can't evaluate permissions
        return None
    candidates = []
    if preferred_id is not None:
        candidates = [c for c in guild.text_channels if c.id == preferred_id]
    if guild.system_channel is not None:
        candidates.append(guild.system_channel)
    candidates.extend(guild.text_channels)
    for channel in candidates:
        perms = channel.permissions_for(me)
        if perms.send_messages and (not embed or perms.embed_links):
            return channel
    return None


async def daily_post(bot, report: TickReport) -> core.Card:
    """The post about a closed day, with a Play button under it."""
    async with bot.db.session() as session:
        paid = await economy.paid_players(session, report.guild_id, report.game_day)
        leaders = []
        if report.game_day.weekday() == 4:
            state = await session.get(ServerState, report.guild_id)
            leaders = await valuation.leaderboard(session, state, limit=3)
    return core.Card(
        render_tick_report(report, paid=paid, leaders=leaders),
        items=[core.tap("Play", "play", style=core.PRIMARY)],
    )


def _names(user_ids: list[int], shown: int = 5) -> str:
    """``@a, @b and 3 others``."""
    names = [mention(uid) for uid in user_ids[:shown]]
    if len(user_ids) > shown:
        names.append(count(len(user_ids) - shown, "other"))
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _rows(lines: list[str]) -> str:
    """As many lines as an embed field holds."""
    kept, room = [], 1024
    for line in lines:
        room -= len(line) + 1
        if room < 0:
            break
        kept.append(line)
    return "\n".join(kept)


def render_tick_report(
    report: TickReport, *, paid: list[int] = (), leaders: list = ()
) -> discord.Embed:
    """A closed day as something worth reading: people first, then companies."""
    lines: list[str] = []
    best = report.best_tip
    if best is not None:
        lines += [
            f"**Employee of the day: {mention(best.user_id)}**",
            f"> {best.prompt}",
            f"They went with \"{best.choice_label}\" and got a {fmt(best.tip_gross)} nug tip, "
            "before tax.",
            "",
        ]
    wages = report.total_payroll + report.state_payroll_paid
    if paid:
        lines.append(f"{_names(paid)} got paid **{fmt(wages)} nug** "
                     f"{'before tax' if len(paid) == 1 else 'between them, before tax'}.")
    elif wages:
        lines.append(f"Wages came to **{fmt(wages)} nug** before tax.")
    if report.state_crisis:
        lines.append(
            "The pool ran dry, so state workers got less than they're owed. A Manager can "
            "raise tax or print money."
        )
    if not lines:
        lines.append("A quiet day.")
    post = embed(
        f"🗞️ {report.weekday.capitalize()} is over", "\n".join(lines),
        color=0xE67E22 if report.state_crisis or report.bankruptcies else 0xF1C40F,
    )

    busy = sorted((c for c in report.companies if c.workers),
                  key=lambda c: c.realized_revenue, reverse=True)
    if busy:
        rows = [
            f"{emojis.industry(c.industry)} **{c.ticker}** made {fmt(c.realized_revenue)} nug "
            f"with {count(c.workers, 'worker')}"
            + (" and couldn't pay them in full" if c.insolvent else "")
            for c in busy[:8]
        ]
        if len(busy) > 8:
            rows.append(f"and {len(busy) - 8} more")
        if report.recession_ratio < 1.0:
            rows.append(f"The pool is low, so everyone made only "
                        f"{report.recession_ratio * 100:.0f}% of the usual.")
        post.add_field(name="Companies", value=_rows(rows), inline=False)
    if report.bankruptcies:
        names = [f"**{ticker}**" for ticker in report.bankruptcies[:20]]
        if len(report.bankruptcies) > 20:
            names.append(f"{len(report.bankruptcies) - 20} more")
        post.add_field(
            name=f"{emojis.BANKRUPTCY} Bankrupt",
            value=f"{', '.join(names)}: {config.INSOLVENCY_GRACE_DAYS} days without covering "
                  "wages. The shares are gone and the staff are looking for work.",
            inline=False,
        )
    news = report.rolled_events or report.todays_events
    if news:
        post.add_field(
            name="This week's news" if report.rolled_events else "In the news",
            value=_rows([text.headline(blurb) for blurb in news[:4]]), inline=False,
        )
    if leaders:
        post.add_field(
            name=f"{emojis.LEADERBOARD} Richest this week",
            value="\n".join(f"{e.rank}. {mention(e.user_id)} {abbr(e.net_worth)} nug"
                            for e in leaders),
            inline=False,
        )
    return post
