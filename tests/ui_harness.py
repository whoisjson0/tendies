"""A pretend Discord for testing the interface with the real bot.

:mod:`cog_harness` calls command callbacks directly. This goes a layer lower:
the real :class:`TendiesBot` receives raw gateway payloads for slash commands,
taps, menus, forms and ``$`` messages, and its HTTP answers land in
:class:`Discord`, which keeps every message the way Discord would and rejects
what Discord would reject (too many buttons, long labels, a second answer to
the same interaction). So a tap travels the same road as in production:
payload, custom_id, action, database, answer.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import itertools
import json
import re
from dataclasses import dataclass, field

import discord
from discord.webhook.async_ import AsyncWebhookAdapter
from sqlalchemy.pool import StaticPool

from cog_harness import GUILD_ID, Harness, forbidden
from tendies.bot import COGS, TendiesBot
from tendies.config import Settings
from tendies.db import Database
from tendies.scheduler import TickScheduler
from tendies.ui import core

BOT_ID = 999
EPHEMERAL = 64
BUTTON, STRING_SELECT, TEXT_INPUT, CHANNEL_SELECT, LABEL, TEXT = 2, 3, 4, 8, 18, 10


# ---------------------------------------------------------------------------
# What Discord accepts
# ---------------------------------------------------------------------------

def _limit(value, most: int, what: str, *, least: int = 0) -> None:
    size = len(value or "")
    assert least <= size <= most, f"{what} is {size} characters, limit {most}: {value!r}"


def check_embed(embed: dict) -> None:
    _limit(embed.get("title"), 256, "embed title")
    _limit(embed.get("description"), 4096, "embed description")
    fields = embed.get("fields", [])
    assert len(fields) <= 25
    for item in fields:
        _limit(item["name"], 256, "field name", least=1)
        _limit(item["value"], 1024, "field value", least=1)
    total = sum(len(embed.get(k) or "") for k in ("title", "description"))
    assert total + sum(len(f["name"]) + len(f["value"]) for f in fields) <= 6000


def check_options(options: list[dict]) -> None:
    assert 1 <= len(options) <= 25, f"{len(options)} options"
    values = [o["value"] for o in options]
    assert len(set(values)) == len(values), "duplicate option values"
    for option in options:
        _limit(option["label"], 100, "option label", least=1)
        _limit(option["value"], 100, "option value", least=1)
        _limit(option.get("description"), 100, "option description")


def check_components(rows: list[dict]) -> None:
    assert len(rows) <= 5, f"{len(rows)} rows"
    ids = []
    for row in rows:
        width = sum(1 if c["type"] == BUTTON else 5 for c in row["components"])
        assert 1 <= width <= 5, f"row is {width} wide"
        for c in row["components"]:
            ids.append(c["custom_id"])
            _limit(c["custom_id"], 100, "custom_id", least=1)
            if c["type"] == BUTTON:
                _limit(c["label"], 80, "button label", least=1)
            else:
                _limit(c.get("placeholder"), 150, "placeholder")
            if c["type"] == STRING_SELECT:
                check_options(c["options"])
    assert len(set(ids)) == len(ids), f"duplicate custom_ids: {ids}"


def check_modal(modal: dict) -> None:
    _limit(modal["title"], 45, "form title", least=1)
    _limit(modal["custom_id"], 100, "form custom_id", least=1)
    assert 1 <= len(modal["components"]) <= 5
    for part in modal["components"]:
        if part["type"] == TEXT:
            _limit(part["content"], 4000, "form text", least=1)
            continue
        assert part["type"] == LABEL
        _limit(part["label"], 45, "form label", least=1)
        _limit(part.get("description"), 100, "form hint")
        inner = part["component"]
        if inner["type"] == TEXT_INPUT:
            _limit(inner.get("placeholder"), 100, "form example")
            _limit(inner.get("value"), inner["max_length"], "form default")
        else:
            check_options(inner["options"])


# ---------------------------------------------------------------------------
# Messages, as someone sees them
# ---------------------------------------------------------------------------

@dataclass
class Message:
    data: dict

    @property
    def id(self) -> int:
        return int(self.data["id"])

    @property
    def private(self) -> bool:
        return bool(self.data["flags"] & EPHEMERAL)

    @property
    def text(self) -> str:
        parts = [self.data["content"]]
        for embed in self.data["embeds"]:
            parts += [embed.get("title"), embed.get("description")]
            parts += [f"{f['name']}\n{f['value']}" for f in embed.get("fields", [])]
        return "\n".join(p for p in parts if p)

    @property
    def pings(self) -> list[int]:
        """Who this message notifies: named in the content *and* allowed."""
        allowed = self.data["allowed_mentions"]
        assert "everyone" not in allowed.get("parse", [])
        named = {int(m) for m in re.findall(r"<@!?(\d+)>", self.data["content"])}
        if "users" in allowed.get("parse", []):
            return sorted(named)
        return sorted(named & {int(u) for u in allowed.get("users", [])})

    @property
    def _parts(self) -> list[dict]:
        return [c for row in self.data["components"] for c in row["components"]]

    @property
    def buttons(self) -> list[str]:
        return [c["label"] for c in self._parts if c["type"] == BUTTON]

    def button(self, label: str) -> dict:
        found = [c for c in self._parts if c["type"] == BUTTON
                 and (c["label"] == label or c["label"].startswith(f"{label} "))]
        assert found, f"no button {label!r} in {self.buttons} on:\n{self.text}"
        return next((c for c in found if c["label"] == label), found[0])

    def menu(self, placeholder: str) -> dict:
        found = [c for c in self._parts if c["type"] != BUTTON
                 and c.get("placeholder") == placeholder]
        assert found, f"no menu {placeholder!r} on:\n{self.text}"
        return found[0]


@dataclass
class Seen:
    """What one action produced."""

    #: the private card or note the person now sees, if it changed.
    private: Message | None = None
    #: an extra private note next to it (an error about a card, say).
    note: Message | None = None
    public: list[Message] = field(default_factory=list)
    form: dict | None = None

    @property
    def text(self) -> str:
        """Everything the person was told privately."""
        return "\n".join(m.text for m in (self.private, self.note) if m is not None)


class Discord:
    """Stores messages and answers the bot's HTTP calls."""

    def __init__(self) -> None:
        self.ids = itertools.count(10_000)
        self.messages: dict[int, dict] = {}
        #: interaction token -> its state.
        self.interactions: dict[str, dict] = {}
        self.log: list[tuple[str, dict]] = []
        #: raise this from public posts, to act like a locked channel.
        self.block_public: Exception | None = None

    def store(self, payload: dict, *, message_id: int | None = None, flags: int = 0) -> dict:
        payload = json.loads(json.dumps(payload))
        old = self.messages.get(message_id, {}) if message_id else {}

        def pick(key, empty):
            return (payload[key] or empty) if key in payload else old.get(key, empty)

        embeds = payload.get("embeds")
        data = {
            "id": str(message_id or next(self.ids)), "channel_id": "1", "guild_id": str(GUILD_ID),
            "author": {"id": str(BOT_ID), "username": "Tendies", "discriminator": "0",
                       "avatar": None, "bot": True},
            "timestamp": "2024-01-01T00:00:00+00:00", "edited_timestamp": None, "tts": False,
            "mention_everyone": False, "mentions": [], "mention_roles": [], "attachments": [],
            "pinned": False, "type": 0,
            "content": pick("content", ""),
            "embeds": embeds if embeds is not None else old.get("embeds", []),
            "components": pick("components", []),
            "allowed_mentions": payload.get("allowed_mentions") or {"parse": ["users"]},
            "flags": old.get("flags", flags),
        }
        assert data["content"] or data["embeds"], "empty message"
        _limit(data["content"], 2000, "content")
        for embed in data["embeds"]:
            check_embed(embed)
        check_components(data["components"])
        self.messages[int(data["id"])] = data
        return data

    # -- the three calls interactions make --------------------------------

    async def callback(self, _adapter, interaction_id, token, *, params, **_kwargs):
        state = self.interactions[token]
        assert not state["answered"], "answered the same interaction twice"
        state["answered"] = True
        payload = params.payload
        kind, data = payload["type"], payload.get("data") or {}
        self.log.append(("callback", payload))
        reply = {"interaction": {"id": str(interaction_id), "type": 2}}
        message = None
        if kind == 4:
            message = self.store(data, flags=data.get("flags", 0))
            state["original"] = int(message["id"])
            state["seen"].append(message)
        elif kind == 5:  # "thinking…"
            state["thinking"] = data.get("flags", 0)
        elif kind == 6:
            state["original"] = state["source"]
        elif kind == 7:
            state["original"] = state["source"]
            message = self.store(data, message_id=state["source"])
            state["seen"].append(message)
        elif kind == 9:
            check_modal(data)
            state["form"] = copy.deepcopy(data)
        elif kind == 8:
            state["choices"] = data["choices"]
        else:
            raise AssertionError(f"unexpected response type {kind}")
        if message is not None:
            reply["resource"] = {"type": kind, "message": message}
        return reply

    async def edit_original(self, _adapter, _app, token, *, payload, **_kwargs):
        state = self.interactions[token]
        assert state["answered"], "edited before answering"
        self.log.append(("edit", payload))
        flags = state.get("thinking", 0)
        message = self.store(payload, message_id=state.get("original"), flags=flags)
        state["original"] = int(message["id"])
        state["seen"].append(message)
        return message

    async def followup(self, _adapter, _hook, token, *, payload, **_kwargs):
        state = self.interactions[token]
        assert state["answered"], "followed up before answering"
        flags = payload.get("flags", 0)
        if self.block_public is not None and not flags & EPHEMERAL:
            raise self.block_public
        self.log.append(("followup", payload))
        message = self.store(payload, flags=flags)
        state["notes" if flags & EPHEMERAL else "public"].append(message)
        return message

    async def send_message(self, channel_id, *, params):
        if self.block_public is not None:
            raise self.block_public
        payload = params.payload
        self.log.append(("send", payload))
        message = self.store(payload)
        message["channel_id"] = str(channel_id)
        return message


