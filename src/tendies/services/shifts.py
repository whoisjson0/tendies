"""The daily shift (§6): one short work situation per player per game day.

On weekdays it needs a job and a clock-in; on weekends anyone can take a side
gig. The scenario is stored when it is dealt, so reopening it never rerolls.
Picking a choice rolls one weighted outcome and pays its tip from the pool.

The scenarios live in ``data/shifts.json`` and are checked at import, so a bad
file stops the bot at startup rather than in the middle of someone's shift.
"""

from __future__ import annotations

import datetime as dt
import json
import random
from dataclasses import dataclass
from importlib import resources

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import config, gameday, money
from ..errors import BadInput, GameError, NotAllowed, NotFound
from ..lookups import get_employment
from ..models import Company, Job, ServerState, Shift

MAX_PROMPT_CHARS = 220
MAX_LABEL_CHARS = 40
MAX_OUTCOME_CHARS = 160


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
    weight: int
    tip: int
    text: str


@dataclass(frozen=True)
class Choice:
    label: str
    outcomes: tuple[Outcome, ...]


@dataclass(frozen=True)
class Scenario:
    id: str
    prompt: str
    choices: tuple[Choice, ...]


@dataclass(frozen=True)
class Catalog:
    jobs: dict[str, tuple[Scenario, ...]]
    industries: dict[str, tuple[Scenario, ...]]
    weekend: tuple[Scenario, ...]
    by_id: dict[str, Scenario]


