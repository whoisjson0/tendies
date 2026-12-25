"""What a server sees when it installs the bot: the welcome, where posts go,
when the bot stays quiet, and how newcomers find help."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import discord
import pytest
from sqlalchemy import inspect, select

from tendies import config, discordutil, help_menu, scheduler as scheduler_mod
from tendies.bot import TendiesBot
from tendies.cogs.server import ServerCog
from tendies.config import Settings
from tendies.models import Base, GuildSettings, PlayerProfile, ServerState
from tendies.scheduler import TickScheduler, _announce_channel
from tendies.services import guild_settings
from tendies.tick import CompanyTickResult, TickReport

from cog_harness import GUILD_ID, FakeChannel, FakeGuild, Harness

NEW_GUILD = 31337


@pytest.fixture
async def h():
    harness = await Harness.create()
    yield harness
    await harness.close()


def _cog(h) -> ServerCog:
    return ServerCog(h.bot)


def _embeds(channel):
    return [m.embed for m in channel.sent if m.embed is not None]


# --------------------------------------------------------------------------
# Joining a server
# --------------------------------------------------------------------------

async def test_join_bootstraps_and_welcomes_once_with_a_play_button(h):
    general, lobby = FakeChannel(1), FakeChannel(2, name="lobby")
    await _cog(h).on_guild_join(FakeGuild(NEW_GUILD, [general, lobby], system_channel=lobby))

    assert general.sent == []
    (embed,) = _embeds(lobby)
    assert "/play" in embed.description and "/settings" in embed.description
    assert lobby.sent[0].buttons == {"Start playing": "t:play"}
    async with h.db.session() as session:
        assert await session.get(ServerState, NEW_GUILD) is not None


async def test_rejoin_honours_the_saved_channel(h):
    general, quiet = FakeChannel(1), FakeChannel(2, name="bots")
    async with h.db.session() as session:
        await guild_settings.set_announce_channel(session, NEW_GUILD, 2)
    await _cog(h).on_guild_join(FakeGuild(NEW_GUILD, [general, quiet]))
    assert general.sent == [] and len(_embeds(quiet)) == 1


async def test_welcome_without_embed_links_is_plain_text(h):
    channel = FakeChannel(can_embed=False)
    await _cog(h).on_guild_join(FakeGuild(NEW_GUILD, [channel]))
    (message,) = channel.sent
    assert message.embed is None
    assert message.buttons == {"Start playing": "t:play"}
    assert "/play" in message.content and "Embed Links" in message.content


async def test_join_failures_are_logged_not_raised(h, caplog):
    cog = _cog(h)
    await cog.on_guild_join(FakeGuild(NEW_GUILD, [FakeChannel(can_send=False)]))
    assert "No channel in guild" in caplog.text

    locked = FakeChannel()
    locked.send = AsyncMock(side_effect=RuntimeError("discord fell over"))
    await cog.on_guild_join(FakeGuild(NEW_GUILD, [locked]))
    assert "Could not post the welcome" in caplog.text

    def broken_session():
        raise RuntimeError("db down")

    channel = FakeChannel()
    broken = SimpleNamespace(
        settings=h.bot.settings, db=SimpleNamespace(session=broken_session)
    )
    await ServerCog(broken).on_guild_join(FakeGuild(NEW_GUILD, [channel]))
    assert "Could not set up guild" in caplog.text
    assert len(_embeds(channel)) == 1


# --------------------------------------------------------------------------
# Choosing a channel
# --------------------------------------------------------------------------

def test_announce_channel_order_and_fallbacks():
    a, b, c = FakeChannel(1), FakeChannel(2), FakeChannel(3)
    guild = FakeGuild(1, [a, b, c], system_channel=b)
    assert _announce_channel(guild) is b
    assert _announce_channel(guild, 3) is c
    assert _announce_channel(guild, 404) is b  # deleted
    c.can_send = False
    assert _announce_channel(guild, 3) is b  # locked
    c.can_send, c.can_embed, b.can_embed = True, False, False
    assert _announce_channel(guild, 3) is c  # plain text is still fine there
    assert _announce_channel(guild, 3, embed=True) is a
    a.can_embed = False
    assert _announce_channel(guild, 3, embed=True) is None
    guild.me = None
    assert _announce_channel(guild) is None


async def _run_channel(h, *setting, manager=True, channels=None, here=None):
    ctx = h.ctx(1, manager=manager)
    if channels:
        ctx.guild = FakeGuild(GUILD_ID, channels)
        ctx.channel = here or channels[0]
    kwargs = {"setting": setting[0]} if setting else {}
    return (await h.invoke(ctx, "channel", **kwargs)).last_text()


async def _prefs(h):
    async with h.db.session() as session:
        return await guild_settings.get_settings(session, GUILD_ID)


async def test_channel_command_sets_shows_and_resets(h):
    channels = [FakeChannel(1), FakeChannel(22, name="bots")]
    assert "picked automatically" in await _run_channel(h, channels=channels)
    async with h.db.session() as session:  # looking doesn't write a row
        assert (await session.execute(select(GuildSettings))).first() is None

    for text in ("<#22>", "#bots", "22"):
        assert "<#22>" in await _run_channel(h, text, channels=channels)
        assert (await _prefs(h)).announce_channel_id == 22
        await _run_channel(h, "default", channels=channels)
        assert (await _prefs(h)).announce_channel_id is None

    await _run_channel(h, "here", channels=channels, here=channels[1])
    await _run_channel(h, "off", channels=channels)
    assert await _prefs(h) == guild_settings.PostSettings(22, False)
    await _run_channel(h, "on", channels=channels)
    assert await _prefs(h) == guild_settings.PostSettings(22, True)

    gone = await _run_channel(h, channels=channels[:1])
    assert "can't use <#22> any more" in gone


async def test_channel_command_refusals_change_nothing(h):
    channels = [
        FakeChannel(1), FakeChannel(2, name="mute", can_send=False),
        FakeChannel(3, name="plain", can_embed=False),
    ]
    thread = FakeChannel(77)
    assert "Manager only" in await _run_channel(h, "off", manager=False)
    assert "isn't a text channel" in await _run_channel(h, "<#404>", channels=channels)
    assert "isn't a text channel" in await _run_channel(
        h, "here", channels=channels, here=thread
    )
    assert "Send Messages and Embed Links" in await _run_channel(h, "#mute", channels=channels)
    plain = await _run_channel(h, "#plain", channels=channels)
    assert "Embed Links" in plain and "Send Messages" not in plain
    assert await _prefs(h) == guild_settings.PostSettings()


# --------------------------------------------------------------------------
# The daily close and reminders
# --------------------------------------------------------------------------

def _report(**kwargs) -> TickReport:
    return TickReport(GUILD_ID, dt.date(2024, 1, 1), "monday", True, **kwargs)


def _company(**kwargs) -> CompanyTickResult:
    base = dict(
        company_id=1, ticker="A", name="A", industry="tech", sentiment=1.0, workers=0,
        tentative_revenue=0, realized_revenue=0, payroll_due=0, payroll_paid=0,
        tax_withheld=0, insolvent=False, bankrupted=False,
    )
    return CompanyTickResult(**(base | kwargs))


def test_had_activity():
    assert not _report().had_activity
    assert not _report(companies=[_company()], todays_events=["Boom"]).had_activity
    for quiet_field in (
        {"companies": [_company(workers=1)]}, {"state_payroll_due": 1},
        {"state_payroll_paid": 1}, {"total_payroll": 1}, {"total_realized_revenue": 1},
        {"vested_shares_total": 1}, {"bankruptcies": ["A"]},
    ):
        assert _report(**quiet_field).had_activity, quiet_field


async def _employ(h, user_id=50):
    await h.invoke(h.ctx(user_id), "apply", await h.first_state_job_id())


async def test_idle_server_is_silent_until_someone_works(h):
    channel = FakeChannel()
    h.bot.guilds[GUILD_ID] = FakeGuild(GUILD_ID, [channel])
    sched = TickScheduler(h.bot)
    await sched.tick_all_guilds()
    await sched.finish_announcements()
    assert channel.sent == []

    await _employ(h)
    await h.invoke(h.ctx(50), "clockin")
    await sched.tick_all_guilds()
    await sched.finish_announcements()
    (post,) = channel.sent
    assert "is over" in post.embed.title and "<@50> got paid" in post.embed.description
    assert post.buttons == {"Play": "t:play"}


async def test_catch_up_announces_the_last_day_something_happened(h, monkeypatch):
    channel = FakeChannel()
    h.bot.guilds[GUILD_ID] = FakeGuild(GUILD_ID, [channel])
    sched = TickScheduler(h.bot)
    sched.accelerated = False
    busy = _report(state_payroll_paid=3000)
    quiet = TickReport(GUILD_ID, dt.date(2024, 1, 2), "tuesday", True)
    monkeypatch.setattr(sched, "_settle", AsyncMock(return_value=[busy, quiet]))
    await sched.tick_all_guilds()
    await sched.finish_announcements()
    assert [e.title for e in _embeds(channel)] == ["🗞️ Monday is over"]


async def test_muted_close_still_sends_reminders_to_the_chosen_channel(h):
    general, bots = FakeChannel(1), FakeChannel(2, name="bots")
    h.bot.guilds[GUILD_ID] = FakeGuild(GUILD_ID, [general, bots])
    async with h.db.session() as session:
        await guild_settings.set_announce_channel(session, GUILD_ID, 2)
        await guild_settings.set_daily_close(session, GUILD_ID, False)
        session.add(PlayerProfile(guild_id=GUILD_ID, user_id=50, reminder_opt_in=True))
    await _employ(h)
    sched = TickScheduler(h.bot)

    await sched.announce(GUILD_ID, _report(total_payroll=1))
    assert general.sent == bots.sent == []
    await sched.remind_all_guilds()
    await sched.remind_all_guilds()  # once a day, however late or often it runs
    assert general.sent == []
    assert ["<@50>" in m.content for m in bots.sent] == [True]


async def test_close_moves_to_a_channel_that_allows_embeds(h, caplog):
    plain, rich = FakeChannel(1, can_embed=False), FakeChannel(2)
    h.bot.guilds[GUILD_ID] = FakeGuild(GUILD_ID, [plain, rich], system_channel=plain)
    sched = TickScheduler(h.bot)
    await sched.announce(GUILD_ID, _report(total_payroll=1))
    assert plain.sent == [] and len(_embeds(rich)) == 1
    rich.can_embed = False
    await sched.announce(GUILD_ID, _report(total_payroll=1))
    assert "allows the daily close embed" in caplog.text


@pytest.mark.parametrize("accelerated", [False, True])
async def test_every_job_tolerates_a_late_start(accelerated, monkeypatch):
    settings = SimpleNamespace(
        calendar_timezone="UTC", accelerated_mode=accelerated, tick_interval_seconds=3600
    )
    ran = asyncio.Event()

    async def remind(self):
        ran.set()

    monkeypatch.setattr(TickScheduler, "remind_all_guilds", remind)
    sched = TickScheduler(SimpleNamespace(settings=settings, db=None))
    sched.start()
    try:
        jobs = {job.id: job for job in sched._sched.get_jobs()}
        assert set(jobs) >= {"tendies-tick", "tendies-reminder"}
        assert accelerated or "tendies-catchup" in jobs
        for job in jobs.values():
            assert job.misfire_grace_time == scheduler_mod.MISFIRE_GRACE_SECONDS >= 60
            assert job.coalesce and job.max_instances == 1

        # The production symptom: a job picked up 11 seconds late must still run.
        jobs["tendies-reminder"].modify(
            next_run_time=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=11)
        )
        await asyncio.wait_for(ran.wait(), timeout=5)
    finally:
        sched.shutdown()


# --------------------------------------------------------------------------
# Prefix, /help, invite
# --------------------------------------------------------------------------

def _real_bot() -> TendiesBot:
    return TendiesBot(settings=Settings(
        discord_token="x", database_url="sqlite+aiosqlite:///:memory:",
        command_prefix="$", manager_role="Tendies Manager", tick_interval_seconds=86400,
    ))


async def test_bot_answers_to_prefix_and_mention():
    bot = _real_bot()
    try:
        bot._connection.user = SimpleNamespace(id=999)
        prefixes = await bot.get_prefix(SimpleNamespace())
        assert "$" in prefixes and "<@999> " in prefixes and "<@!999> " in prefixes
    finally:
        await bot.close()


async def test_hints_show_the_typed_prefix_when_the_bot_was_mentioned(h):
    ctx = h.ctx(1)
    ctx.prefix, ctx.clean_prefix = "<@999> ", "@Tendies "
    assert "$market" in (await h.invoke_help(ctx)).last_text()
    text = (await h.invoke(ctx, "reminders", "maybe")).last_text()
    assert "$reminders on" in text and "<@999>" not in text


async def test_command_prefixes_include_mentions(h):
    prefixes = discordutil.command_prefixes(h.ctx(1))
    assert {"$", "<@999>", "<@!999>"} <= set(prefixes)


def test_slash_help_is_one_short_screen():
    embed = help_menu.build_help_embed("$")
    assert not embed.fields and len(embed) < 1000
    for command in ("play", "jobs", "clockin", "balance", "found", "company", "market",
                    "sell", "leaderboard", "settings", "invite", "bug"):
        assert f"**/{command}**" in embed.description
    assert "`$help`" in embed.description


def test_invite_permissions_are_exactly_what_the_readme_lists():
    assert type(config.INVITE_PERMISSIONS) is int
    assert config.INVITE_PERMISSIONS == 347136 == discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True,
        read_message_history=True, use_external_emojis=True,
    ).value


async def test_invite_link(h):
    text = (await h.invoke(h.ctx(1), "invite")).last_text()
    query = parse_qs(urlparse(text[text.index("<") + 1 : text.index(">")]).query)
    assert query["client_id"] == ["999"]
    assert query["permissions"] == [str(config.INVITE_PERMISSIONS)]
    assert query["scope"] == ["bot applications.commands"]


# --------------------------------------------------------------------------
# Limits and upgrades
# --------------------------------------------------------------------------

def test_help_embeds_fit_discord_limits():
    prefix = "tendies!"  # longer than anyone would sensibly configure
    embeds = [
        help_menu.build_landing_embed(prefix, accelerated=True),
        help_menu.build_welcome_embed(),
        help_menu.build_help_embed(prefix),
        help_menu.build_cog_embed(prefix, "All", list(help_menu.SUMMARY)[:25]),
        *(help_menu.build_command_embed(prefix, name) for name in help_menu.SUMMARY),
    ]
    for embed in embeds:
        assert len(embed) <= 6000
        assert len(embed.description or "") <= 4096
        assert len(embed.fields) <= 25
        assert all(0 < len(f.value) <= 1024 for f in embed.fields)


async def test_every_command_has_a_help_entry(h):
    names = {cmd.name for _, cmd in h.registry.values()}
    listed = {name for _, _, group in help_menu.CATEGORIES for name in group}
    assert names == set(help_menu.SUMMARY) == set(help_menu.USAGE) == listed


async def test_new_tables_appear_on_an_existing_database(db):
    """Production already has a database; ``create_all`` only adds tables."""
    new = [Base.metadata.tables[n] for n in ("share_listings", "guild_settings")]
    async with db.session() as session:
        session.add(ServerState(
            guild_id=5, pool_balance=7, game_day=dt.date(2024, 1, 1), weekday="monday"
        ))
    async with db.engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.drop_all(c, tables=new))
    await db.create_all()
    async with db.engine.connect() as conn:
        tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
    assert {"share_listings", "guild_settings"} <= set(tables)
    async with db.session() as session:
        assert (await session.get(ServerState, 5)).pool_balance == 7
        assert await guild_settings.get_settings(session, 5) == guild_settings.PostSettings()