# ---------------------------------------------------------------------------
# The harness
# ---------------------------------------------------------------------------

def _user(user_id: int, name: str) -> dict:
    return {"id": str(user_id), "username": name, "global_name": name, "discriminator": "0",
            "avatar": None, "bot": False}


class UiHarness(Harness):
    """The real bot in one server. Database helpers come from :class:`Harness`."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.names: dict[int, str] = {}
        self.managers: set[int] = set()
        #: follow ``gameday.local_date``, as production does. Off by default so
        #: tests don't depend on what day it is.
        self.calendar = False

    @classmethod
    async def create(cls, monkeypatch, weekday: str = "monday") -> "UiHarness":
        db = Database("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                      connect_args={"check_same_thread": False})
        await db.create_all()
        h = cls(db)
        await h._bootstrap(weekday)
        h.discord = Discord()
        monkeypatch.setattr(AsyncWebhookAdapter, "create_interaction_response",
                            lambda *a, **k: h.discord.callback(*a, **k))
        monkeypatch.setattr(AsyncWebhookAdapter, "edit_original_interaction_response",
                            lambda *a, **k: h.discord.edit_original(*a, **k))
        monkeypatch.setattr(AsyncWebhookAdapter, "execute_webhook",
                            lambda *a, **k: h.discord.followup(*a, **k))
        await h.restart()
        return h

    async def restart(self) -> None:
        """A new process: same database and messages, nothing in memory."""
        self.bot = bot = TendiesBot(
            settings=Settings(
                discord_token="x", database_url="sqlite+aiosqlite:///:memory:",
                command_prefix="$", manager_role="Tendies Manager",
                tick_interval_seconds=86400, calendar_timezone="UTC",
            ),
            db=self.db,
        )
        await bot._async_setup_hook()  # what login() does before setup_hook
        bot._ready.set()
        state = bot._connection
        state.user = discord.ClientUser(
            state=state, data=_user(BOT_ID, "Tendies") | {"bot": True}
        )
        state.application_id = BOT_ID
        bot.http.send_message = lambda channel_id, *, params: (
            self.discord.send_message(channel_id, params=params)
        )
        bot.before_invoke(bot.before_invoke_hook)
        bot.add_dynamic_items(*core.DYNAMIC_ITEMS)
        bot.add_listener(core.answer_dead_form, "on_interaction")
        if self.calendar:
            bot.scheduler = TickScheduler(bot)
        for ext in COGS:
            await bot.load_extension(ext)
        everyone = discord.Permissions(
            view_channel=True, send_messages=True, embed_links=True
        ).value
        self.guild = state._add_guild_from_data({
            "id": str(GUILD_ID), "name": "Test", "owner_id": "1", "channels": [
                {"id": "1", "type": 0, "name": "general", "position": 0,
                 "permission_overwrites": []},
                {"id": "2", "type": 0, "name": "bots", "position": 1,
                 "permission_overwrites": []},
            ],
            "roles": [
                {"id": str(GUILD_ID), "name": "@everyone", "permissions": str(everyone),
                 "position": 0, "color": 0, "hoist": False, "managed": False,
                 "mentionable": False},
                {"id": "77", "name": "Mods", "position": 1, "color": 0, "hoist": False,
                 "permissions": str(discord.Permissions(manage_guild=True).value),
                 "managed": False, "mentionable": False},
            ],
            "members": [self._member(BOT_ID)], "emojis": [], "stickers": [], "features": [],
            "member_count": 1, "preferred_locale": "en-US", "premium_tier": 0,
            "system_channel_id": None, "system_channel_flags": 0, "nsfw_level": 0,
            "verification_level": 0, "default_message_notifications": 0,
            "explicit_content_filter": 0, "mfa_level": 0, "afk_timeout": 0,
        })
        for user_id in self.names:
            self.join(user_id)

    async def close(self) -> None:
        await self.bot.close()

    def join(self, user_id: int, name: str | None = None) -> None:
        """Make someone a known member, so buttons can show their name."""
        if name is not None:
            self.names[user_id] = name
        self.guild._add_member(discord.Member(
            data=self._member(user_id), guild=self.guild, state=self.bot._connection
        ))

    def _member(self, user_id: int) -> dict:
        return {
            "user": _user(user_id, self.names.get(user_id, f"user{user_id}")),
            "roles": ["77"] if user_id in self.managers else [], "deaf": False, "mute": False,
            "joined_at": "2024-01-01T00:00:00+00:00", "flags": 0, "permissions": "0",
        }

    # -- sending things in -------------------------------------------------

    async def _interact(self, user_id: int, kind: int, data: dict, *, on: Message | None = None,
                        dm: bool = False) -> dict:
        number = next(self.discord.ids)
        token = f"token-{number}"
        state = self.discord.interactions[token] = {
            "answered": False, "source": on.id if on else None, "seen": [], "notes": [],
            "public": [], "form": None, "choices": None,
        }
        payload = {
            "id": str(number), "type": kind, "token": token, "version": 1,
            "application_id": str(BOT_ID), "attachment_size_limit": 1, "data": data,
            "locale": "en-US", "app_permissions": "0", "entitlements": [],
            "channel": {"id": "1", "type": 0},
        }
        if dm:
            payload |= {"user": _user(user_id, "someone"),
                        "channel": {"id": "5", "type": 1, "recipients": []}}
        else:
            payload |= {"guild_id": str(GUILD_ID), "member": self._member(user_id)}
        if on is not None:
            payload["message"] = copy.deepcopy(on.data)
        self.bot._connection.parse_interaction_create(payload)
        return state

    async def settle(self) -> None:
        """Wait for everything the bot started, except idle view timers."""
        me = asyncio.current_task()
        for _ in range(50):
            busy = [t for t in asyncio.all_tasks() if t is not me and not t.done()
                    and "timeout_task" not in getattr(t.get_coro(), "__qualname__", "")]
            if not busy:
                return
            await asyncio.wait(busy, timeout=1, return_when=asyncio.FIRST_COMPLETED)
        raise AssertionError(f"still busy: {busy}")

    async def _seen(self, state: dict) -> Seen:
        await self.settle()
        assert state["answered"], "Discord would show 'interaction failed'"
        assert state["seen"] or state["notes"] or state["form"], "left hanging"
        shown = [Message(m) for m in state["seen"]]
        private = [m for m in shown if m.private]
        # A public message that was edited in place counts as public news.
        public = [m for m in shown if not m.private] + [Message(m) for m in state["public"]]
        return Seen(
            private=private[-1] if private else None,
            note=Message(state["notes"][-1]) if state["notes"] else None,
            public=public, form=state["form"],
        )

    async def slash(self, user_id: int, name: str, *, dm: bool = False, **options) -> Seen:
        data = {"id": "1", "name": name, "type": 1, "options": [
            {"name": k, "type": 3, "value": v} for k, v in options.items()
        ]}
        return await self._seen(await self._interact(user_id, 2, data, dm=dm))

    async def suggest(self, user_id: int, name: str, option: str, typed: str) -> list[str]:
        state = await self._interact(user_id, 4, {"id": "1", "name": name, "type": 1, "options": [
            {"name": option, "type": 3, "value": typed, "focused": True}]})
        await self.settle()
        return [c["value"] for c in state["choices"]]

    async def tap(self, user_id: int, message: Message, label: str, *, dm: bool = False) -> Seen:
        button = message.button(label)
        assert not button.get("disabled"), f"{label!r} is disabled"
        return await self.press(user_id, message, button["custom_id"], dm=dm)

    async def press(self, user_id: int, message: Message, custom_id: str, *,
                    dm: bool = False) -> Seen:
        return await self._seen(await self._interact(
            user_id, 3, {"custom_id": custom_id, "component_type": BUTTON}, on=message, dm=dm
        ))

    async def forge(self, user_id: int, message: Message, custom_id: str) -> Seen:
        """Press a button that was never on the message. Discord wouldn't allow
        it, so this checks what the bot does if it ever arrives."""
        fake = Message(copy.deepcopy(message.data))
        row = {"type": 1, "id": 90, "components": [
            {"type": BUTTON, "id": 91, "style": 1, "label": "x", "custom_id": custom_id}]}
        fake.data["components"] = [row]
        return await self.press(user_id, fake, custom_id)

    async def double_tap(self, user_id: int, message: Message, label: str) -> list[Seen]:
        """Two taps that both arrive before the bot has answered either."""
        custom_id = message.button(label)["custom_id"]
        states = [
            await self._interact(user_id, 3, {"custom_id": custom_id, "component_type": BUTTON},
                                 on=message)
            for _ in range(2)
        ]
        return [await self._seen(state) for state in states]

    async def choose(self, user_id: int, message: Message, placeholder: str, option: str) -> Seen:
        menu = message.menu(placeholder)
        value = option
        if menu["type"] == STRING_SELECT:
            value = next((o["value"] for o in menu["options"]
                          if option in (o["value"], o["label"])), None)
            value = value or next(
                o["value"] for o in menu["options"] if o["label"].startswith(option)
            )
        data = {"custom_id": menu["custom_id"], "component_type": menu["type"],
                "values": [value], "resolved": {}}
        if menu["type"] == CHANNEL_SELECT:
            data["resolved"] = {"channels": {value: {
                "id": value, "type": 0, "name": "picked", "permissions": "0"}}}
        return await self._seen(await self._interact(user_id, 3, data, on=message))

    async def fill(self, user_id: int, form: dict, *, on: Message | None = None,
                   **answers: str) -> Seen:
        """Submit a form. Answers match labels by their first word, lowercased."""
        parts, left = [], dict(answers)
        for part in form["components"]:
            if part["type"] != LABEL:
                continue
            inner = part["component"]
            words = re.findall(r"\w+", part["label"].lower())
            key = next((k for k in left if k in words), None)
            given = left.pop(key) if key else None
            entry = {"type": inner["type"], "custom_id": inner["custom_id"]}
            if inner["type"] == TEXT_INPUT:
                given = given if given is not None else inner.get("value") or ""
                assert given or not inner.get("required", True), f"{part['label']} is required"
                _limit(given, inner["max_length"], part["label"])
                entry["value"] = given
            else:
                default = next((o["value"] for o in inner["options"] if o.get("default")), None)
                given = given or default
                assert given in {o["value"] for o in inner["options"]}, given
                entry["values"] = [given]
            parts.append({"type": LABEL, "id": 1, "component": entry})
        assert not left, f"no such fields: {left}"
        data = {"custom_id": form["custom_id"], "components": parts, "resolved": {}}
        return await self._seen(await self._interact(user_id, 5, data, on=on))

    async def say(self, user_id: int, text: str) -> list[Message]:
        """Type a ``$`` command in the channel. Returns the bot's replies."""
        before = set(self.discord.messages)
        author = _user(user_id, self.names.get(user_id, f"user{user_id}"))
        member = {k: v for k, v in self._member(user_id).items() if k != "user"}
        self.bot._connection.parse_message_create({
            "id": str(next(self.discord.ids)), "channel_id": "1", "guild_id": str(GUILD_ID),
            "author": author, "member": member, "content": text,
            "timestamp": dt.datetime.now(dt.UTC).isoformat(), "edited_timestamp": None,
            "tts": False, "mention_everyone": False, "mentions": [], "mention_roles": [],
            "attachments": [], "embeds": [], "pinned": False, "type": 0, "components": [],
            "flags": 0,
        })
        await self.settle()
        return [Message(m) for i, m in self.discord.messages.items() if i not in before]


__all__ = ["BOT_ID", "GUILD_ID", "Message", "Seen", "UiHarness", "check_modal", "forbidden"]
