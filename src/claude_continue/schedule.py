"""Compute *when* to fire.

Two strategies:
- ``next_target``: from a live ccusage block (reset + buffer). The default.
- ``fixed_target``: a clock-based fallback for when ccusage is unavailable or
  the user wants windows anchored to specific hours (``--at`` / ``--every``).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from .model import Block


def next_target(block: Block, buffer_seconds: int, offset_seconds: int = 0) -> datetime:
    """The instant to fire for a given active block: reset + correction + buffer (UTC).

    ``offset_seconds`` corrects a systematically-wrong ccusage estimate (it floors
    the window start to the hour, so the estimate runs early); 0 trusts the estimate
    as-is. The buffer then keeps us off the exact boundary, where the dying
    (exhausted) window may still be in effect.
    """
    return block.reset_at + timedelta(seconds=offset_seconds + buffer_seconds)


def fixed_target(
    now: datetime,
    at: str | None = None,
    every_hours: float | None = None,
    anchor: str | None = None,
) -> datetime:
    """Next fire time from a fixed clock schedule, in the local timezone.

    - ``at="HH:MM"``: the next occurrence of that wall-clock time.
    - ``every_hours`` (+ optional ``anchor="HH:MM"``): the next multiple of
      ``every_hours`` past the anchor that lies strictly in the future.
    """
    local_now = now.astimezone()

    if at is not None:
        hh, mm = parse_hhmm(at)
        # Naive wall-clock arithmetic, localized at the end (as the every_hours branch
        # does): local_now carries a FIXED offset, so a replace() on it kept the
        # pre-seam offset and fired an hour off on the day the clocks change.
        # On the night the clocks go back the hour repeats, and the wall-clock time
        # names two instants. Compared as instants, so in the second pass through the
        # hour a time the naive clock calls "later", whose first occurrence is gone,
        # isn't answered with a moment that has already passed. The second instant is
        # taken only once the clocks HAVE gone back (``now`` is on its offset): during
        # the first pass, just after firing at the first one, it would be the same
        # day's time a second time.
        day = local_now.replace(tzinfo=None, hour=hh, minute=mm, second=0, microsecond=0)
        while True:
            first = day.replace(fold=0).astimezone()
            if first > local_now:
                return first
            second = day.replace(fold=1).astimezone()
            if second > local_now and second.utcoffset() == local_now.utcoffset():
                return second
            day += timedelta(days=1)

    if every_hours is not None:
        if every_hours <= 0:
            raise ValueError("every_hours must be positive")
        hh, mm = parse_hhmm(anchor or "00:00")
        # Step from a FIXED wall-clock epoch (anchor HH:MM on a constant date),
        # using naive-local arithmetic, so the cadence is one continuous H-hour
        # grid that never restarts at the daily anchor. Re-anchoring per call-day
        # would inject an extra, off-schedule fire whenever H doesn't divide 24.
        step_seconds = every_hours * 3600.0
        now_naive = local_now.replace(tzinfo=None)
        ref_naive = datetime(2000, 1, 1, hh, mm)
        elapsed = (now_naive - ref_naive).total_seconds()
        steps = math.floor(elapsed / step_seconds) + 1  # first grid point strictly after now
        target = (ref_naive + timedelta(seconds=steps * step_seconds)).astimezone()
        # A grid point that lands in a DST spring-forward gap is a nonexistent
        # wall-clock time; astimezone() can localize it backward, leaving target
        # <= now. Step forward until it's genuinely in the future.
        while target <= local_now:
            steps += 1
            target = (ref_naive + timedelta(seconds=steps * step_seconds)).astimezone()
        return target

    raise ValueError("fixed_target requires either `at` or `every_hours`")


def offset_from_clock(raw_reset, hh: int, mm: int) -> int:
    """Seconds to add to the ccusage estimate ``raw_reset`` (tz-aware UTC) so firing
    lands on the local wall-clock time HH:MM the user typed in the "Fire at" field.

    Picks the HH:MM occurrence NEAREST the estimate (within ±1 day), so a late-evening
    estimate corrected to an after-midnight time resolves to "20 min later", not "23h
    earlier" — the flooring error is under an hour, so nearest is unambiguous. Pure
    and testable. Returns a signed second count (negative if the real reset is earlier
    than the estimate).

    DST-correct: each candidate is built as a NAIVE local wall-clock time and localized
    with ``.astimezone()`` (which reads the OS zone, DST and all), so a target on the
    far side of a spring-forward / fall-back seam gets the offset actually in effect at
    that wall-clock time — not the estimate's offset. (A plain ``.replace(hour=...)`` on
    the estimate would pin the wrong offset and schedule the fire up to an hour off.)"""
    naive = raw_reset.astimezone().replace(hour=hh, minute=mm, second=0, microsecond=0, tzinfo=None)
    candidates = [(naive + timedelta(days=d)).astimezone() for d in (-1, 0, 1)]
    best = min(candidates, key=lambda c: abs((c - raw_reset).total_seconds()))
    return int(round((best - raw_reset).total_seconds()))


def parse_hhmm(s: str) -> tuple[int, int]:
    parts = s.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid HH:MM time: {s!r}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError(f"time out of range: {s!r}")
    return hh, mm
