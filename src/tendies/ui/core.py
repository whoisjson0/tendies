"""The one path every slash command, button, menu and form goes through.

An *action* is a coroutine taking an :class:`Act` (who, where) plus string
arguments and returning a :class:`Card` or a :class:`Result`. A button's
``custom_id`` is just ``t:<action>:<args>``, so nothing about it lives in
memory: buttons keep working after a restart, and who may press them and
whether they still make sense is decided from the database on every press.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

import discord

from .. import discordutil, lookups
from ..discordutil import plain
from ..errors import BadInput, GameError, NotAllowed
from ..money import MAX_INT64

log = logging.getLogger("tendies")

DM_REFUSAL = (
    "Tendies runs inside a server, not in DMs. Go to a server that has me and "
    "type **/play**."
)
STALE_BUTTON = "That button is from an older version of me. Type **/play** for a fresh one."
FORM_EXPIRED = "That form expired, so nothing was sent. Open it again."
BUSY = "I'm still settling the day. Give it a few seconds and tap again."

#: Discord wants an answer within 3 seconds, and a form can't be deferred.
FORM_PREP_SECONDS = 2.0
FORM_TIMEOUT_SECONDS = 1800


# ---------------------------------------------------------------------------
# What an action knows and what it returns
# ---------------------------------------------------------------------------

@dataclass
class Act:
    """Someone doing something: the clicker, never the message's author."""

    bot: Any
    user: Any
    guild: Any
    channel: Any
    #: The answer will be visible to the whole channel (a ``$`` command, say).
    public: bool = False
    #: The message whose button was pressed, if any.
    message: discord.Message | None = None

    @classmethod
    def from_ctx(cls, ctx) -> "Act":
        return cls(ctx.bot, ctx.author, ctx.guild, ctx.channel, public=True)

    @classmethod
    def from_interaction(cls, interaction, *, public: bool = False) -> "Act":
        return cls(
            interaction.client, interaction.user, interaction.guild, interaction.channel,
            public=public, message=interaction.message,
        )

    @property
    def user_id(self) -> int:
        return self.user.id

    @property
    def guild_id(self) -> int:
        return self.guild.id

    @property
    def manager(self) -> bool:
        return discordutil.member_is_manager(self.bot, self.user)

    def require_manager(self) -> None:
        if not self.manager:
            raise NotAllowed(
                f"Manager only. You need the **{self.bot.settings.manager_role}** role "
                "or the Manage Server permission."
            )

    @asynccontextmanager
    async def economy(self):
        """One transaction on this server's economy: ``(session, state)``."""
        async with self.bot.db.session() as session:
            yield session, await lookups.get_state(session, self.guild_id)

    def name_of(self, user_id: int) -> str:
        """A readable name for button labels, where mentions don't render."""
        find = getattr(self.guild, "get_member", None)
        member = find(user_id) if find else None
        return plain(member.display_name, 40) if member else f"player {user_id % 10000:04d}"


@dataclass
class Card:
    """One message. ``items`` lay out left to right; ``row`` overrides that."""

    embed: discord.Embed | None = None
    text: str | None = None
    items: Sequence[discord.ui.Item] = ()
    #: user ids that ``text`` is allowed to ping. Everything else stays silent.
    ping: Sequence[int] = ()

    def payload(self) -> dict[str, Any]:
        view = None
        if self.items:
            view = discord.ui.View(timeout=None)
            for item in self.items:
                view.add_item(item)
        return {
            "content": discordutil.clip(self.text) if self.text else self.text,
            "embed": self.embed,
            "view": view,
            "allowed_mentions": discord.AllowedMentions(
                everyone=False, roles=False, replied_user=False,
                users=[discord.Object(id=uid) for uid in self.ping],
            ),
        }

    def sendable(self) -> dict[str, Any]:
        """``payload`` for a new message, which doesn't accept ``None``."""
        return {k: v for k, v in self.payload().items() if v is not None}


@dataclass
class Result:
    #: What the person who acted sees.
    card: Card
    #: Something the channel should see too.
    public: Card | None = None
    #: What becomes of a public message whose buttons this action used up.
    settled: Card | None = None


Outcome = Card | Result
Handler = Callable[..., Awaitable["Outcome | Form"]]


# ---------------------------------------------------------------------------
# Actions and the buttons that lead to them
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    handler: Handler
    #: May answer with a :class:`Form`, so it can't be deferred.
    form: bool = False
    #: Uses up the message it's on: a public one is rewritten, not replied to.
    settles: bool = False


ACTIONS: dict[str, Action] = {}


