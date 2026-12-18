"""The self-rescheduling watch loop — the heart of claude-continue.

Cycle:
  1. Decide the next fire time.
       - If a fixed schedule is configured (``at`` / ``every_hours``), use it.
       - Else read the active ccusage block → fire at ``reset + reset_offset
         correction + buffer``.
       - Else (idle / ccusage unavailable) poll and retry — on Windows
         continue-all with the limit gate on, first asking the sessions'
         transcripts whether one is parked on a reset that has passed.
  2. Sleep until the target, in ≤60s slices so we wake promptly after the Mac
     sleeps (a suspended ``sleep`` would otherwise overshoot by hours).
  3. Fire the action (broadcast ``continue`` / run the headless exec).
  4. Verify the window actually rolled (re-read ccusage). If it didn't —
     ccusage's reset estimate can be early — retry a bounded number of times.

All external effects (clock, sleep, ccusage, action) are injectable so the loop
can be unit-tested fast and offline.
"""

from __future__ import annotations

import signal
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from . import action as action_mod
from . import ccusage as ccusage_mod
from . import osenv, schedule
from .config import Config, clamp_timing
from .lock import PidLock
from .log import get_logger
from .model import Block

# The injectable ports of the watch loop (real impls are the module defaults).
# See ARCHITECTURE.md "Ports & contracts".
Clock = Callable[[], datetime]
Sleeper = Callable[[float], object]                # return ignored (real one is Event.wait -> bool)
BlockGetter = Callable[[float], Optional[Block]]   # raises ccusage.CcusageUnavailable
Performer = Callable[..., list]                    # action.perform(cfg, dry_run=False)
Stop = Callable[[], bool]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


@dataclass
class _Plan:
    kind: str  # "fire" | "poll"
    target: datetime | None = None
    block: Block | None = None
    reason: str = ""
    # Set when a wall-clock fire time (see run's fire_clock) was turned into an
    # offset against this plan's window: the loop keeps it for every later window.
    settled_offset: int | None = None
    # The target is the user's typed time (settled on this window, waited for when
    # far from it, or a sessions' fire raised to it): told on the "armed" record.
    typed: bool = False


@dataclass
class _FireResult:
    """Outcome of one attempt to perform the action."""

    targets: Optional[list] = None  # acted-on labels; None means the fire errored
    gated: bool = False  # the limit gate declined — nothing was waiting on a reset
    detail: str = ""
    retry_at: Optional[datetime] = None  # when the gate says to come back

    @property
    def acted(self) -> bool:
        return self.targets is not None


def _fire(cfg: Config, perform: Performer, logger) -> _FireResult:
    """Perform the action, never letting a failure crash the daemon."""
    try:
        return _FireResult(targets=perform(cfg, dry_run=False))
    except action_mod.NothingToResume as e:
        # Not a failure: require_limit is on and no session is parked on a spent
        # limit. Logged at INFO because it is the common, correct outcome of a
        # scheduled check — the window rolled while the user was working normally.
        logger.info("nothing to resume (%s)", e.detail or "no session waiting on a limit")
        return _FireResult(gated=True, detail=e.detail, retry_at=e.retry_at)
    except Exception as e:  # noqa: BLE001 - a failed fire must degrade, not crash
        logger.warning("fire failed: %s", e)
        return _FireResult()


def _use_typed_time(fire_clock, cfg: Config, logger):
    """A typed time whose moment has come: as a floor ("not before") it has done its
    job, whatever the attempt at it does — retries come after it anyway, and kept, it
    would be read as the same time tomorrow. Later windows use the estimate, not a
    correction from before (nor the typed time, which measured against one of them
    would only be hours away). Returns the new ``(fire_clock, cfg)``."""
    logger.info("the typed time %02d:%02d has come; later windows use the estimate",
                fire_clock[0], fire_clock[1], extra={"cc_settled_offset": 0})
    return None, replace(cfg, reset_offset=0)


