"""Phrases shared by several cards."""

from __future__ import annotations

import datetime as dt

from .. import config, gameday
from ..discordutil import safe
from ..events import EVENT_TEMPLATES
from ..formatting import fmt

_OWN_HEADLINES = frozenset(f"{t.emoji} {t.blurb}" for t in EVENT_TEMPLATES)


def headline(blurb: str) -> str:
    """Our own headlines carry an emoji; a Manager's is typed text."""
    return blurb if blurb in _OWN_HEADLINES else safe(blurb, 200)


def closes(bot, state) -> str:
    """When today ends, e.g. "in 5 hours" in the reader's own clock."""
    if getattr(bot.settings, "accelerated_mode", False):
        return "when the day closes"
    return f"<t:{_midnight(bot, state)}:R>"


def _midnight(bot, state) -> int:
    zone = gameday.calendar_timezone(getattr(bot.settings, "calendar_timezone", None))
    end = dt.datetime.combine(state.game_day + dt.timedelta(days=1), dt.time(), tzinfo=zone)
    return int(end.timestamp())


def inflated(state) -> bool:
    return abs(state.inflation_index - 1.0) > 1e-9


def inflation_note(state) -> str | None:
    if not inflated(state):
        return None
    return (
        f"A Manager printed money, so prices are up {(state.inflation_index - 1) * 100:.1f}% "
        "since day one. Net worth and valuations are in day-one nug."
    )


def weekend(state) -> bool:
    return not gameday.is_business_day(state.game_day)


def wage_hint() -> str:
    wages = [job.daily_wage for co in config.STATE_COMPANIES for job in co.jobs]
    return (
        f"State jobs pay {fmt(min(wages))} to {fmt(max(wages))}. A worker brings in "
        f"about {fmt(config.DEFAULT_PRODUCTIVITY)} a day."
    )


def pct(value: float) -> str:
    return "<0.01%" if 0 < value < 0.01 else f"{value:.2f}".rstrip("0").rstrip(".") + "%"