def action(name: str, *, form: bool = False, settles: bool = False):
    """Register a coroutine as the target of ``t:<name>`` buttons."""

    def register(handler: Handler) -> Handler:
        if name in ACTIONS:
            raise ValueError(f"duplicate action {name!r}")
        ACTIONS[name] = Action(handler, form=form, settles=settles)
        return handler

    return register


class Tap(discord.ui.DynamicItem[discord.ui.Button], template=r"t:(?P<path>.+)"):
    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        await run_path(interaction, self.custom_id[2:])


class Pick(discord.ui.DynamicItem[discord.ui.Item], template=r"s:(?P<path>.+)"):
    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        values = [str(v) for v in (interaction.data or {}).get("values", [])]
        await run_path(interaction, self.custom_id[2:], values)


DYNAMIC_ITEMS = (Tap, Pick)

PRIMARY = discord.ButtonStyle.primary
SECONDARY = discord.ButtonStyle.secondary
SUCCESS = discord.ButtonStyle.success
DANGER = discord.ButtonStyle.danger


def _path(name: str, args: Sequence[Any]) -> str:
    if name not in ACTIONS:
        raise KeyError(f"no action called {name!r}")
    return ":".join([name, *map(str, args)])


def tap(
    label: str, name: str, *args: Any,
    style: discord.ButtonStyle = SECONDARY, row: int | None = None,
    disabled: bool = False,
) -> Tap:
    return Tap(discord.ui.Button(
        label=plain(label, 80), style=style, row=row, disabled=disabled,
        custom_id=f"t:{_path(name, args)}",
    ))


@dataclass
class Choice:
    label: str
    value: Any
    description: str | None = None


def options(choices: Sequence[Choice]) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=plain(c.label, 100), value=str(c.value),
            description=plain(c.description, 100) if c.description else None,
        )
        for c in choices[:25]
    ]


def pick(placeholder: str, name: str, *args: Any, choices: Sequence[Choice],
         row: int | None = None) -> Pick:
    return Pick(discord.ui.Select(
        placeholder=plain(placeholder, 150), options=options(choices), row=row,
        custom_id=f"s:{_path(name, args)}",
    ))


def pager(name: str, *args: Any, page: int, pages: int, row: int | None = None) -> list[Tap]:
    """Back/Next buttons. The page is always the action's first argument."""
    if pages <= 1:
        return []
    return [
        tap("Back a page", name, max(1, page - 1), *args, row=row, disabled=page <= 1),
        tap("Next page", name, min(pages, page + 1), *args, row=row, disabled=page >= pages),
    ]


def page_arg(value: str) -> int:
    return int(value) if value.isascii() and value.isdigit() and len(value) < 10 else 1


# -- confirmations ----------------------------------------------------------

def confirm(act: Act, question: str, yes: str, name: str, *args: Any,
            title: str = "Are you sure?", danger: bool = False) -> Card:
    """Ask before acting. Only the person asked can press either button."""
    return Card(
        discordutil.embed(title, question),
        items=[
            tap(yes, "ok", act.user_id, name, *args, style=DANGER if danger else SUCCESS),
            tap("Cancel", "no", act.user_id),
        ],
    )


def _only(act: Act, user_id: str) -> None:
    if str(act.user_id) != user_id:
        raise NotAllowed("That question was for someone else. Type **/play** for your own card.")


@action("ok", settles=True)
async def confirmed(act: Act, user_id: str, name: str, *args: str) -> Outcome:
    _only(act, user_id)
    chosen = ACTIONS.get(name)
    if chosen is None or chosen.form:
        raise GameError(STALE_BUTTON)
    return await chosen.handler(act, *args)


@action("no", settles=True)
async def cancelled(act: Act, user_id: str) -> Card:
    _only(act, user_id)
    return Card(discordutil.embed("Cancelled", "Nothing changed."),
                items=[tap("Back to your card", "home")])


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------

#: Buttons outlive a restart but an open form can't, so its id says which
#: process made it and when. See :func:`answer_dead_form`.
_BOOT = uuid.uuid4().hex[:8]
_form_ids = itertools.count(1)

#: What someone typed into a form that was refused, so reopening it doesn't
#: start from scratch. ``(guild, user, path) -> {field: text}``.
_drafts: dict[tuple[int, int, str], dict[str, str]] = {}


def text_field(label: str, *, hint: str | None = None, example: str | None = None,
               default: str | None = None, max_length: int = 100, required: bool = True,
               long: bool = False) -> discord.ui.Label:
    return discord.ui.Label(
        text=plain(label, 45),
        description=plain(hint, 100) if hint else None,
        component=discord.ui.TextInput(
            placeholder=plain(example, 100) if example else None,
            default=default[:max_length] if default else None,
            max_length=max_length, required=required,
            style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
        ),
    )