def _next_plan(cfg: Config, now: datetime, get_block: BlockGetter, logger,
               fired: Optional[dict] = None, fire_clock=None,
               fire_at: Optional[datetime] = None,
               not_before: Optional[datetime] = None) -> _Plan:
    # A configured fixed schedule is treated as the primary trigger.
    if cfg.at or cfg.every_hours:
        target = schedule.fixed_target(
            now, at=cfg.at, every_hours=cfg.every_hours, anchor=cfg.anchor
        )
        return _Plan("fire", target=target, reason="fixed schedule")

    try:
        block = get_block(cfg.timeout)
    except ccusage_mod.CcusageUnavailable as e:
        logger.warning("ccusage unavailable: %s", e)
        return _Plan("poll", reason="ccusage unavailable")

    if block is None:
        # Quota mode wants a window OPEN; with none active, open one now. Resume
        # mode has nothing to resume when idle, so it just polls.
        if cfg.start_window:
            return _Plan("fire", target=now, reason="quota: no active window — opening one")
        return _Plan("poll", reason="idle (no active window)")

    settled = None
    far = False  # a typed time no correction of this window: still not continued before
    if fire_clock is not None:
        # The instant the window handed over (``fire_at``) when it fits, by the rule
        # the window settles by too (schedule.settle_pending).
        settled = schedule.settle_pending(block.reset_at, fire_clock[0], fire_clock[1],
                                          now, at=fire_at)
        if settled is None:
            far = True
            logger.warning("the typed time %02d:%02d is more than 5 h from this window's "
                           "reset (%s); continuing at the later of the two",
                           fire_clock[0], fire_clock[1], _fmt(block.reset_at))
            settled = 0  # the estimate itself, not a correction from before
        cfg = replace(cfg, reset_offset=settled)
    already = (fired or {}).get(block.id, ())
    target = schedule.next_target(block, cfg.buffer, cfg.reset_offset)
    if cfg.reset_offset:
        corrected = block.reset_at + timedelta(seconds=cfg.reset_offset)
        reason = "reset %s (corrected to %s, %+dm)" % (
            _fmt(block.reset_at), _fmt(corrected), round(cfg.reset_offset / 60))
    else:
        reason = "reset %s" % _fmt(block.reset_at)
    shown = not_before + timedelta(seconds=cfg.buffer) if not_before is not None else None
    if shown is not None and target < shown:
        # The main button promised not to continue before the time it showed (the
        # estimate it read, corrected, plus the buffer); an estimate read again here
        # may be earlier. Raised before the dedupe below, so a fire at it is one
        # tried time of this window, not one more on every pass.
        target = shown
        reason = "%s; not before %s, the time shown" % (
            reason, shown.astimezone().strftime("%H:%M"))
    # (a negative buffer would continue before this typed time: never earlier than it.
    # A typed time that settles on a window follows the buffer as configured.)
    late = fire_at + timedelta(seconds=max(cfg.buffer, 0)) if fire_at is not None else None
    if far and late is not None and target < late and late not in already:
        # A typed time is a promise not to continue before it (as on the sessions'
        # path): the estimate is waited past, and the typed time stays pending until
        # it comes (then used up, and later windows run on the estimate). The buffer
        # follows it, as it follows a typed time that settles on a window.
        return _Plan("fire", target=late, block=block, typed=True,
                     reason="%s; not before the typed %02d:%02d" % (reason, *fire_clock))

    if target in already:
        # The corrected time has already been tried for this window and didn't take.
        # A correction that fires EARLY otherwise burns the whole retry budget before
        # the real reset even arrives, and the window then expires with nothing done
        # (observed: a -80m correction gave up 16 minutes before the reset, leaving a
        # two-hour coverage gap), so the uncorrected reset gets its own attempt.
        #
        # Only when it is still AHEAD of the tried time, though: a late (positive)
        # correction leaves an uncorrected reset in the past, and firing that now
        # would be an extra `continue` carrying no new information — the spin-fire
        # this dedupe exists to prevent.
        raw = schedule.next_target(block, cfg.buffer, 0)
        if raw > target and raw not in already:
            return _Plan("fire", target=raw, block=block,
                         reason="%s — retrying at the uncorrected reset" % reason,
                         settled_offset=settled)
        return _Plan("poll", block=block, reason="window %s already handled" % block.id,
                     settled_offset=settled)
    return _Plan("fire", target=target, block=block, reason=reason, settled_offset=settled,
                 typed=settled is not None and not far)


