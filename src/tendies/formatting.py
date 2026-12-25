"""Number + display formatting for nuggie figures.

Two styles are used across the bot:

* ``fmt`` — full, comma-grouped integers (``1,000,000,000,000``) for precise
  views like ``$pool`` and ``$dividend`` breakdowns.
* ``abbr`` — abbreviated with a K/M/B/T suffix (``43.2B``) for leaderboards and
  dense tables.

"Real" figures divide a nominal value by the inflation index before formatting.
"""

from __future__ import annotations

import re

_FORMATTING = re.compile(r"[\\*_~`|\[\]()<>#:]|^[-+]|^\d+(?=\.)")


def plain(text: str | None, limit: int) -> str:
    """One line, cut to ``limit``. For button labels, menu options and form
    titles, where Discord shows markdown literally."""
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _escape(match: re.Match) -> str:
    found = match.group()
    return f"{found}\\" if found.isdigit() else f"\\{found}"


def safe(text: str | None, limit: int = 60) -> str:
    """Player-written text for a message body: one line, cut short, unable to
    format anything, link anywhere or mention anyone.

    Escapes every special character once, in one pass. Escaping only what looks
    like complete markdown leaves gaps, as ``[a] [b](https://…)`` showed."""
    return _FORMATTING.sub(_escape, plain(text, limit)).replace("@", "@\u200b")


def fmt(n: int | float) -> str:
    """Comma-grouped integer, e.g. ``1,042,000,000``."""
    return f"{int(round(n)):,}"


def abbr(n: int | float) -> str:
    """Abbreviated magnitude with one decimal, e.g. ``43.2B``, ``612.0K``.

    Values under 1,000 are shown exactly with comma grouping.
    """
    n = float(n)
    sign = "-" if n < 0 else ""
    n = abs(n)
    for threshold, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= threshold:
            return f"{sign}{n / threshold:.1f}{suffix}"
    return f"{sign}{int(round(n)):,}"


def real(nominal: int | float, inflation_index: float) -> float:
    """Convert a nominal nuggie figure to real terms."""
    if inflation_index <= 0:
        return float(nominal)
    return float(nominal) / inflation_index


def fmt_real(nominal: int | float, inflation_index: float) -> str:
    """Comma-grouped real value (nominal / index)."""
    return fmt(real(nominal, inflation_index))


def abbr_real(nominal: int | float, inflation_index: float) -> str:
    """Abbreviated real value (nominal / index)."""
    return abbr(real(nominal, inflation_index))


def pct(x: float) -> str:
    """Format a fraction as a signed percentage, e.g. ``+148%``, ``-1.2%``."""
    p = x * 100
    if abs(p) >= 10:
        return f"{p:+.0f}%"
    return f"{p:+.1f}%"


def shares_pct(shares: int, total: int) -> str:
    """``shares`` as a percentage of ``total`` (``92.0%``)."""
    if total <= 0:
        return "0.0%"
    return f"{shares / total * 100:.1f}%"


def bar(current: int | float, target: int | float, width: int = 10) -> str:
    """A text progress bar. Only a finished goal fills the last block."""
    share = min(1.0, max(0.0, current / target)) if target > 0 else 1.0
    filled = width if share >= 1 else min(width - 1, int(share * width))
    return "▰" * filled + "▱" * (width - filled)


def count(n: int, one: str, many: str | None = None) -> str:
    """``1 worker``, ``3 workers``."""
    return f"{n:,} {one if n == 1 else many or one + 's'}"