def choice_field(label: str, choices: Sequence[Choice], *, hint: str | None = None,
                 placeholder: str | None = None) -> discord.ui.Label:
    return discord.ui.Label(
        text=plain(label, 45),
        description=plain(hint, 100) if hint else None,
        component=discord.ui.Select(options=options(choices), placeholder=placeholder),
    )


class Form(discord.ui.Modal):
    """A popup form. ``submit(act, **values)`` runs like any other action.

    ``path`` is the button path that opens this form; a refused submission
    offers it again with the text still filled in.
    """

    def __init__(self, title: str, path: str, submit: Handler, /, *, note: str | None = None,
                 **fields: discord.ui.Label) -> None:
        super().__init__(
            title=plain(title, 45), timeout=FORM_TIMEOUT_SECONDS,
            custom_id=f"f:{_BOOT}:{int(time.time())}:{next(_form_ids)}",
        )
        self.path = path
        self.submit = submit
        self.fields = fields
        if note:
            self.add_item(discord.ui.TextDisplay(note))
        for label in fields.values():
            self.add_item(label)

    def restore(self, draft: dict[str, str]) -> None:
        for name, label in self.fields.items():
            component, value = label.component, draft.get(name)
            if not value:
                continue
            if isinstance(component, discord.ui.TextInput):
                component.default = value
            else:
                for option in component.options:
                    option.default = option.value == value

    def values(self) -> dict[str, str]:
        out = {}
        for name, label in self.fields.items():
            component = label.component
            if isinstance(component, discord.ui.TextInput):
                out[name] = (component.value or "").strip()
            else:
                out[name] = str(component.values[0]) if component.values else ""
        return out

    async def on_submit(self, interaction: discord.Interaction) -> None:
        values = self.values()
        key = (interaction.guild_id, interaction.user.id, self.path)

        async def submit(act: Act) -> Outcome:
            try:
                return await self.submit(act, **values)
            except GameError:
                if len(_drafts) >= 500:
                    _drafts.pop(next(iter(_drafts)))
                _drafts[key] = values
                raise

        await run(interaction, submit, retry=self.path)


async def answer_dead_form(interaction: discord.Interaction) -> None:
    """Bot-wide listener: a form opened before a restart, or left open too long,
    has nobody waiting for it. Say so instead of letting Discord show an error."""
    if interaction.type is not discord.InteractionType.modal_submit:
        return
    parts = str((interaction.data or {}).get("custom_id", "")).split(":")
    if len(parts) != 4 or parts[0] != "f":
        return
    expired = time.time() - int(parts[2]) >= FORM_TIMEOUT_SECONDS
    if (parts[1] != _BOOT or expired) and not interaction.response.is_done():
        await interaction.response.send_message(FORM_EXPIRED, ephemeral=True)


# ---------------------------------------------------------------------------
# Running an interaction
# ---------------------------------------------------------------------------

class _Reply:
    """Where an interaction's answer goes.

    A tap on a private card updates that card. A tap on a public message gets
    a private card of its own, unless the action settles the public message.
    """

    def __init__(self, interaction: discord.Interaction, *, settles: bool) -> None:
        self.interaction = interaction
        message = interaction.message
        self.private = message is not None and bool(message.flags.ephemeral)
        self.on_public = message is not None and not self.private
        self.in_place = self.private or (self.on_public and settles)

    async def defer(self) -> None:
        if self.in_place:
            await self.interaction.response.defer()
        else:
            await self.interaction.response.defer(ephemeral=True, thinking=True)

    async def show(self, card: Card) -> None:
        response = self.interaction.response
        if response.is_done():
            await self.interaction.edit_original_response(**card.payload())
        elif self.in_place:
            await response.edit_message(**card.payload())
        else:
            await response.send_message(ephemeral=True, **card.sendable())

    async def complain(self, text: str, retry: str | None = None) -> None:
        items = [tap("Try again", *retry.split(":"), style=PRIMARY)] if retry else []
        card = Card(text=text, items=items)
        response = self.interaction.response
        if not response.is_done():
            await response.send_message(ephemeral=True, **card.sendable())
        elif self.in_place:
            await self.interaction.followup.send(ephemeral=True, **card.sendable())
        else:
            await self.interaction.edit_original_response(**card.payload())

    async def deliver(self, outcome: Outcome) -> None:
        result = outcome if isinstance(outcome, Result) else Result(outcome)
        public = result.public
        if self.on_public and self.in_place:
            await self.show(result.settled or public or result.card)
            if result.settled is None:
                public = None
        else:
            await self.show(result.card)
        if public is not None:
            await self._announce(public)

    async def _announce(self, card: Card) -> None:
        """The action already happened, so a blocked post must not fail it."""
        try:
            await self.interaction.followup.send(**card.sendable())
        except discord.HTTPException:
            log.warning("Could not post an announcement in guild %s",
                        self.interaction.guild_id, exc_info=True)