def _sessions_can_drive(cfg: Config) -> bool:
    """Whether the transcripts may start a fire when ccusage sees no window: only on
    the path that checks every target against its own working directory's newest
    transcript (Windows continue-all with the limit gate on). The other paths gate on "any recent
    transcript is resumable" — one the user has closed counts for 12 hours — and
    then type into every matching idle session, so there the transcripts would
    choose to send into sessions they say nothing about."""
    return (cfg.require_limit and cfg.keystroke_all and not cfg.tmux and not cfg.exec_cmd
            and not cfg.start_window and osenv.detect() == osenv.WINDOWS)


def _plan_from_sessions(snap, now: datetime, orphan_fires: int, cfg: Config,
                        logger) -> Optional[_Plan]:
    """A plan from the transcripts when ccusage reports no window, or None to keep
    polling. Fires now when a session is parked on a reset that has passed (the
    action's own gate still decides which sessions get the text), arms on the
    soonest stated reset when sessions are waiting, and stops after ``retry_cap``
    such attempts, failed ones included, so a continue that never lands can't
    repeat forever. Between two of them the loop waits ``retry_interval`` (see run);
    the count starts again once no session is parked and none of those last seen
    parked has turned unreadable (see run)."""
    if snap is None or not snap.known:
        return None
    if snap.ready:
        if orphan_fires >= cfg.retry_cap:
            return None
        return _Plan("fire", target=now,
                     reason="ccusage sees no window, but %d session(s) are parked on a "
                            "passed reset" % snap.ready)
    if snap.soonest is not None and snap.soonest > now:
        return _Plan("fire", target=snap.soonest,
                     reason="ccusage sees no window; the sessions' own stated reset")
    return None


def _sleep_until(target: datetime, *, clock: Clock, sleep: Sleeper, stop: Stop, slice_s: int = 60) -> str:
    """Sleep until ``target`` in small slices. Returns "reached" or "stopped"."""
    while True:
        if stop():
            return "stopped"
        remaining = (target - clock()).total_seconds()
        if remaining <= 0:
            return "reached"
        sleep(min(float(slice_s), remaining))


@dataclass
class _Verdict:
    """What the post-fire check concluded."""

    confirmed: bool = False
    # An instant the caller MUST re-arm on. Set when the sessions are still limited
    # and told us when they come back. The caller cannot derive this itself: by then
    # ccusage reports no active window at all (the estimate "ended" while the paused
    # session made no activity), and an idle poll never fires in resume mode — so
    # dropping this on the floor leaves the session parked until a human notices.
    retry_at: Optional[datetime] = None


