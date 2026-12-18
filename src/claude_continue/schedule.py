"""Compute *when* to fire.

Two strategies:
- ``next_target``: from a live ccusage block (reset + buffer). The default.
- ``fixed_target``: a clock-based fallback for when ccusage is unavailable or
  the user wants windows anchored to specific hours (``--at`` / ``--every``).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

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
        # In the hour skipped going forward, the later reading (see _local_instants):
        # never before the time asked.
        day = local_now.replace(tzinfo=None, hour=hh, minute=mm, second=0, microsecond=0)
        while True:
            instants = _local_instants(day)
            if instants[0] > local_now:
                return instants[0]
            second = instants[-1]
            if len(instants) == 2 and second > local_now \
                    and second.utcoffset() == local_now.utcoffset():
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


def _local_instants(naive: datetime) -> list:
    """The instants a local wall time names, earliest first, as local times: two in
    the hour the clocks go back, one otherwise. A time in the hour skipped going
    forward names none; it is taken as the later of the two readings (03:30 as
    04:30 summer time), never the earlier, which would come before the time asked.

    Decided by mapping each reading back to the wall clock, not by which ``fold``
    gives which: that differs between ``timestamp()`` and ``astimezone()``, and
    between the C and pure-Python datetime."""
    readings = sorted({datetime.fromtimestamp(naive.replace(fold=f).timestamp(), timezone.utc)
                       for f in (0, 1)})
    real = [r for r in readings if r.astimezone().replace(tzinfo=None) == naive]
    return [r.astimezone() for r in (real or readings[-1:])]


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
    # Both folds: in the hour the clocks go back, HH:MM names two instants (as in
    # settle_typed_time, so a time settled there re-reads as the same one).
    candidates = [c for d in (-1, 0, 1) for c in _local_instants(naive + timedelta(days=d))]
    best = min(candidates, key=lambda c: abs((c - raw_reset).total_seconds()))
    return int(round((best - raw_reset).total_seconds()))


# A usage window is five hours long: a typed time further than that from the
# estimate isn't a correction of it.
MAX_CORRECTION_S = 5 * 3600


def next_clock(now: datetime, hh: int, mm: int) -> datetime:
    """The next instant after ``now`` that the local clock shows HH:MM, right across
    a change of the clocks (the ``at`` rule of :func:`fixed_target`)."""
    return fixed_target(now, at="%02d:%02d" % (hh, mm))


def settle_typed_time(raw_reset, hh: int, mm: int, now: datetime) -> int | None:
    """The correction (seconds added to the estimate ``raw_reset``) that makes a fire
    land on the local time HH:MM a user typed before the estimate was known, or None
    when no such correction is sensible.

    Of the HH:MM instants still ahead of ``now``, the one nearest the estimate: never
    one already past, which would fire at once. None when even that one is more than
    :data:`MAX_CORRECTION_S` from the estimate (07:00 typed for a 17:00 reset), since
    it would be kept for every later window too. Pure."""
    local = raw_reset.astimezone()
    naive = local.replace(hour=hh, minute=mm, second=0, microsecond=0, tzinfo=None)
    # Both folds: on the night the clocks go back, HH:MM names two instants, and the
    # second may still be ahead when the first is gone.
    ahead = [c for d in (-1, 0, 1, 2) for c in _local_instants(naive + timedelta(days=d))
             if c > now]
    if not ahead:
        return None
    best = min(ahead, key=lambda c: abs((c - raw_reset).total_seconds()))
    offset = int(round((best - raw_reset).total_seconds()))
    return offset if abs(offset) <= MAX_CORRECTION_S else None


def settle_pending(raw_reset, hh: int, mm: int, now: datetime,
                   at: datetime | None = None) -> int | None:
    """:func:`settle_typed_time`, preferring ``at``, the instant the window kept for
    the typed time, when it is still ahead and a correction of this window: on the
    night the clocks go back, re-deriving it from HH:MM took the other of the two
    02:30s, an hour off what the window showed. The window and the loop both settle
    by this, so the same input fires at the same instant whenever the estimate
    arrives. Pure."""
    if at is not None and at > now:
        offset = int(round((at - raw_reset).total_seconds()))
        if abs(offset) <= MAX_CORRECTION_S:
            return offset
    return settle_typed_time(raw_reset, hh, mm, now)


def parse_hhmm(s: str) -> tuple[int, int]:
    parts = s.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid HH:MM time: {s!r}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError(f"time out of range: {s!r}")
    return hh, mm
