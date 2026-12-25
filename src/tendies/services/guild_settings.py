"""Per-server posting preferences behind ``$channel`` (§15).

A server without a row gets the defaults, so nothing is written until a Manager
changes something.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import GuildSettings


@dataclass(frozen=True)
class PostSettings:
    #: ``None`` means "pick one for me".
    announce_channel_id: int | None = None
    daily_close_enabled: bool = True


async def get_settings(session: AsyncSession, guild_id: int) -> PostSettings:
    row = await session.get(GuildSettings, guild_id)
    if row is None:
        return PostSettings()
    return PostSettings(row.announce_channel_id, row.daily_close_enabled)


async def announce_channels(session: AsyncSession) -> dict[int, int]:
    """``guild_id -> chosen channel`` for every guild that has chosen one."""
    rows = await session.execute(
        select(GuildSettings.guild_id, GuildSettings.announce_channel_id).where(
            GuildSettings.announce_channel_id.is_not(None)
        )
    )
    return {int(guild_id): int(channel_id) for guild_id, channel_id in rows}


async def set_announce_channel(
    session: AsyncSession, guild_id: int, channel_id: int | None
) -> PostSettings:
    row = await _get_or_create(session, guild_id)
    row.announce_channel_id = channel_id
    return await get_settings(session, guild_id)


async def set_daily_close(
    session: AsyncSession, guild_id: int, enabled: bool
) -> PostSettings:
    row = await _get_or_create(session, guild_id)
    row.daily_close_enabled = enabled
    return await get_settings(session, guild_id)


async def _get_or_create(session: AsyncSession, guild_id: int) -> GuildSettings:
    row = await session.get(GuildSettings, guild_id)
    if row is None:
        row = GuildSettings(guild_id=guild_id, daily_close_enabled=True)
        session.add(row)
        await session.flush()
    return row