def _verify_and_retry(cfg: Config, old_block: Optional[Block], *, clock: Clock, sleep: Sleeper,
                      get_block: BlockGetter, perform: Performer, logger, stop: Stop,
                      snapshot: Optional[Callable] = None) -> _Verdict:
    """After firing, confirm the resume actually took.

    Returns a ``_Verdict``. ``confirmed`` means the loop can move on; ``retry_at``
    is a time the caller MUST re-arm on and is never merely advisory.

    TWO SIGNALS, in priority order.

    1. The sessions themselves (``snapshot``). Claude Code writes a rate-limit entry
       into a session's transcript when it cuts it off, and stops writing them the
       moment the session resumes, so "is anything still parked on a limit?" is
       answerable directly and immediately. This is the signal that matters, because
       it is the only one that can distinguish "the resume worked" from "ccusage
       hasn't noticed yet".

    2. ccusage (the fallback, and the only signal in quota mode). Proof of a resume
       is a NEW window whose reset is later than the one we fired for.

       Why it is only a fallback: ccusage floors a block's start to the whole hour
       and calls the end five hours later. A resume that lands INSIDE that bucket —
       which is every resume, when the real reset arrives before the estimate —
       produces messages ccusage attributes to the SAME block. The check then reads
       "the window never rolled" forever while the sessions are working perfectly
       well, and the retry loop types `continue` into them every couple of minutes.

    QUOTA idle-open (``old_block`` None): we opened a window from idle; success is
    *any* active window appearing. A SINGLE check, no retry loop — each retry would
    spawn another ``claude -p``. If no window registered, an unconfirmed verdict
    tells the caller to back off at poll cadence.
    """
    attempts = 0
    while True:
        delay = cfg.verify_delay if attempts == 0 else cfg.retry_interval
        if _sleep_until(clock() + timedelta(seconds=delay), clock=clock, sleep=sleep, stop=stop) == "stopped":
            return _Verdict(confirmed=True)  # shutting down; nothing to back off on

        # --- signal 1: the sessions' own transcripts ---------------------------
        if snapshot is not None and old_block is not None:
            snap = snapshot()
            if snap.known:
                if not snap.blocked:
                    # "nothing we can clear" rather than "nothing is limited": a
                    # model-capped session may still be sitting there, and it is not
                    # this fire's failure — no fire clears one. snap.detail names it.
                    logger.info("resumed: nothing left on a limit a continue can clear (%s)",
                                snap.detail)
                    return _Verdict(confirmed=True)
                if not snap.ready:
                    # Still limited, but the reset hasn't arrived. Re-firing now is
                    # pure noise — Claude will refuse every one. Hand the real reset
                    # time back to the caller, which re-arms on it.
                    #
                    # `soonest` is None when every held session is model-capped: there
                    # is no reset of ours to sleep to, so the caller falls back to the
                    # ordinary idle poll. That is more wake-ups than the single long
                    # sleep this used to take, and it is the honest cadence — the old
                    # sleep was to a time nothing would happen at.
                    logger.info("still limited until %s; re-arming instead of retrying",
                                _fmt(snap.soonest) if snap.soonest else "an unknown time")
                    return _Verdict(retry_at=snap.soonest)
                # ready > 0: the reset has passed and a session is STILL parked, so
                # the keystroke genuinely didn't land. Fall through and retry.

        # --- signal 2: ccusage --------------------------------------------------
        try:
            new_block = get_block(cfg.timeout)
        except ccusage_mod.CcusageUnavailable as e:
            logger.warning("post-fire ccusage check failed: %s; assuming ok", e)
            return _Verdict(confirmed=True)
        if new_block is not None and (old_block is None or new_block.reset_at > old_block.reset_at):
            logger.info("window active: next reset %s", _fmt(new_block.reset_at))
            return _Verdict(confirmed=True)
        if old_block is None:
            # quota idle-open didn't register a window; don't hammer with re-opens
            logger.info("opened a window but none is active yet; will retry next cycle")
            return _Verdict()
        if attempts >= cfg.retry_cap:
            _log_give_up(cfg, old_block, clock(), logger)
            return _Verdict()
        attempts += 1
        logger.warning("still on the old window (retry %d/%d) — re-firing", attempts, cfg.retry_cap)
        result = _fire(cfg, perform, logger)
        if result.gated:
            # The gate closed mid-retry. Either the sessions resumed (done) or they
            # are limited again with a new reset — carry that time back rather than
            # burning the rest of the budget on refusals.
            logger.info("re-fire held: %s", result.detail or "nothing waiting on a limit")
            return _Verdict(confirmed=result.retry_at is None, retry_at=result.retry_at)
        logger.info("re-fired -> %s", result.targets if result.acted else "(fire failed)")


