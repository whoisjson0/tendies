"""The shared path under every command, button and form: who may use it, what
happens when something is stale, slow or broken, and what survives a restart."""

from __future__ import annotations

import asyncio
import re

import pytest

from tendies import discordutil
from tendies.config import STARTING_POOL
from tendies.ui import core, market, play, settings

from ui_harness import GUILD_ID, Message, UiHarness, forbidden

BOSS, PLAYER = 70, 71

COMMANDS = {
    "play", "jobs", "clockin", "balance", "company", "market", "leaderboard", "found", "sell",
    "settings", "invite", "help", "bug",
}


@pytest.fixture
async def ui(monkeypatch):
    h = await UiHarness.create(monkeypatch)
    h.managers.add(BOSS)
    yield h
    await h.close()


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

async def test_the_tree_has_exactly_the_intended_commands(ui):
    tree = ui.bot.tree
    payloads = [c.to_dict(tree) for c in tree.get_commands()]
    assert {p["name"] for p in payloads} == COMMANDS and len(payloads) == len(COMMANDS)
    for p in payloads:
        assert re.fullmatch(r"[a-z]{1,32}", p["name"])
        assert 1 <= len(p["description"]) <= 100
        for option in p.get("options", []):
            assert 1 <= len(option["description"]) <= 100 and option["autocomplete"]


@pytest.mark.parametrize("name", sorted(COMMANDS - {"help", "invite", "bug"}))
async def test_dms_are_refused_politely(ui, name):
    seen = await ui.slash(PLAYER, name, dm=True)
    assert "not in DMs" in seen.text and seen.form is None


async def test_help_and_invite_work_in_dms(ui):
    assert "How a day works" in (await ui.slash(PLAYER, "help", dm=True)).private.text
    assert "client_id=999" in (await ui.slash(PLAYER, "invite", dm=True)).private.text
    help_card = (await ui.slash(PLAYER, "help", dm=True)).private
    assert "not in DMs" in (await ui.tap(PLAYER, help_card, "Play", dm=True)).text


async def test_everything_personal_is_private(ui):
    for name in sorted(COMMANDS - {"bug", "found", "sell", "settings"}):
        seen = await ui.slash(PLAYER, name)
        assert seen.private.private and not seen.public, name


async def test_dollar_commands_share_the_same_actions(ui):
    (reply,) = await ui.say(PLAYER, "$jobs")
    assert not reply.private and "Fry Cook" in reply.text
    seen = await ui.choose(72, reply, "Pick a job", "Fry Cook")
    assert "You're hired" in seen.private.text  # the clicker, privately
    (reply,) = await ui.say(PLAYER, "$play")
    assert "No job yet" in reply.text
    (reply,) = await ui.say(PLAYER, "$apply nope")
    assert "⚠️" in reply.text


# --------------------------------------------------------------------------
# Restarts, stale and broken buttons
# --------------------------------------------------------------------------

async def test_buttons_survive_a_restart(ui):
    card = (await ui.slash(PLAYER, "play")).private
    (public,) = await ui.say(PLAYER, "$market")
    await ui.restart()
    assert "Who's hiring" in (await ui.tap(PLAYER, card, "Find a job")).private.text
    assert "Richest players" in (await ui.tap(PLAYER, public, "Leaderboard")).private.text