async def run(
    interaction: discord.Interaction, call: Callable[[Act], Awaitable[Outcome | Form]],
    *, form: bool = False, settles: bool = False, dms: bool = False,
    retry: str | None = None,
) -> None:
    """Prepare the server, run ``call`` as the person who clicked, answer them."""
    reply = _Reply(interaction, settles=settles)
    try:
        if interaction.guild_id is None and not dms:
            await reply.complain(DM_REFUSAL)
            return
        if not form:
            await reply.defer()
        act = Act.from_interaction(interaction, public=reply.on_public and reply.in_place)
        if interaction.guild_id is None:
            outcome = await call(act)
        elif form:
            outcome = await _promptly(act, call)
        else:
            await discordutil.prepare_guild(act.bot, interaction.guild_id)
            outcome = await call(act)
        if isinstance(outcome, Form):
            draft = _drafts.pop(
                (interaction.guild_id, interaction.user.id, outcome.path), None
            )
            if draft:
                outcome.restore(draft)
            await interaction.response.send_modal(outcome)
        else:
            await reply.deliver(outcome)
    except Exception as error:
        await _report(interaction, reply, error, retry)


async def _promptly(act: Act, call):
    """Prepare and run a form opener, giving up before Discord does.

    The work isn't cancelled on timeout: it may be closing a day, and whoever
    taps next should find that finished."""

    async def work():
        await discordutil.prepare_guild(act.bot, act.guild_id)
        return await call(act)

    task = asyncio.ensure_future(work())
    done, _ = await asyncio.wait({task}, timeout=FORM_PREP_SECONDS)
    if done:
        return task.result()
    _slow.add(task)
    task.add_done_callback(_finish_slow)
    raise GameError(BUSY)


_slow: set[asyncio.Future] = set()


def _finish_slow(task: asyncio.Future) -> None:
    _slow.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
        if not isinstance(error, GameError):
            log.error("Slow form preparation failed", exc_info=error)


async def _report(interaction, reply: _Reply, error: Exception, retry: str | None) -> None:
    if isinstance(error, GameError):
        text = f"⚠️ {error}"
    elif isinstance(error, discord.Forbidden):
        log.warning("Forbidden in guild %s: %s", interaction.guild_id, error)
        text, retry = discordutil.MISSING_PERMISSION, None
    else:
        reference = uuid.uuid4().hex[:8]
        log.error("Interaction failure %s (%s)", reference,
                  (interaction.data or {}).get("custom_id")
                  or (interaction.data or {}).get("name"), exc_info=error)
        text, retry = discordutil.crash_text(reference), None
    try:
        await reply.complain(text, retry)
    except discord.HTTPException:
        log.warning("Could not answer an interaction in guild %s",
                    interaction.guild_id, exc_info=True)


async def run_path(
    interaction: discord.Interaction, path: str, values: Sequence[str] = ()
) -> None:
    """Follow a button path such as ``apply:12``."""
    name, *args = path.split(":")
    chosen = ACTIONS.get(name)

    async def call(act: Act) -> Outcome | Form:
        if chosen is None:
            raise GameError(STALE_BUTTON)
        try:
            return await chosen.handler(act, *args, *values)
        except TypeError as error:
            if _wrong_arguments(chosen.handler, args, values):
                raise GameError(STALE_BUTTON) from error
            raise

    await run(interaction, call, form=bool(chosen and chosen.form),
              settles=bool(chosen and chosen.settles))


def _wrong_arguments(handler, args, values) -> bool:
    try:
        inspect.signature(handler).bind(None, *args, *values)
    except TypeError:
        return True
    return False


def number(value: str, complaint: str = STALE_BUTTON) -> int:
    """An id out of a button path, or one someone typed (say what was wrong)."""
    if not (value.isascii() and value.isdigit() and len(value) < 20
            and int(value) <= MAX_INT64):
        raise BadInput(complaint)
    return int(value)


# ---------------------------------------------------------------------------
# ``$`` commands
# ---------------------------------------------------------------------------

async def reply(ctx, outcome: Outcome):
    """Answer a ``$`` command. Everyone sees it, so a public card is enough."""
    result = outcome if isinstance(outcome, Result) else Result(outcome)
    return await ctx.send(**(result.public or result.card).sendable())
