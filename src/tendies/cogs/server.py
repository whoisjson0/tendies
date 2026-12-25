"""Getting the bot set up in a server: the welcome post, ``/settings``,
``$channel``, the invite link, and ``/help``."""

from __future__ import annotations

import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from .. import discordutil
from ..errors import BadInput
from ..help_menu import build_help_embed, build_welcome_embed, help_buttons
from ..scheduler import _announce_channel
from ..services import guild_settings
from ..ui import core, settings

log = logging.getLogger("tendies")


def resolve_text_channel(guild: discord.Guild, text: str) -> discord.TextChannel:
    """A text channel of *this* guild from ``#channel``, its id, or its name."""
    token = text.strip()
    match = re.fullmatch(r"<#(\d+)>|(\d+)", token)
    for channel in guild.text_channels:
        if match and channel.id == int(match.group(1) or match.group(2)):
            return channel
        if not match and channel.name == token.lstrip("#").lower():
            return channel
    raise BadInput(
        f"**{discordutil.safe(text, 60)}** isn't a text channel in this server."
    )


class ServerCog(commands.Cog, name="Server"):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        prefs = guild_settings.PostSettings()
        try:
            await discordutil.prepare_guild(self.bot, guild.id)
            async with self.bot.db.session() as session:
                prefs = await guild_settings.get_settings(session, guild.id)
        except Exception:
            # Every command and button sets the server up too, so the welcome
            # is still true.
            log.exception("Could not set up guild %s on join", guild.id)
        try:
            await self._welcome(guild, prefs.announce_channel_id)
        except Exception:
            log.exception("Could not post the welcome in guild %s", guild.id)

    async def _welcome(self, guild: discord.Guild, channel_id: int | None) -> None:
        embed = build_welcome_embed()
        start = [core.tap("Start playing", "play", style=core.PRIMARY)]
        channel = _announce_channel(guild, channel_id, embed=True)
        if channel is not None:
            await channel.send(**core.Card(embed, items=start).sendable())
            return
        channel = _announce_channel(guild, channel_id)
        if channel is None:
            log.warning("No channel in guild %s lets me post a welcome", guild.id)
            return
        await channel.send(**core.Card(
            text=f"{embed.description}\n\nGive me the **Embed Links** permission too, or I "
                 "can't post the daily news.",
            items=start,
        ).sendable())

    # -- settings ---------------------------------------------------------
    @app_commands.command(name="settings", description="For Managers: posts, tax, events, stats")
    async def slash_settings(self, interaction: discord.Interaction) -> None:
        await core.run(interaction, settings.panel)

    @commands.command(name="channel")
    async def channel(self, ctx: commands.Context, *, setting: str = "") -> None:
        """Choose where I post, or turn the daily post on or off."""
        act = core.Act.from_ctx(ctx)
        act.require_manager()
        choice = setting.strip().lower()
        if choice in ("on", "off"):
            await settings.set_daily_close(act, choice)
        elif choice == "default":
            await settings.set_channel(act, "default")
        elif choice:
            wanted = str(ctx.channel.id) if choice == "here" else setting
            await settings.set_channel(act, str(resolve_text_channel(ctx.guild, wanted).id))
        async with act.economy() as (session, _):
            prefs = await guild_settings.get_settings(session, ctx.guild.id)
        prefix = discordutil.display_prefix(ctx)
        await ctx.send(embed=discordutil.embed(
            "📣 Where I post",
            f"{settings.where_i_post(act, prefs)}\n\n"
            f"**/settings** has buttons for this. Typed: `{prefix}channel #channel`, `here`, "
            "`on`, `off`, or `default` to let me pick.",
        ))

    # -- invite and help, which also work in DMs --------------------------
    def _invite(self) -> str:
        return f"Add me to your server: <{discordutil.invite_url(self.bot.user.id)}>"

    @app_commands.command(name="invite", description="Add Tendies to another server")
    async def slash_invite(self, interaction: discord.Interaction) -> None:
        async def invite(_act: core.Act) -> core.Card:
            return core.Card(text=self._invite())

        await core.run(interaction, invite, dms=True)

    @commands.command(name="invite")
    async def invite(self, ctx: commands.Context) -> None:
        """A link to add me to another server."""
        await ctx.send(self._invite())

    @app_commands.command(name="help", description="What this is and how a day works")
    async def slash_help(self, interaction: discord.Interaction) -> None:
        async def show(_act: core.Act) -> core.Card:
            return core.Card(build_help_embed(self.bot.settings.command_prefix),
                             items=help_buttons())

        await core.run(interaction, show, dms=True)


async def setup(bot) -> None:
    await bot.add_cog(ServerCog(bot))