def _text(value, limit: int, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{where}: needs 1 to {limit} characters of text")
    return value


def _whole(value, low: int, high: int, where: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{where}: needs a whole number from {low} to {high}")
    return value


def _parse_scenario(raw: dict) -> Scenario:
    sid = _text(raw["id"], 64, "scenario id")
    if not 2 <= len(raw["choices"]) <= 3:
        raise ValueError(f"{sid}: needs 2 or 3 choices")
    choices = []
    for c in raw["choices"]:
        if len(c["outcomes"]) < 2:
            raise ValueError(f"{sid}: every choice needs at least 2 outcomes")
        choices.append(Choice(
            label=_text(c["label"], MAX_LABEL_CHARS, f"{sid} label"),
            outcomes=tuple(
                Outcome(
                    weight=_whole(o["weight"], 1, 100, f"{sid} weight"),
                    tip=_whole(o["tip"], 0, config.MAX_SHIFT_TIP, f"{sid} tip"),
                    text=_text(o["text"], MAX_OUTCOME_CHARS, f"{sid} outcome"),
                )
                for o in c["outcomes"]
            ),
        ))
    return Scenario(
        id=sid,
        prompt=_text(raw["prompt"], MAX_PROMPT_CHARS, f"{sid} prompt"),
        choices=tuple(choices),
    )


def parse_catalog(raw: dict) -> Catalog:
    """Validate the data file. Raises ``ValueError`` naming what is wrong."""
    def pool(items: list) -> tuple[Scenario, ...]:
        return tuple(_parse_scenario(item) for item in items)

    try:
        jobs = {title: pool(items) for title, items in raw["jobs"].items()}
        industries = {name: pool(items) for name, items in raw["industries"].items()}
        weekend = pool(raw["weekend"])
    except (KeyError, TypeError, AttributeError) as err:
        raise ValueError(f"shifts.json is malformed: {err!r}") from err

    titles = {job.title for seed in config.STATE_COMPANIES for job in seed.jobs}
    if set(jobs) != titles:
        raise ValueError(f"state jobs don't match config: {sorted(set(jobs) ^ titles)}")
    if set(industries) != set(config.INDUSTRIES):
        raise ValueError(
            "industries don't match config: "
            f"{sorted(set(industries) ^ set(config.INDUSTRIES))}"
        )

    by_id: dict[str, Scenario] = {}
    for group in (*jobs.values(), *industries.values(), weekend):
        if not group:
            raise ValueError("every job, industry and the weekend needs a scenario")
        for scenario in group:
            if scenario.id in by_id:
                raise ValueError(f"duplicate scenario id {scenario.id!r}")
            by_id[scenario.id] = scenario
    return Catalog(jobs=jobs, industries=industries, weekend=weekend, by_id=by_id)


CATALOG = parse_catalog(json.loads(
    resources.files("tendies").joinpath("data", "shifts.json").read_text("utf-8")
))


# ---------------------------------------------------------------------------
# Dealing and playing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ShiftPrompt:
    scenario_id: str
    text: str
    choices: tuple[str, ...]
    weekend: bool


@dataclass(frozen=True)
class ShiftResult:
    scenario_id: str
    prompt: str
    choice_label: str
    text: str
    tip_gross: int
    tip_tax: int
    weekend: bool


async def _scenario_pool(
    session: AsyncSession, state: ServerState, user_id: int
) -> tuple[Scenario, ...]:
    """The scenarios this player can be dealt today. Raises if they can't work."""
    if gameday.is_weekend(state.game_day):
        return CATALOG.weekend
    employment = await get_employment(session, state.guild_id, user_id)
    if employment is None:
        raise NotFound("You need a job before you can work a shift. Pick one with `/jobs`.")
    if not employment.clocked_in:
        raise NotAllowed("Clock in first with `/clockin`, then your shift starts.")
    company = await session.get(Company, employment.company_id)
    if company.is_state:
        job = await session.get(Job, employment.job_id)
        if job.title in CATALOG.jobs:
            return CATALOG.jobs[job.title]
    return CATALOG.industries[company.industry]


def _already_played(weekend: bool) -> GameError:
    if weekend:
        return GameError("You've done today's side gig. There's another one tomorrow.")
    return GameError("You've already worked today's shift. Come back tomorrow.")


async def deal_shift(
    session: AsyncSession,
    state: ServerState,
    user_id: int,
    *,
    rng: random.Random | None = None,
) -> ShiftPrompt:
    """Today's situation for this player, dealing one if they have none yet."""
    weekend = gameday.is_weekend(state.game_day)
    shift = await session.get(Shift, (state.guild_id, user_id, state.game_day))
    if shift is not None and shift.choice is not None:
        raise _already_played(weekend)
    pool = await _scenario_pool(session, state, user_id)

    # A release may have dropped the stored scenario; only then is it replaced.
    if shift is None or shift.scenario_id not in CATALOG.by_id:
        last = await session.scalar(
            select(Shift.scenario_id)
            .where(
                Shift.guild_id == state.guild_id,
                Shift.user_id == user_id,
                Shift.game_day != state.game_day,
            )
            .order_by(Shift.game_day.desc())
            .limit(1)
        )
        fresh = [s for s in pool if s.id != last] or list(pool)
        scenario = (rng or random).choice(fresh)
        if shift is None:
            shift = Shift(
                guild_id=state.guild_id,
                user_id=user_id,
                game_day=state.game_day,
                scenario_id=scenario.id,
            )
            session.add(shift)
        else:
            shift.scenario_id = scenario.id
        await session.flush()

    scenario = CATALOG.by_id[shift.scenario_id]
    return ShiftPrompt(
        scenario_id=scenario.id,
        text=scenario.prompt,
        choices=tuple(c.label for c in scenario.choices),
        weekend=weekend,
    )


async def play_shift(
    session: AsyncSession,
    state: ServerState,
    user_id: int,
    scenario_id: str,
    choice: int,
    *,
    rng: random.Random | None = None,
) -> ShiftResult:
    """Resolve today's shift with ``choice`` (0-based) and pay the tip.

    ``scenario_id`` is what the player was looking at; if it isn't today's, the
    click came from an old message and nothing happens. If the pool can't cover
    the tip, the shift still counts and pays 0.
    """
    weekend = gameday.is_weekend(state.game_day)
    shift = await session.get(Shift, (state.guild_id, user_id, state.game_day))
    if shift is None or shift.scenario_id != scenario_id:
        raise GameError("That shift is over. Open today's with `/play`.")
    if shift.choice is not None:
        raise _already_played(weekend)
    await _scenario_pool(session, state, user_id)  # still employed and clocked in

    scenario = CATALOG.by_id.get(scenario_id)
    if scenario is None:
        raise GameError("That shift isn't available any more. Get another with `/play`.")
    if type(choice) is not int or not 0 <= choice < len(scenario.choices):
        raise BadInput("Pick one of the choices shown.")

    picked = scenario.choices[choice]
    outcome = (rng or random).choices(
        picked.outcomes, weights=[o.weight for o in picked.outcomes]
    )[0]
    user = await money.get_or_create_user(session, state.guild_id, user_id)
    gross, tax = await money.pay_bonus(
        session, state, user, outcome.tip, state.game_day,
        tx_type="tip", note=scenario.id,
    )
    shift.choice = choice
    shift.tip_gross = gross
    await session.flush()
    return ShiftResult(
        scenario_id=scenario.id,
        prompt=scenario.prompt,
        choice_label=picked.label,
        text=outcome.text,
        tip_gross=gross,
        tip_tax=tax,
        weekend=weekend,
    )


# ---------------------------------------------------------------------------
# The day's best tip, for the close
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BestTip:
    user_id: int
    tip_gross: int
    prompt: str
    choice_label: str


async def best_tip(
    session: AsyncSession, guild_id: int, game_day: dt.date
) -> BestTip | None:
    """The day's biggest tip, or ``None`` if nobody earned one. Ties go to the
    lowest user id."""
    rows = await session.scalars(
        select(Shift)
        .where(
            Shift.guild_id == guild_id,
            Shift.game_day == game_day,
            Shift.choice.is_not(None),
            Shift.tip_gross > 0,
        )
        .order_by(Shift.tip_gross.desc(), Shift.user_id.asc())
    )
    for shift in rows:
        scenario = CATALOG.by_id.get(shift.scenario_id)
        # Skip a shift whose text a release removed or shortened since.
        if scenario is not None and shift.choice < len(scenario.choices):
            return BestTip(
                user_id=shift.user_id,
                tip_gross=shift.tip_gross,
                prompt=scenario.prompt,
                choice_label=scenario.choices[shift.choice].label,
            )
    return None