def _log_give_up(cfg: Config, old_block: Block, now: datetime, logger) -> None:
    """Explain a spent retry budget honestly.

    The retry budget starts at the FIRE, not at the reset, so a fire scheduled
    early (a negative ``reset_offset``) can burn all of it before the window is even
    due to roll — every check correctly saying "not yet" about a window with an hour
    left to run. Saying "quota coverage has lapsed" there is simply wrong, and it
    hides the actual fault: the fire time. Say which case this is.
    """
    minutes = (cfg.verify_delay + cfg.retry_cap * cfg.retry_interval) // 60
    if now < old_block.reset_at:
        remaining = int((old_block.reset_at - now).total_seconds() // 60)
        logger.warning(
            "stopping retries after %d attempts (~%dm): fired %dm before the window was "
            "due to roll (reset %s), so it never could have. Re-arming for the real "
            "reset — check the 'Fire at' time if this repeats.",
            cfg.retry_cap, minutes, remaining, _fmt(old_block.reset_at),
        )
        return
    logger.warning(
        "gave up after %d retries (~%dm): window never rolled — quota coverage "
        "has lapsed; will retry when ccusage next reports a window",
        cfg.retry_cap, minutes,
    )


def _rearm(retry_at: Optional[datetime], block: Optional[Block], now: datetime):
    """``(pending, pending_block)`` for a session-supplied re-arm time.

    Only a time strictly in the future is honoured: a past one would make the loop
    fire immediately and, if the sessions kept reporting it, spin. The block travels
    with it so the next fire is still verified against the window it belongs to.
    """
    if retry_at is None or retry_at <= now:
        return (None, None)
    return (retry_at, block)


def _prune(fired_targets: dict, keep: str) -> None:
    """Drop bookkeeping for windows other than the current one.

    Block ids are per-window, so without this the map grows for the life of the
    daemon. Keeping only the live window is enough: an old window can never come
    back, and a *new* one must be fired for regardless of what we did to its
    predecessor.
    """
    for key in [k for k in fired_targets if k != keep]:
        del fired_targets[key]


def session_floor(fire_clock, typed_floor, not_before):
    """The earliest a fire the sessions start (no window) may be: a pending typed
    time's instant, else the time the window showed at the start. Pure."""
    if fire_clock is not None and typed_floor is not None:
        return typed_floor
    return not_before


def run(
    cfg: Config,
    *,
    logger=None,
    clock: Optional[Clock] = None,
    sleep: Optional[Sleeper] = None,
    get_block: Optional[BlockGetter] = None,
    perform: Optional[Performer] = None,
    stop: Optional[Stop] = None,
    use_lock: bool = True,
    max_fires: Optional[int] = None,
    snapshot: Optional[Callable] = None,
    fire_clock=None,
    fire_at: Optional[datetime] = None,
    not_before: Optional[datetime] = None,
) -> None:
    """Run the loop until ``stop``. ``fire_clock`` is an ``(hour, minute)`` the user
    typed as the fire time before any window was known (the GUI's "Fire at" with
    no estimate): the first window the loop sees turns it into ``reset_offset``,
    kept for every window after, as a correction typed against an estimate is.
    ``fire_at`` is the instant that time named when it was typed; without it, the
    next HH:MM after the start (a start a moment after it would read tomorrow's).
    ``not_before`` is the time the window's main button showed at the start ("Wait
    until 18:00"): a fire the sessions start with no window isn't made before it,
    nor one for a window before that time plus the buffer (its estimate, read again
    here, may differ from the one the window showed)."""
    logger = logger or get_logger()
    clock = clock or _utc_now
    get_block = get_block or ccusage_mod.get_active_block
    # The default ports travel together: a caller that injects its own performer has
    # replaced the world the action runs in, so the limit snapshot — which reads that
    # same world's transcripts — must come from the caller too, not from the real
    # filesystem. Injecting one and inheriting the other is how a unit test ends up
    # scanning the developer's actual ~/.claude.
    real_action = perform is None
    perform = perform or action_mod.perform
    # The per-session limit view the verifier prefers over ccusage. Deliberately NOT
    # conditioned on require_limit: the gate decides who gets typed into, while this
    # decides whether the fire took, and the ccusage signal is broken either way. A
    # user who opts out of the gate would otherwise still get the re-fire storm this
    # release exists to remove. Skipped only where there is no session to read: exec
    # runs a headless command and quota mode opens a window without touching a
    # terminal, so both keep ccusage as their only meaningful signal.
    if snapshot is None and real_action and not cfg.start_window and not cfg.exec_cmd:
        def snapshot():  # noqa: E306 - closes over cfg/clock
            return action_mod.snapshot(cfg, clock())

    # Floor any non-positive timing value so a fat-fingered config can't turn the
    # idle-poll / retry backoff into a busy loop (see config.clamp_timing).
    for name, value, floor in clamp_timing(cfg):
        logger.warning("%s=%r is below the %ds minimum; clamping", name, value, floor)

    # Default stop: an Event flipped by SIGTERM/SIGINT (launchd sends SIGTERM on
    # bootout). Using Event.wait as the sleeper means a signal interrupts the
    # sleep immediately, so the loop exits within launchd's grace period.
    event = None
    if stop is None:
        event = threading.Event()

        def _handler(signum, frame):
            event.set()

        # SIGBREAK is the Windows console-group signal (Ctrl-Break / taskkill);
        # include it so a launchd/Task-Scheduler stop ends the loop promptly.
        sigs = [signal.SIGTERM, signal.SIGINT]
        if hasattr(signal, "SIGBREAK"):
            sigs.append(signal.SIGBREAK)
        for sig in sigs:
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass  # not in main thread (e.g. under test)
        stop = event.is_set
    if sleep is None:
        sleep = event.wait if event is not None else time.sleep

    lock = PidLock() if use_lock else None
    if lock is not None:
        lock.acquire()

    fires = 0  # fires that actually reached a session (the number worth reporting)
    attempts = 0  # every completed trip through the fire branch, what max_fires bounds
    # Which fire *times* have been tried for the current window, keyed by block id.
    # Tracking the times (not just "this block was handled") is what lets a window
    # whose corrected fire time missed get a second attempt at its real reset — the
    # single-flag version wrote the window off after one miss and left the reset
    # unattended, which is how an early fire turned into hours of dead time.
    fired_targets: dict = {}
    # An explicit re-arm the SESSIONS asked for (their own stated reset), overriding
    # whatever ccusage would suggest next. Nothing else can supply it: once the
    # estimate has passed, ccusage reports no active window, and an idle poll never
    # fires in resume mode — so a paused session would sit there indefinitely.
    pending: Optional[datetime] = None
    pending_block: Optional[Block] = None
    # Fires made on the sessions' word alone, with no window ccusage could see (see
    # _plan_from_sessions); bounded by retry_cap like the verifier's re-fires.
    orphan_fires = 0
    orphan_told = False
    # The sessions last seen parked: if one of them can't be read now, it may still
    # be parked, so its being missing from `ready` proves nothing.
    last_parked: frozenset = frozenset()
    try:
        if cfg.exec_cmd:
            action_label = "exec"
        elif cfg.start_window:
            action_label = "open window (quota mode)"
        else:
            action_label = "send %r" % cfg.text
        logger.info("watch started (action: %s)", action_label)
        # A typed time, as the instant it named when it was typed (``fire_at``, from
        # the window), else the next HH:MM after the start: the floor for a fire the
        # sessions start with no window. Fixed once, so a retry a minute after it
        # isn't put off to the same time tomorrow.
        typed_floor = (fire_at if fire_at is not None
                       else schedule.next_clock(clock(), fire_clock[0], fire_clock[1])
                       if fire_clock is not None else None)

        def use_typed_time_if_come():
            # Passed (polling, planning, waiting): left, it would be measured against
            # tomorrow's first window as a correction of it, or a restart would read
            # it as the same time tomorrow.
            nonlocal fire_clock, cfg
            if fire_clock is not None and typed_floor is not None and clock() >= typed_floor:
                fire_clock, cfg = _use_typed_time(fire_clock, cfg, logger)

        def wait_until(target):
            # Every wait of the loop: one that runs past a pending typed time is split
            # at it, so it is used up on time even if the watch stops before target.
            use_typed_time_if_come()
            if fire_clock is not None and typed_floor is not None \
                    and clock() < typed_floor < target:
                if _sleep_until(typed_floor, clock=clock, sleep=sleep, stop=stop) == "stopped":
                    return "stopped"
                use_typed_time_if_come()
            result = _sleep_until(target, clock=clock, sleep=sleep, stop=stop)
            use_typed_time_if_come()  # also when stopped: the window must hear of it
            return result

        while not stop():
            use_typed_time_if_come()
            if pending is not None:
                plan = _Plan("fire", target=pending, block=pending_block,
                             reason="the sessions' own stated reset")
                pending = pending_block = None
            else:
                plan = _next_plan(cfg, clock(), get_block, logger, fired_targets,
                                  fire_clock=fire_clock, fire_at=typed_floor,
                                  not_before=not_before)
                if plan.settled_offset is not None:
                    cfg = replace(cfg, reset_offset=plan.settled_offset)
                    # cc_settled_offset lets a GUI show, and keep, what the loop runs on
                    logger.info("fire time %02d:%02d settled at %+d min from this window's "
                                "estimate; kept for later windows", fire_clock[0],
                                fire_clock[1], round(plan.settled_offset / 60),
                                extra={"cc_settled_offset": plan.settled_offset})
                    fire_clock = None

            if plan.kind == "poll" and plan.block is None and snapshot is not None \
                    and not (cfg.at or cfg.every_hours) and _sessions_can_drive(cfg) \
                    and plan.reason.startswith("idle"):
                # ccusage sees no window, but its estimate is floored to the hour and
                # expires before the real reset: a watch (re)started in that gap, or a
                # fire that failed near the estimate, polled forever while the
                # sessions sat parked. Ask the sessions themselves.
                snap = snapshot()
                if snap is not None and snap.known:
                    # Those parked now, and those parked before that can't be read
                    # now (they may still be parked); one read as not parked drops out.
                    last_parked = snap.ready_keys | (last_parked & snap.unknown_keys)
                    if not snap.ready and not last_parked:
                        # Nothing parked, and every session seen parked has been read as not parked: a
                        # fresh start. One that can't be read may still be parked, and
                        # resetting then would hand it new attempts each time it
                        # flickers; a session unreadable all along (a fresh, empty one)
                        # never was parked, so it doesn't hold the count.
                        orphan_fires, orphan_told = 0, False
                if snap is not None and snap.ready and orphan_fires >= cfg.retry_cap \
                        and not orphan_told:
                    orphan_told = True
                    logger.warning("%d session(s) still parked after %d attempt(s) with no "
                                   "window ccusage can see; leaving them to the next window",
                                   snap.ready, orphan_fires)
                plan = _plan_from_sessions(snap, clock(), orphan_fires, cfg, logger) or plan
                floor = session_floor(fire_clock, typed_floor, not_before)
                if floor is not None and plan.kind == "fire" and plan.target is not None \
                        and plan.target < floor:
                    # A time the user typed, or the one the button showed, is a promise
                    # not to continue before it.
                    plan = replace(plan, target=floor, reason="%s; not before %s"
                                   % (plan.reason, floor.astimezone().strftime("%H:%M")),
                                   typed=fire_clock is not None and floor == typed_floor)

            if plan.kind == "poll":
                logger.info("%s; polling in %ds", plan.reason, cfg.poll_interval)
                if wait_until(clock() + timedelta(seconds=cfg.poll_interval)) == "stopped":
                    break
                continue

            assert plan.target is not None  # a "fire" plan always carries a target
            # The instant rides along on the record, so a GUI can show the time the
            # loop is really waiting for (buffer, retries and re-arms included)
            # instead of re-deriving one from the estimate.
            logger.info("armed: fire at %s (%s)", _fmt(plan.target), plan.reason,
                        extra={"cc_fire_at": plan.target, "cc_typed_fire": plan.typed})
            if wait_until(plan.target) == "stopped":
                break

            result = _fire(cfg, perform, logger)
            attempts += 1
            if plan.block is None and not cfg.start_window and not (cfg.at or cfg.every_hours):
                # Every attempt counts, a failed one too: a fire that keeps failing
                # (the window not in front, the console refusing) would otherwise
                # retry every retry_interval for as long as the transcript says parked.
                orphan_fires = orphan_fires if result.gated else orphan_fires + 1
            else:
                orphan_fires = 0  # a window ccusage can see takes over again
            if result.acted:
                fires += 1
                logger.info("fired -> %s", result.targets or "(no matching sessions)")
                if plan.block is not None:
                    # Only a real fire consumes this target. A gated or failed
                    # attempt leaves it available, so the same window can be tried
                    # again when the sessions are actually ready.
                    fired_targets.setdefault(plan.block.id, set()).add(plan.target)
                    _prune(fired_targets, plan.block.id)
                # Verify resume fires (block set) and quota opens-from-idle
                # (block None, but quota mode): confirm a window is active, retry
                # if not. plan.block may be None here — _verify_and_retry handles it.
                if plan.block is not None or cfg.start_window:
                    verdict = _verify_and_retry(
                        cfg, plan.block, clock=clock, sleep=sleep, get_block=get_block,
                        perform=perform, logger=logger, stop=stop, snapshot=snapshot,
                    )
                    pending, pending_block = _rearm(verdict.retry_at, plan.block, clock())
                    # quota opened from idle but no window registered: back off at
                    # poll cadence instead of re-opening back-to-back forever.
                    if plan.block is None and not verdict.confirmed:
                        if wait_until(clock() + timedelta(seconds=cfg.poll_interval)) \
                                == "stopped":
                            break
            elif result.gated:
                # Nothing was waiting on a spent limit. Come back when the sessions
                # say they will be (their own stated reset beats any estimate), or at
                # poll cadence when they said nothing.
                pending, pending_block = _rearm(result.retry_at, plan.block, clock())
                if pending is None:
                    logger.info("nothing fired; polling in %ds", cfg.poll_interval)
                    if wait_until(clock() + timedelta(seconds=cfg.poll_interval)) == "stopped":
                        break
                else:
                    logger.info("nothing fired; next attempt %s", _fmt(pending))
            else:
                # A failed fire is NOT a handled window — deliberately leaves the
                # target unconsumed, so the next cycle retries this same window.
                logger.warning("fire failed; retrying in %ds", cfg.retry_interval)

            # Bound on ATTEMPTS, not successful fires: a run whose every fire fails
            # (or is held by the limit gate) must still terminate.
            if max_fires is not None and attempts >= max_fires:
                logger.info("max_fires=%d reached; exiting", max_fires)
                break

            if plan.block is None and result.acted and not cfg.start_window \
                    and not (cfg.at or cfg.every_hours):
                # fired on the sessions' word: give the continue time to land before
                # the transcripts are asked again
                if wait_until(clock() + timedelta(seconds=cfg.retry_interval)) == "stopped":
                    break

            if not result.acted and not result.gated:
                # Back off before re-arming, otherwise the (now past) target would
                # re-fire in a tight loop.
                if wait_until(clock() + timedelta(seconds=cfg.retry_interval)) == "stopped":
                    break
    finally:
        if lock is not None:
            lock.release()
    logger.info("watch stopped (fired %d time(s))", fires)