async def test_startup_registers_the_buttons_before_anyone_can_tap(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from tendies.bot import TendiesBot
    from tendies.config import Settings

    monkeypatch.delenv("TENDIES_HEALTH_FILE", raising=False)
    bot = TendiesBot(settings=Settings(
        discord_token="x", database_url=f"sqlite+aiosqlite:///{tmp_path}/t.db",
        command_prefix="$", manager_role="Tendies Manager", tick_interval_seconds=86400,
    ))
    bot.tree.sync = AsyncMock()
    await bot._async_setup_hook()
    await bot.setup_hook()
    try:
        registered = set(bot._connection._view_store._dynamic_items.values())
        assert registered == set(core.DYNAMIC_ITEMS)
        assert core.answer_dead_form in bot.extra_events["on_interaction"]
        assert {c.name for c in bot.tree.get_commands()} == COMMANDS
        bot.tree.sync.assert_awaited_once()
    finally:
        await bot.close()


async def test_every_button_id_round_trips(ui):
    """Whatever the cards render must match a registered template and action."""
    shown = [
        (await ui.slash(BOSS, name)).private
        for name in ("play", "jobs", "balance", "market", "leaderboard", "settings", "help")
    ]
    ids = [c["custom_id"] for m in shown for c in m._parts]
    assert len(ids) > 20
    for custom_id in ids:
        kind = next(i for i in core.DYNAMIC_ITEMS
                    if i.__discord_ui_compiled_template__.fullmatch(custom_id))
        assert kind in (core.Tap, core.Pick)
        assert custom_id[2:].split(":")[0] in core.ACTIONS


@pytest.mark.parametrize("custom_id", [
    "t:gone", "t:apply", "t:apply:x", "t:hire:99999999999999999999", "t:ok:71:gone",
    "t:ok:71:found", "t:jobs:1:2:3", "t:work:only", "t:lot:404", "t:hire:404",
])
async def test_unknown_or_malformed_buttons_get_a_short_answer(ui, caplog, custom_id):
    card = (await ui.slash(PLAYER, "play")).private
    seen = await ui.forge(PLAYER, card, custom_id)
    assert seen.text and "💥" not in seen.text
    assert "Interaction failure" not in caplog.text


async def test_unexpected_errors_get_a_reference_that_is_in_the_log(ui, monkeypatch, caplog):
    async def boom(*_a, **_k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(market.valuation, "market_table", boom)
    seen = await ui.slash(PLAYER, "market")
    reference = re.search(r"reference `(\w{8})`", seen.text).group(1)
    assert reference in caplog.text and "secret detail" in caplog.text
    assert "secret detail" not in seen.text and "/bug" in seen.text
    # From a button, the card itself stays usable and the note is separate.
    card = (await ui.slash(PLAYER, "play")).private
    seen = await ui.tap(PLAYER, card, "Market")
    assert "💥" in seen.note.text and "user71" in Message(ui.discord.messages[card.id]).text


async def test_game_errors_keep_the_card(ui):
    card = (await ui.slash(PLAYER, "play")).private
    seen = await ui.forge(PLAYER, card, "t:quit")
    assert "⚠️" in seen.note.text and seen.private is None


async def test_a_blocked_announcement_does_not_fail_the_action(ui, caplog):
    await ui.fund_wallet(PLAYER, 1_000_000)
    form = (await ui.slash(PLAYER, "found")).form
    ui.discord.block_public = forbidden()
    seen = await ui.fill(PLAYER, form, name="Quiet Co", ticker="SHH", what="tech")
    assert "is yours" in seen.private.text and "Could not post" in caplog.text


# --------------------------------------------------------------------------
# Three seconds
# --------------------------------------------------------------------------

async def test_slow_work_is_deferred_before_it_starts(ui, monkeypatch):
    order = []
    real = discordutil.prepare_guild

    async def slow(bot, guild_id):
        order.append(ui.discord.log[-1][1]["type"])
        await real(bot, guild_id)

    monkeypatch.setattr(discordutil, "prepare_guild", slow)
    await ui.slash(PLAYER, "play")
    assert order == [5]  # "thinking" had already been sent


async def test_a_slow_form_opener_answers_in_time_and_the_work_finishes(ui, monkeypatch):
    monkeypatch.setattr(core, "FORM_PREP_SECONDS", 0.01)
    real, finished = discordutil.prepare_guild, []

    async def slow(bot, guild_id):
        await asyncio.sleep(0.1)
        await real(bot, guild_id)
        finished.append(guild_id)

    monkeypatch.setattr(discordutil, "prepare_guild", slow)
    seen = await ui.slash(PLAYER, "found")
    assert "settling the day" in seen.text and seen.form is None
    assert finished == [GUILD_ID]


async def test_forms_from_before_a_restart_say_so(ui, monkeypatch):
    await ui.fund_wallet(PLAYER, 1_000_000)
    form = (await ui.slash(PLAYER, "found")).form
    monkeypatch.setattr(core, "_BOOT", "deadbeef")
    await ui.restart()
    seen = await ui.fill(PLAYER, form, name="Late Co", ticker="LATE", what="tech")
    assert "expired" in seen.text and not seen.public


# --------------------------------------------------------------------------
# /settings
# --------------------------------------------------------------------------

async def test_settings_are_for_managers_at_every_step(ui):
    assert "Manager only" in (await ui.slash(PLAYER, "settings")).text
    panel = (await ui.slash(BOSS, "settings")).private
    supply = await ui.money_supply()
    for name in ("settings", "set_channel:1", "set_close:off", "tax", "print", "event", "stats",
                 f"ok:{PLAYER}:print_yes:5:{supply}"):
        seen = await ui.forge(PLAYER, panel, f"t:{name}")
        assert "Manager only" in seen.text and seen.form is None, name
    assert await ui.money_supply() == supply

    # Losing the role between opening a form and sending it counts too.
    form = (await ui.tap(BOSS, panel, "Change tax")).form
    ui.managers.clear()
    assert "Manager only" in (await ui.fill(BOSS, form, on=panel, tax="50")).text


async def test_settings_panel_controls(ui):
    panel = (await ui.slash(BOSS, "settings")).private
    panel = (await ui.choose(BOSS, panel, "Pick where I post", "2")).private
    assert "I'll post in <#2>" in panel.text
    panel = (await ui.tap(BOSS, panel, "Turn the daily post off")).private
    assert "Daily post: **off**" in panel.text and "Turn the daily post on" in panel.buttons
    panel = (await ui.tap(BOSS, panel, "Let me pick the channel")).private
    assert "picked automatically" in panel.text

    form = (await ui.tap(BOSS, panel, "Change tax")).form
    panel = (await ui.fill(BOSS, form, on=panel, tax="22.5%")).private
    assert "Tax: **22.5%**" in panel.text
    form = (await ui.tap(BOSS, panel, "Start an event")).form
    seen = await ui.fill(BOSS, form, on=panel, who="energy", hard="0.5",
                         headline="@everyone <@71> panics")
    assert "Breaking news" in seen.public[0].text
    assert "@everyone" not in seen.public[0].text and not seen.public[0].pings
    assert "Money supply" in (await ui.tap(BOSS, seen.private, "Stats")).private.text


async def test_printing_asks_and_happens_once(ui):
    panel = (await ui.slash(BOSS, "settings")).private
    form = (await ui.tap(BOSS, panel, "Print money")).form
    ask = (await ui.fill(BOSS, form, on=panel, much="1B")).private
    assert "can't be undone" in ask.text and ask.buttons == ["Print it", "Cancel"]
    stale = Message(dict(ask.data))
    assert await ui.money_supply() == STARTING_POOL
    await ui.double_tap(BOSS, ask, "Print it")
    assert await ui.money_supply() == STARTING_POOL + 10**9
    assert "out of date" in (await ui.tap(BOSS, stale, "Print it")).text
    assert await ui.money_supply() == STARTING_POOL + 10**9


def test_nothing_player_facing_uses_the_old_jargon():
    import inspect

    from tendies import help_menu, scheduler
    from tendies.ui import company

    for module in (play, company, market, settings, help_menu):
        source = inspect.getsource(module)
        for phrase in ("(real)", "÷", "\u2014", "at today's tick"):
            assert phrase not in source, (module.__name__, phrase)
    assert "Revenue realized" not in inspect.getsource(scheduler)
