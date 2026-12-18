import logging
import unittest
from datetime import timedelta
from unittest import mock

import _support  # noqa: F401
from _support import FakeClock, utc

from claude_continue import action as action_mod
from claude_continue import limits as limits_mod
from claude_continue import watch
from claude_continue.ccusage import CcusageUnavailable
from claude_continue.config import Config
from claude_continue.model import Block


def setUpModule():
    # Silence watch's log output for these tests — but scoped to this module and
    # restored after, so it doesn't leak into other modules (e.g. the GUI tests
    # whose fire-tap relies on logging being enabled).
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


def block(idx, end):
    return Block(id="b%d" % idx, start=end - timedelta(hours=5), end=end,
                 actual_end=None, is_active=True, is_gap=False)


def cfg(**kw):
    base = dict(buffer=90, verify_delay=90, retry_cap=6, retry_interval=300, poll_interval=600)
    base.update(kw)
    return Config(**base)


class TestSleepUntil(unittest.TestCase):
    def test_reaches_target_in_slices(self):
        fc = FakeClock(utc(2026, 6, 14, 6))
        target = fc.now() + timedelta(seconds=130)
        slices = []
        orig = fc.sleep

        def rec(s):
            slices.append(s)
            orig(s)

        res = watch._sleep_until(target, clock=fc.now, sleep=rec, stop=lambda: False, slice_s=60)
        self.assertEqual(res, "reached")
        self.assertEqual(slices, [60, 60, 10])  # capped at 60s

    def test_wakes_after_overshoot(self):
        # Simulate the Mac sleeping: a single sleep jumps the clock far past target.
        fc = FakeClock(utc(2026, 6, 14, 6))
        target = fc.now() + timedelta(seconds=600)
        calls = []

        def jumpy(s):
            calls.append(s)
            fc.t += timedelta(seconds=3600)  # overshoot

        res = watch._sleep_until(target, clock=fc.now, sleep=jumpy, stop=lambda: False)
        self.assertEqual(res, "reached")
        self.assertEqual(len(calls), 1)  # detected overshoot after one slice, not one long sleep

    def test_stop_interrupts(self):
        fc = FakeClock(utc(2026, 6, 14, 6))
        target = fc.now() + timedelta(hours=5)
        res = watch._sleep_until(target, clock=fc.now, sleep=fc.sleep, stop=lambda: True)
        self.assertEqual(res, "stopped")


class TestWatchLoop(unittest.TestCase):
    def _run(self, *, get_block, perform, start, **cfgkw):
        fc = FakeClock(start)
        watch.run(cfg(**cfgkw), clock=fc.now, sleep=fc.sleep, get_block=get_block,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=1)
        return fc

    def test_happy_path_single_fire_at_reset_plus_buffer(self):
        T0 = utc(2026, 6, 14, 6)
        st = {"rolled": False}
        fired = []
        fc = FakeClock(T0 - timedelta(minutes=10))

        def gb(timeout=30):
            return block(2, T0 + timedelta(hours=5)) if st["rolled"] else block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["rolled"] = True  # firing rolls the window
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0], T0 + timedelta(seconds=90))

    def test_reset_offset_shifts_fire_time(self):
        # a +42m correction makes the watch fire at reset + offset + buffer, not
        # reset + buffer — the GUI "Fire at" override flowing through the loop.
        T0 = utc(2026, 6, 14, 6)
        st = {"rolled": False}
        fired = []
        fc = FakeClock(T0 - timedelta(minutes=10))

        def gb(timeout=30):
            return block(2, T0 + timedelta(hours=5)) if st["rolled"] else block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["rolled"] = True
            return ["s"]

        watch.run(cfg(reset_offset=42 * 60), clock=fc.now, sleep=fc.sleep, get_block=gb,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0], T0 + timedelta(seconds=42 * 60 + 90))

    def test_quota_mode_with_active_block_applies_offset(self):
        # both GUI buttons honour the correction: quota mode with an active window
        # fires at reset + offset + buffer too (not just the resume button).
        T0 = utc(2026, 6, 14, 6)
        st = {"rolled": False}
        fired = []
        fc = FakeClock(T0 - timedelta(minutes=10))

        def gb(timeout=30):
            return block(2, T0 + timedelta(hours=5)) if st["rolled"] else block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["rolled"] = True
            return ["open window"]

        watch.run(cfg(start_window=True, reset_offset=30 * 60), clock=fc.now, sleep=fc.sleep,
                  get_block=gb, perform=perform, stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0], T0 + timedelta(seconds=30 * 60 + 90))

    def test_negative_offset_with_target_in_past_fires_promptly(self):
        # a -30m correction whose corrected target is already behind "now" must fire
        # at once (sleep_until returns "reached" immediately) — not hang or spin.
        T0 = utc(2026, 6, 14, 6)
        st = {"rolled": False}
        fired = []
        fc = FakeClock(T0)  # now == reset, so target = reset - 30m + 90s is in the past

        def gb(timeout=30):
            return block(2, T0 + timedelta(hours=5)) if st["rolled"] else block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["rolled"] = True
            return ["s"]

        watch.run(cfg(reset_offset=-30 * 60), clock=fc.now, sleep=fc.sleep, get_block=gb,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0], T0)  # fired at "now", the past target didn't delay or loop

    def test_retries_until_window_rolls(self):
        T0 = utc(2026, 6, 14, 6)
        st = {"fires": 0}
        fired = []
        fc = FakeClock(T0 - timedelta(minutes=1))

        def gb(timeout=30):
            return block(9, T0 + timedelta(hours=5)) if st["fires"] >= 2 else block(1, T0)

        def perform(c, dry_run=False):
            st["fires"] += 1
            fired.append(fc.now())
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        self.assertGreaterEqual(len(fired), 2)

    def test_idle_polls_then_fires_when_window_appears(self):
        T0 = utc(2026, 6, 14, 6)
        st = {"reads": 0, "rolled": False}
        fired = []
        fc = FakeClock(T0)

        def gb(timeout=30):
            st["reads"] += 1
            if st["rolled"]:
                return block(2, T0 + timedelta(hours=10))
            if st["reads"] <= 2:
                return None  # idle
            return block(1, T0 + timedelta(hours=5))

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["rolled"] = True
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)

    def test_nonpositive_poll_interval_does_not_busy_loop(self):
        # A poll_interval of 0 (from a bad config/env value) must not spin: the
        # loop should clamp it and actually sleep between idle polls instead of
        # re-running ccusage every iteration with the clock frozen.
        T0 = utc(2026, 6, 14, 6)
        st = {"reads": 0, "rolled": False}
        fired = []
        fc = FakeClock(T0)
        sleeps = []

        def gb(timeout=30):
            st["reads"] += 1
            if st["rolled"]:
                return block(2, T0 + timedelta(hours=10))
            if st["reads"] <= 3:
                return None  # idle
            return block(1, T0 + timedelta(hours=5))

        def rec(s):
            sleeps.append(s)
            fc.sleep(s)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["rolled"] = True  # firing rolls the window so verify passes
            return ["s"]

        watch.run(cfg(poll_interval=0), clock=fc.now, sleep=rec, get_block=gb,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)
        # Each idle poll slept (clamped to >=1s), so the clock advanced and the
        # idle reads are bounded — not an unbounded spin.
        self.assertGreaterEqual(len(sleeps), 3)
        self.assertTrue(all(s >= 1 for s in sleeps))
        self.assertGreater(fc.now(), T0)

    def test_quota_mode_opens_window_when_idle(self):
        # quota mode + idle (no active window) -> open one NOW; verify sees it appear
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        st = {"fires": 0}
        fired = []

        def gb(timeout=30):
            return block(1, T0 + timedelta(hours=5)) if st["fires"] >= 1 else None

        def perform(c, dry_run=False):
            st["fires"] += 1
            fired.append(fc.now())
            return ["open window"]

        watch.run(cfg(start_window=True), clock=fc.now, sleep=fc.sleep, get_block=gb,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)  # did NOT just poll — it opened a window

    def test_quota_idle_open_retries_across_cycles_until_window_appears(self):
        # first open doesn't register a window; the loop backs off and opens again
        # next cycle (poll-paced, NOT a tight re-fire loop) until one appears
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        st = {"fires": 0}
        fired = []

        def gb(timeout=30):
            return block(1, T0 + timedelta(hours=5)) if st["fires"] >= 2 else None

        def perform(c, dry_run=False):
            st["fires"] += 1
            fired.append(fc.now())
            return ["open window"]

        watch.run(cfg(start_window=True), clock=fc.now, sleep=fc.sleep, get_block=gb,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=2)
        self.assertEqual(len(fired), 2)  # opened, didn't register, opened again -> registered

    def test_quota_idle_open_never_registers_is_poll_paced_not_spam(self):
        # regression: if opened windows NEVER register, don't re-open back-to-back;
        # each attempt is separated by ~poll_interval, not retry_interval.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        fired = []

        def gb(timeout=30):
            return None  # a window never appears

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["open window"]

        # stop after ~25 min of fake time; with verify_delay=90 + poll_interval=600
        # between opens, that's only a couple of attempts — not dozens.
        watch.run(cfg(start_window=True, verify_delay=90, poll_interval=600, retry_cap=30),
                  clock=fc.now, sleep=fc.sleep, get_block=gb,
                  stop=lambda: fc.now() > T0 + timedelta(minutes=25), perform=perform, use_lock=False)
        self.assertLessEqual(len(fired), 4)  # poll-paced, bounded — not ~30/hr spam

    def test_dedupe_prevents_spin_on_unrolling_window(self):
        T0 = utc(2026, 6, 14, 6)
        fired = []
        fc = FakeClock(T0 - timedelta(seconds=30))

        def gb(timeout=30):
            return block(7, T0)  # never rolls

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        # no max_fires; stop once the clock has advanced well past any retries
        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: fc.now() > T0 + timedelta(hours=3), use_lock=False)
        # 1 initial fire + retry_cap (6) re-fires, then dedupe → no further fires
        self.assertEqual(len(fired), 7)

    def test_verify_ccusage_unavailable_after_fire_assumes_ok(self):
        # fire succeeds, but the post-fire ccusage check errors -> assume ok, no re-fire
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []
        st = {"fired": False}

        def gb(timeout=30):
            if st["fired"]:
                raise CcusageUnavailable("boom")
            return block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["fired"] = True
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)

    def test_none_after_fire_keeps_retrying_until_real_reset(self):
        # Regression for the early-fire bug: ccusage's estimate was early, so the
        # first `continue` fired BEFORE the real reset. ccusage then reports NO
        # active window (the estimate "ended" but the paused session makes no
        # activity). The loop must KEEP firing until the real reset produces a new
        # window — not treat that first None as success and give up.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []
        st = {"fires": 0}

        def gb(timeout=30):
            if st["fires"] == 0:
                return block(1, T0)                       # arm on the (early) estimate
            if st["fires"] >= 3:
                return block(2, T0 + timedelta(hours=5))  # real reset finally rolled
            return None                                   # fired early; nothing active yet

        def perform(c, dry_run=False):
            st["fires"] += 1
            fired.append(fc.now())
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        # did NOT bail on the first None: re-fired until the window actually rolled
        self.assertEqual(len(fired), 3)

    def test_none_forever_gives_up_after_retry_cap(self):
        # if no window ever appears, the retries are still bounded by retry_cap
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []
        st = {"fired": False}

        def gb(timeout=30):
            return None if st["fired"] else block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            st["fired"] = True
            return ["s"]

        watch.run(cfg(retry_cap=4), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1 + 4)  # initial fire + retry_cap re-fires, then stop

    def test_early_fire_gets_a_second_attempt_at_the_real_reset(self):
        """Regression for the 2026-08-05 coverage gap.

        A -80m "Fire at" correction fired at 20:41 for a window resetting at 22:00.
        The retry budget (90s + 30x120s = 61m) ran out at 21:44, still 16 minutes
        before the reset it was waiting for, and the window was then written off as
        handled — so nothing fired at 22:00 either and the quota sat idle for hours.
        The corrected time missing must leave the real reset still armed.
        """
        T0 = utc(2026, 6, 14, 10)  # window reset
        early = timedelta(minutes=-80)
        fc = FakeClock(T0 - timedelta(hours=2))
        fired = []
        st = {"rolled": False}

        def gb(timeout=30):
            return block(1, T0 + timedelta(hours=5)) if st["rolled"] else block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            if fc.now() >= T0:  # only a fire at/after the real reset can take
                st["rolled"] = True
            return ["s"]

        watch.run(cfg(reset_offset=int(early.total_seconds()), retry_cap=2),
                  clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: fc.now() > T0 + timedelta(hours=2), use_lock=False)
        self.assertTrue(fired, "never fired at all")
        self.assertLess(fired[0], T0, "the corrected (early) time should be tried first")
        self.assertTrue(any(f >= T0 for f in fired),
                        "the real reset was never attempted after the early fire missed")

    def test_gave_up_message_names_an_early_fire_instead_of_blaming_quota(self):
        # Saying "quota coverage has lapsed" about a window with an hour left to run
        # is simply wrong, and it hides the actual fault (the fire time).
        T0 = utc(2026, 6, 14, 10)
        records = []

        class _Log:
            def info(self, msg, *a):
                records.append(("info", msg % a if a else msg))

            def warning(self, msg, *a):
                records.append(("warning", msg % a if a else msg))

        watch._log_give_up(cfg(), block(1, T0), T0 - timedelta(minutes=16), _Log())
        text = records[-1][1]
        self.assertIn("before the window was due to roll", text)
        self.assertNotIn("quota coverage has lapsed", text)

        records.clear()
        watch._log_give_up(cfg(), block(1, T0), T0 + timedelta(minutes=5), _Log())
        self.assertIn("quota coverage has lapsed", records[-1][1])

    def test_a_resumed_session_ends_verification_without_waiting_for_ccusage(self):
        # The core fix: ccusage cannot show a rolled window when the resume lands
        # inside its floored five-hour bucket, so it kept reporting the old block
        # while the sessions were working. The transcript signal answers directly.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []

        def gb(timeout=30):
            return block(1, T0)  # ccusage never rolls — the whole point

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        def snapshot():
            return action_mod.Snapshot(known=True, ready=0, waiting=0, idle=2,
                                       detail="2 not limited")

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  snapshot=snapshot, stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)  # no re-fire storm

    def test_still_limited_re_arms_on_the_stated_reset_instead_of_retrying(self):
        """Re-firing at a session Claude is still refusing is pure noise. But the
        re-arm has to actually HAPPEN: by this point ccusage reports no active
        window (its estimate ended while the paused session made no activity) and an
        idle poll never fires in resume mode, so a dropped re-arm leaves the session
        parked indefinitely. Assert both halves: no retry storm, AND a fire at the
        session's own stated reset.
        """
        T0 = utc(2026, 6, 14, 6)
        ready_at = T0 + timedelta(minutes=40)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []
        st = {"limited": True}

        def gb(timeout=30):
            # after the estimate passes, ccusage sees nothing active — the paused
            # session generates no usage, so there is no window to report
            return block(1, T0) if fc.now() < T0 else None

        def perform(c, dry_run=False):
            fired.append(fc.now())
            if fc.now() >= ready_at:
                st["limited"] = False
            return ["s"]

        def snapshot():
            if st["limited"]:
                return action_mod.Snapshot(known=True, ready=0, waiting=1, idle=0,
                                           soonest=ready_at, detail="1 waiting")
            return action_mod.Snapshot(known=True, idle=1, detail="1 not limited")

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  snapshot=snapshot, stop=lambda: fc.now() > ready_at + timedelta(hours=1),
                  use_lock=False)
        self.assertEqual(len(fired), 2, "expected one fire, then one re-arm — got %s" % (fired,))
        self.assertEqual(fired[1], ready_at)  # exactly the session's stated reset

    def test_a_model_cap_does_not_make_a_successful_resume_look_failed(self):
        """Two sessions, one session-capped and one on an Opus cap until much later.

        The fire resumes the session-capped one, which is all this fire could ever do
        — no `continue` clears a model cap. While Snapshot counted the cap as a
        session it was waiting on, `blocked` never reached 0, so the verify read the
        successful resume as a failure and re-armed on the cap's reset: a wake-up for
        a session it cannot help, and the real resume never confirmed.

        Drives the REAL action.snapshot over mocked session states rather than a
        hand-built Snapshot — the bucket arithmetic is the thing under test, and a
        fake carrying `capped=1, soonest=None` would pass whatever the code did.
        """
        T0 = utc(2026, 6, 14, 6)
        cap_reset = T0 + timedelta(hours=4)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []
        cfg_obj = cfg()

        def gb(timeout=30):
            return block(1, T0)  # ccusage never rolls; the transcripts decide

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        # after the fire: the session cap is gone, the model cap is still sitting there
        states = [("opus", limits_mod.LimitState(known=True, limited=True, kind="model",
                                                 reset_at=cap_reset)),
                  ("web", limits_mod.NOT_LIMITED)]

        with mock.patch("claude_continue.action._keyed_states",
                        return_value=[(label, label, st) for label, st in states]):
            watch.run(cfg_obj, clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                      snapshot=lambda: action_mod.snapshot(cfg_obj, fc.now()),
                      stop=lambda: fc.now() > cap_reset + timedelta(hours=1),
                      use_lock=False)
        # one fire, and nothing at cap_reset: the resume confirmed on the spot
        self.assertEqual(len(fired), 1, "expected one fire, got %s" % (fired,))
        self.assertNotIn(cap_reset, fired)

    def test_a_past_rearm_time_is_ignored_rather_than_spun_on(self):
        # A stale/past reset must not make the loop fire in a tight circle.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []

        def gb(timeout=30):
            return block(1, T0)

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        def snapshot():
            return action_mod.Snapshot(known=True, ready=0, waiting=1, idle=0,
                                       soonest=T0 - timedelta(hours=9), detail="stale")

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  snapshot=snapshot, stop=lambda: fc.now() > T0 + timedelta(hours=3),
                  use_lock=False)
        self.assertEqual(len(fired), 1)

    def test_a_late_correction_does_not_earn_an_extra_immediate_fire(self):
        # The uncorrected-reset second chance exists for a correction that fired
        # EARLY. With a positive offset the uncorrected reset is already in the past,
        # so firing it would just be another `continue` carrying no new information.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []

        def gb(timeout=30):
            return block(1, T0)  # never rolls

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        watch.run(cfg(reset_offset=3600, retry_cap=2), clock=fc.now, sleep=fc.sleep,
                  get_block=gb, perform=perform,
                  stop=lambda: fc.now() > T0 + timedelta(hours=4), use_lock=False)
        self.assertEqual(len(fired), 3)  # initial + 2 bounded retries, then dedupe
        self.assertTrue(all(f >= T0 + timedelta(hours=1) for f in fired))

    def test_transcript_verification_is_not_tied_to_the_limit_gate(self):
        """Opting out of the gate must not opt you back into the re-fire storm.

        The gate decides WHO gets typed into; verification decides whether the fire
        took. ccusage is the broken signal either way, so `--no-require-limit` has
        to keep the transcript check — otherwise those users still get 30 `continue`s
        into sessions that are working fine.
        """
        self.assertIsNotNone(self._snapshot_used(require_limit=True),
                             "gate on: transcript verification missing")
        self.assertIsNotNone(self._snapshot_used(require_limit=False),
                             "gate off must still verify against transcripts, not ccusage")

    def _snapshot_used(self, *, require_limit):
        """The snapshot port run() handed its verifier, or None if it built none.

        `perform` is deliberately NOT injected: run() only builds the default
        snapshot alongside the default performer, so injecting one would hide the
        very wiring under test.
        """
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        captured = {}
        orig = watch._verify_and_retry

        def spy(cfg_, block_, **kw):
            captured["snapshot"] = kw.get("snapshot")
            return orig(cfg_, block_, **kw)

        with mock.patch.object(watch, "_verify_and_retry", spy), \
             mock.patch.object(watch.action_mod, "perform", return_value=["s"]), \
             mock.patch.object(watch.action_mod, "snapshot",
                               return_value=action_mod.Snapshot(known=True, idle=1)):
            watch.run(cfg(require_limit=require_limit), clock=fc.now, sleep=fc.sleep,
                      get_block=lambda t: block(1, T0), stop=lambda: False,
                      use_lock=False, max_fires=1)
        return captured.get("snapshot")

    def test_unknown_snapshot_falls_back_to_the_ccusage_check(self):
        # No readable transcript must not disable verification entirely.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        fired = []

        def gb(timeout=30):
            return block(1, T0)  # never rolls

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        watch.run(cfg(retry_cap=3), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  snapshot=lambda: action_mod.Snapshot(known=False), stop=lambda: False,
                  use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1 + 3)  # initial + retry_cap re-fires

    def test_a_gated_attempt_leaves_the_window_armed(self):
        # The gate declining is not the same as having fired: the window must stay
        # available so the next check can act on it once a session is actually ready.
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        calls = {"n": 0}

        def gb(timeout=30):
            return block(1, T0)

        def perform(c, dry_run=False):
            calls["n"] += 1
            if calls["n"] == 1:
                raise action_mod.NothingToResume("1 not limited")
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  snapshot=lambda: action_mod.Snapshot(known=True, idle=1),
                  stop=lambda: False, use_lock=False, max_fires=2)
        self.assertEqual(calls["n"], 2)  # retried the same window after the gate closed

    def test_gate_sleeps_until_the_sessions_stated_reset(self):
        T0 = utc(2026, 6, 14, 6)
        ready_at = T0 + timedelta(minutes=45)
        fc = FakeClock(T0 - timedelta(minutes=1))
        attempts = []

        def gb(timeout=30):
            return block(1, T0)

        def perform(c, dry_run=False):
            attempts.append(fc.now())
            raise action_mod.NothingToResume("1 waiting", retry_at=ready_at)

        watch.run(cfg(poll_interval=6000), clock=fc.now, sleep=fc.sleep, get_block=gb,
                  perform=perform, stop=lambda: False, use_lock=False, max_fires=2)
        # second attempt happens at the session's own reset, not a poll interval later
        self.assertEqual(attempts[1], ready_at)

    def test_fire_failure_does_not_crash_daemon(self):
        # perform raising must NOT propagate out of run(); the loop just re-arms
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))

        def gb(timeout=30):
            return block(1, T0)

        def perform(c, dry_run=False):
            raise RuntimeError("iTerm2 not running")

        # should complete normally (max_fires reached after the failed fire), no exception
        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)

    def test_loop_retries_window_after_a_failed_fire(self):
        # a transient failure must NOT mark the window handled; the next cycle
        # retries the SAME window and succeeds
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0 - timedelta(minutes=1))
        st = {"n": 0, "rolled": False}

        def gb(timeout=30):
            return block(2, T0 + timedelta(hours=5)) if st["rolled"] else block(1, T0)

        def perform(c, dry_run=False):
            st["n"] += 1
            if st["n"] == 1:
                raise RuntimeError("iTerm2 not running")  # first fire fails
            st["rolled"] = True  # second fire succeeds and rolls the window
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=2)
        self.assertEqual(st["n"], 2)  # retried after the failure and then succeeded

    def test_ccusage_unavailable_falls_to_poll(self):
        from claude_continue.ccusage import CcusageUnavailable
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        st = {"n": 0}
        fired = []

        def gb(timeout=30):
            st["n"] += 1
            if st["n"] <= 2:
                raise CcusageUnavailable("boom")
            return block(1, T0 + timedelta(hours=5)) if st["n"] == 3 else block(2, T0 + timedelta(hours=10))

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        watch.run(cfg(), clock=fc.now, sleep=fc.sleep, get_block=gb, perform=perform,
                  stop=lambda: False, use_lock=False, max_fires=1)
        self.assertEqual(len(fired), 1)

class TestNoWindowButSessionsParked(unittest.TestCase):
    """ccusage floors its estimate to the hour, so it reports no window in the gap
    between that estimate and the real reset. A watch (re)started there used to poll
    forever while the sessions sat parked."""

    def _run(self, snap_fn, *, max_fires=None, stops_after=None, platform="windows",
             fail=False, logger=None, **cfgkw):
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        fired = []
        sleeps = {"n": 0}

        def perform(c, dry_run=False):
            fired.append(fc.now())
            if fail:
                raise RuntimeError("the console refused")
            return ["s"]

        def stop():
            sleeps["n"] += 1
            return stops_after is not None and sleeps["n"] > stops_after

        cfgkw = dict(dict(keystroke_all=True, require_limit=True), **cfgkw)
        with mock.patch("claude_continue.osenv.detect", return_value=platform):
            watch.run(cfg(**cfgkw), clock=fc.now, sleep=fc.sleep, get_block=lambda t: None,
                      perform=perform, snapshot=lambda: snap_fn(fc.now()), stop=stop,
                      use_lock=False, max_fires=max_fires,
                      **({"logger": logger} if logger is not None else {}))
        return T0, fired

    def test_never_with_the_limit_gate_off(self):
        # Off, nothing checks the sessions it types into: every one gets the text.
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              stops_after=200, require_limit=False)
        self.assertEqual(fired, [])

    def test_never_on_a_path_that_types_into_every_matching_session(self):
        # iTerm2, tmux and SendKeys gate on "any recent transcript is resumable" — a
        # session the user closed counts — and then type into every idle session.
        for kw in (dict(keystroke_all=False), dict(tmux=True), dict(exec_cmd="claude -p go")):
            T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                                  stops_after=200, **kw)
            self.assertEqual(fired, [], kw)
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              stops_after=200, platform="macos")
        self.assertEqual(fired, [])

    def test_failed_attempts_count_toward_the_cap(self):
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              stops_after=400, retry_cap=3, retry_interval=120, fail=True)
        self.assertEqual(len(fired), 3)

    def test_the_count_starts_again_once_nothing_is_parked(self):
        # One session parks, is tried to the cap, then resumes by hand; a later one
        # parking in the same idle stretch still gets its own attempts.
        T0 = utc(2026, 6, 14, 6)

        def snap(now):
            mins = (now - T0).total_seconds() / 60
            parked = mins < 30 or mins >= 60
            return action_mod.Snapshot(known=True, ready=1 if parked else 0)

        T0, fired = self._run(snap, stops_after=600, retry_cap=2, retry_interval=120)
        early = [f for f in fired if f < T0 + timedelta(minutes=30)]
        late = [f for f in fired if f >= T0 + timedelta(minutes=60)]
        self.assertEqual((len(early), len(late)), (2, 2))

    def test_an_unreadable_transcript_does_not_start_the_count_again(self):
        # The parked session's transcript flickers unreadable while another reads
        # idle: that is not "nothing parked", or every flicker buys a new set of sends.
        calls = {"n": 0}

        def snap(now):
            calls["n"] += 1
            if calls["n"] % 2 == 0:
                return action_mod.Snapshot(known=True, ready=0, idle=2, unknown=1,
                                           unknown_keys=frozenset({"a"}))
            return action_mod.Snapshot(known=True, ready=1, idle=1,
                                       ready_keys=frozenset({"a"}))

        T0, fired = self._run(snap, stops_after=900, retry_cap=2, retry_interval=120,
                              poll_interval=600)
        self.assertEqual(len(fired), 2)

    def test_a_session_unreadable_all_along_does_not_hold_the_count(self):
        # A blank Claude tab (no transcript yet) stays unreadable throughout: the
        # count must still start again once the parked session is resumed by hand.
        T0 = utc(2026, 6, 14, 6)

        def snap(now):
            mins = (now - T0).total_seconds() / 60
            parked = mins < 30 or mins >= 60
            return action_mod.Snapshot(known=True, ready=1 if parked else 0, unknown=1,
                                       ready_keys=frozenset({"a"} if parked else ()),
                                       unknown_keys=frozenset({"blank"}))

        T0, fired = self._run(snap, stops_after=600, retry_cap=2, retry_interval=120)
        late = [f for f in fired if f >= T0 + timedelta(minutes=60)]
        self.assertEqual(len(late), 2)

    def test_a_parked_session_gone_unreadable_does_not_start_the_count_again(self):
        # A is tried to the cap while B can't be read; then A can't be read and B
        # reads idle. The NUMBER unreadable is the same, but A may still be parked.
        calls = {"n": 0}

        def snap(now):
            calls["n"] += 1
            if calls["n"] % 2 == 0:
                return action_mod.Snapshot(known=True, ready=0, idle=2, unknown=1,
                                           unknown_keys=frozenset({"a"}))
            return action_mod.Snapshot(known=True, ready=1, idle=1, unknown=1,
                                       ready_keys=frozenset({"a"}),
                                       unknown_keys=frozenset({"b"}))

        T0, fired = self._run(snap, stops_after=900, retry_cap=2, retry_interval=120,
                              poll_interval=600)
        self.assertEqual(len(fired), 2)

    def test_a_session_parked_before_another_is_not_forgotten(self):
        # A is tried to the cap, then can't be read while B parks; B is resumed by
        # hand with A still unreadable. A may still be parked: no new count.
        seq = [
            dict(ready=1, ready_keys={"a"}),
            dict(ready=1, unknown=1, ready_keys={"b"}, unknown_keys={"a"}),
            dict(ready=0, unknown=1, unknown_keys={"a"}),
            dict(ready=1, ready_keys={"a"}),
        ]
        calls = {"n": 0}

        def snap(now):
            step = seq[min(calls["n"] // 3, 3)]
            calls["n"] += 1
            kw = dict(step)
            kw["ready_keys"] = frozenset(kw.get("ready_keys", ()))
            kw["unknown_keys"] = frozenset(kw.get("unknown_keys", ()))
            return action_mod.Snapshot(known=True, **kw)

        T0, fired = self._run(snap, stops_after=900, retry_cap=2, retry_interval=120,
                              poll_interval=600)
        self.assertEqual(len(fired), 2)

    def test_sessions_each_read_as_not_parked_start_the_count_again(self):
        # A tried to the cap; B parks while A can't be read; B is read idle (A still
        # unreadable); then A is read idle while B can't be read. Each one seen
        # parked has been read as not parked, so a later park gets its attempts.
        seq = [
            dict(ready=1, ready_keys={"a"}),
            dict(ready=1, unknown=1, ready_keys={"b"}, unknown_keys={"a"}),
            dict(ready=0, unknown=1, unknown_keys={"a"}),
            dict(ready=0, unknown=1, unknown_keys={"b"}),
            dict(ready=1, ready_keys={"c"}),
        ]
        calls = {"n": 0}

        def snap(now):
            step = seq[min(calls["n"] // 3, 4)]
            calls["n"] += 1
            kw = dict(step)
            kw["ready_keys"] = frozenset(kw.get("ready_keys", ()))
            kw["unknown_keys"] = frozenset(kw.get("unknown_keys", ()))
            return action_mod.Snapshot(known=True, **kw)

        T0, fired = self._run(snap, stops_after=1500, retry_cap=2, retry_interval=120,
                              poll_interval=600)
        self.assertGreater(len(fired), 2)

    def test_the_give_up_is_logged_once(self):
        logger = mock.Mock()
        self._run(lambda now: action_mod.Snapshot(known=True, ready=1,
                                                  ready_keys=frozenset({"a"})),
                  stops_after=600, retry_cap=2, retry_interval=120, logger=logger)
        told = [c for c in logger.warning.call_args_list if "still parked" in str(c)]
        self.assertEqual(len(told), 1)

    def test_a_parked_session_is_resumed_without_a_window(self):
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              max_fires=1, stops_after=200)
        self.assertEqual(fired, [T0])

    def test_waiting_sessions_arm_on_their_own_reset(self):
        reset = utc(2026, 6, 14, 7, 30)
        T0, fired = self._run(
            lambda now: (action_mod.Snapshot(known=True, waiting=1, soonest=reset)
                         if now < reset else action_mod.Snapshot(known=True, ready=1)),
            max_fires=1, stops_after=200)
        self.assertEqual(fired, [reset])

    def test_unreadable_transcripts_keep_the_old_polling(self):
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=False), stops_after=50)
        self.assertEqual(fired, [])

    def test_a_continue_that_never_lands_is_tried_retry_cap_times_then_left(self):
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              stops_after=400, retry_cap=3, retry_interval=120)
        self.assertEqual(len(fired), 3)
        gaps = [(b - a).total_seconds() for a, b in zip(fired, fired[1:])]
        self.assertTrue(all(g >= 120 for g in gaps), gaps)  # never back to back



class TestAFireTimeTypedBeforeAnyWindow(unittest.TestCase):
    """The GUI's "Fire at" typed with no estimate: the loop measures it against the
    first window it sees, and keeps that correction for later windows."""

    def test_the_first_window_turns_the_time_into_the_offset(self):
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        reset = utc(2026, 6, 14, 8)
        local = (reset + timedelta(minutes=25)).astimezone()
        blk = block(1, reset)
        fired = []

        def perform(c, dry_run=False):
            fired.append((fc.now(), c.reset_offset))
            return ["s"]

        watch.run(cfg(buffer=0), clock=fc.now, sleep=fc.sleep, get_block=lambda t: blk,
                  perform=perform, snapshot=lambda: action_mod.Snapshot(known=False),
                  stop=lambda: len(fired) >= 1, use_lock=False, max_fires=1,
                  fire_clock=(local.hour, local.minute))
        self.assertEqual(fired[0], (reset + timedelta(minutes=25), 25 * 60))

    def _first_fire(self, typed_local, reset, T0):
        fc = FakeClock(T0)
        blk = block(1, reset)
        fired = []

        def perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        watch.run(cfg(buffer=0), clock=fc.now, sleep=fc.sleep, get_block=lambda t: blk,
                  perform=perform, snapshot=lambda: action_mod.Snapshot(known=False),
                  stop=lambda: len(fired) >= 1, use_lock=False, max_fires=1,
                  fire_clock=(typed_local.hour, typed_local.minute))
        return fired[0]

    def test_a_far_typed_time_falls_back_to_the_estimate_not_an_old_correction(self):
        # A -4 h correction from before, and a typed time too far to settle: firing
        # at reset-4h would be in the past, at once. Nor before the time typed
        # (tomorrow's 05:00): a typed time is a promise not to continue before it.
        T0, reset = utc(2026, 6, 14, 6), utc(2026, 6, 14, 8)
        fc = FakeClock(T0)
        fired = []
        typed = (T0 - timedelta(hours=1)).astimezone()
        watch.run(cfg(buffer=0, reset_offset=-4 * 3600), clock=fc.now, sleep=fc.sleep,
                  get_block=lambda t: block(1, reset),
                  perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                  snapshot=lambda: action_mod.Snapshot(known=False),
                  stop=lambda: len(fired) >= 1, use_lock=False, max_fires=1,
                  fire_clock=(typed.hour, typed.minute))
        self.assertEqual(fired, [T0 + timedelta(hours=23)])

    def test_a_time_typed_for_tomorrow_never_fires_at_once(self):
        # At 06:00, 05:00 typed (for tomorrow) and a window resetting at 08:00: today's
        # 05:00, nearest the estimate, is past and fired at once. Tomorrow's is no
        # correction of this window (over 5 h); it was then dropped for the estimate,
        # 21 h before the time typed. It is waited for.
        T0, reset = utc(2026, 6, 14, 6), utc(2026, 6, 14, 8)
        typed = (T0 - timedelta(hours=1)).astimezone()
        self.assertEqual(self._first_fire(typed, reset, T0), T0 + timedelta(hours=23))

    def test_a_far_typed_time_later_than_the_window_is_waited_for(self):
        # 07:00 typed at 20:00 with no window; at 20:45 a window resetting at 01:00
        # appears. Settling gives nothing (6 h), and the loop continued at 01:00.
        T0, reset = utc(2026, 6, 14, 20), utc(2026, 6, 15, 1)
        typed_at = utc(2026, 6, 15, 7)
        local = typed_at.astimezone()
        plan = watch._next_plan(cfg(buffer=0), T0, lambda t: block(1, reset), mock.Mock(),
                                fire_clock=(local.hour, local.minute), fire_at=typed_at)
        self.assertEqual((plan.kind, plan.target, plan.settled_offset),
                         ("fire", typed_at, None))
        # the buffer follows it, as it follows a typed time that settles
        plan = watch._next_plan(cfg(buffer=90), T0, lambda t: block(1, reset), mock.Mock(),
                                fire_clock=(local.hour, local.minute), fire_at=typed_at)
        self.assertEqual(plan.target, typed_at + timedelta(seconds=90))
        # a typed time earlier than the window doesn't hold it back
        early = utc(2026, 6, 14, 19, 30)
        local = early.astimezone()
        plan = watch._next_plan(cfg(buffer=0), T0 - timedelta(hours=1),
                                lambda t: block(1, reset), mock.Mock(),
                                fire_clock=(local.hour, local.minute), fire_at=early)
        self.assertEqual(plan.target, reset)

    def test_the_instant_the_window_handed_over_is_the_one_settled(self):
        # On the night the clocks go back, 02:30 comes twice; re-deriving it from
        # HH:MM picked the one nearest the reset, an hour after the instant the
        # window kept and showed. The handed-over instant wins when it fits.
        T0, reset = utc(2026, 6, 14, 6), utc(2026, 6, 14, 8)
        fire_at = reset - timedelta(minutes=40)
        other = 3600  # what a re-derivation from HH:MM would give on such a night
        with mock.patch.object(watch.schedule, "settle_typed_time", return_value=other):
            plan = watch._next_plan(cfg(buffer=0), T0, lambda t: block(1, reset),
                                    mock.Mock(), fire_clock=(1, 2), fire_at=fire_at)
            self.assertEqual(plan.settled_offset, -40 * 60)
            # without it, as before
            plan = watch._next_plan(cfg(buffer=0), T0, lambda t: block(1, reset),
                                    mock.Mock(), fire_clock=(1, 2))
            self.assertEqual(plan.settled_offset, other)
            # no correction of this window (over 5 h from it), or already past: as before
            for at in (reset + timedelta(hours=6), T0 - timedelta(minutes=1), T0):
                plan = watch._next_plan(cfg(buffer=0), T0, lambda t: block(1, reset),
                                        mock.Mock(), fire_clock=(1, 2), fire_at=at)
                self.assertEqual(plan.settled_offset, other, at)

    def test_run_hands_the_kept_instant_to_the_plan(self):
        # run() must pass the instant on: outside a clocks-change night both ways
        # agree, so only a differing re-derivation shows it is used.
        T0, reset = utc(2026, 6, 14, 6), utc(2026, 6, 14, 8)
        fire_at = reset - timedelta(minutes=40)
        logger, fc, fired = mock.Mock(), FakeClock(T0), []
        with mock.patch.object(watch.schedule, "settle_typed_time", return_value=3600):
            watch.run(cfg(buffer=0), logger=logger, clock=fc.now, sleep=fc.sleep,
                      get_block=lambda t: block(1, reset),
                      perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                      snapshot=lambda: action_mod.Snapshot(known=False),
                      stop=lambda: len(fired) >= 1, use_lock=False, max_fires=1,
                      fire_clock=(1, 2), fire_at=fire_at)
        self.assertEqual(fired, [fire_at])

    def test_the_settled_correction_is_reported_for_the_window(self):
        T0, reset = utc(2026, 6, 14, 6), utc(2026, 6, 14, 8)
        logger = mock.Mock()
        fc = FakeClock(T0)
        fired = []
        local = (reset + timedelta(minutes=25)).astimezone()
        watch.run(cfg(buffer=0), logger=logger, clock=fc.now, sleep=fc.sleep,
                  get_block=lambda t: block(1, reset),
                  perform=lambda c, dry_run=False: fired.append(1) or ["s"],
                  snapshot=lambda: action_mod.Snapshot(known=False),
                  stop=lambda: len(fired) >= 1, use_lock=False, max_fires=1,
                  fire_clock=(local.hour, local.minute))
        settled = [c.kwargs.get("extra", {}).get("cc_settled_offset")
                   for c in logger.info.call_args_list]
        self.assertIn(25 * 60, settled)

def _raise_if(fail):
    if fail:
        raise RuntimeError("the console refused")
    return True


class TestATypedTimeWithSessionsParked(unittest.TestCase):
    """A time typed before any window, with the sessions parked: it holds them until
    then, and only once. (Its own class, beside the parked-session tests above, so
    it builds on their setup without changing it.)"""

    def _run(self, snap_fn, *, max_fires=None, stops_after=None, platform="windows",
             fail=False, fire_clock=None, **cfgkw):
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        fired = []
        sleeps = {"n": 0}

        def perform(c, dry_run=False):
            fired.append(fc.now())
            if fail:
                raise RuntimeError("the console refused")
            return ["s"]

        def stop():
            sleeps["n"] += 1
            return stops_after is not None and sleeps["n"] > stops_after

        cfgkw = dict(dict(keystroke_all=True, require_limit=True), **cfgkw)
        with mock.patch("claude_continue.osenv.detect", return_value=platform):
            watch.run(cfg(**cfgkw), clock=fc.now, sleep=fc.sleep, get_block=lambda t: None,
                      perform=perform, snapshot=lambda: snap_fn(fc.now()), stop=stop,
                      use_lock=False, max_fires=max_fires, fire_clock=fire_clock)
        return T0, fired


    def test_a_typed_time_holds_a_parked_session_until_then(self):
        # "Wait until 08:00, then continue" pressed at 06:00 with no window: the
        # parked session is continued at 08:00, not at once.
        at = (utc(2026, 6, 14, 8)).astimezone()
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              max_fires=1, stops_after=400,
                              fire_clock=(at.hour, at.minute))
        self.assertEqual(fired, [utc(2026, 6, 14, 8)])

    def test_a_retry_after_the_typed_time_is_not_put_off_a_day(self):
        at = (utc(2026, 6, 14, 8)).astimezone()
        T0, fired = self._run(lambda now: action_mod.Snapshot(known=True, ready=1),
                              stops_after=400, retry_cap=2, retry_interval=120, fail=True,
                              fire_clock=(at.hour, at.minute))
        self.assertEqual(len(fired), 2)
        self.assertLess(fired[1] - fired[0], timedelta(hours=1))

    def test_a_typed_time_used_by_the_sessions_is_not_warned_about_later(self):
        # 08:00 typed at 06:00, parked sessions continued at 08:00, then a window: the
        # typed time did its job, and isn't measured against that window.
        at = (utc(2026, 6, 14, 8)).astimezone()
        T0 = utc(2026, 6, 14, 6)
        fc = FakeClock(T0)
        logger = mock.Mock()
        fired = []

        def get_block(t):
            return block(1, utc(2026, 6, 14, 12)) if fired else None

        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True), logger=logger,
                      clock=fc.now, sleep=fc.sleep, get_block=get_block,
                      perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                      snapshot=lambda: action_mod.Snapshot(known=True, ready=0 if fired else 1),
                      stop=lambda: fc.now() > utc(2026, 6, 14, 9), use_lock=False,
                      fire_clock=(at.hour, at.minute))
        self.assertEqual(fired[:1], [utc(2026, 6, 14, 8)])
        warned = " ".join(str(c.args[0]) for c in logger.warning.call_args_list)
        self.assertNotIn("more than 5 h", warned)

    def _typed_then_window(self, *, reset_offset=0, stop_at, sends=("s",), fail=False):
        # 08:00 typed at 06:00, sessions parked, a window (reset 12:00) once they are
        # continued. Returns the fires and the settled corrections reported.
        at = (utc(2026, 6, 14, 8)).astimezone()
        fc = FakeClock(utc(2026, 6, 14, 6))
        logger = mock.Mock()
        fired = []

        def get_block(t):
            return block(1, utc(2026, 6, 14, 12)) if fired else None

        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True, buffer=0,
                          reset_offset=reset_offset), logger=logger,
                      clock=fc.now, sleep=fc.sleep, get_block=get_block,
                      perform=lambda c, dry_run=False: (fired.append(fc.now()), _raise_if(fail))
                      and list(sends),
                      # parked until 08:30 (the typed time continues it), and again at
                      # 12:00 until that window's continue
                      snapshot=lambda: action_mod.Snapshot(
                          known=True, ready=1 if fc.now() < utc(2026, 6, 14, 8, 30)
                          or (fc.now() >= utc(2026, 6, 14, 12) and len(fired) < 2) else 0),
                      stop=lambda: fc.now() >= stop_at, use_lock=False,
                      fire_clock=(at.hour, at.minute))
        settled = [c.kwargs["extra"]["cc_settled_offset"] for c in logger.info.call_args_list
                   if "cc_settled_offset" in (c.kwargs.get("extra") or {})]
        return fired, settled

    def test_after_the_typed_time_the_next_window_uses_the_estimate_itself(self):
        # A -4 h correction from before must not come back for the 12:00 window: it
        # would fire at 08:00 again, hours early.
        fired, settled = self._typed_then_window(reset_offset=-4 * 3600,
                                                 stop_at=utc(2026, 6, 14, 12, 10))
        self.assertEqual(fired, [utc(2026, 6, 14, 8), utc(2026, 6, 14, 12)])
        self.assertEqual(settled, [0])

    def test_a_typed_time_is_used_once_reached_whatever_the_send_does(self):
        # Sent to nobody, or failed (or gated, below): kept, the typed 08:00 was read as 08:00 tomorrow —
        # a retry held a day, or the next morning's window corrected to it.
        for kw in (dict(sends=()), dict(fail=True)):  # gated: a test below
            fired, settled = self._typed_then_window(stop_at=utc(2026, 6, 14, 8, 1), **kw)
            self.assertEqual((fired[:1], settled), ([utc(2026, 6, 14, 8)], [0]), kw)

    def _watch(self, *, get_block, snapshot, stop_at, perform=None, reset_offset=0):
        at = (utc(2026, 6, 14, 8)).astimezone()
        fc = FakeClock(utc(2026, 6, 14, 6))
        logger = mock.Mock()
        fired = []

        def default_perform(c, dry_run=False):
            fired.append(fc.now())
            return ["s"]

        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True, buffer=0,
                          reset_offset=reset_offset), logger=logger,
                      clock=fc.now, sleep=fc.sleep, get_block=lambda t: get_block(fc.now()),
                      perform=perform(fc, fired) if perform else default_perform,
                      snapshot=lambda: snapshot(fc.now(), fired),
                      stop=lambda: fc.now() >= stop_at, use_lock=False,
                      fire_clock=(at.hour, at.minute))
        settled = [(c.kwargs["extra"]["cc_settled_offset"]) for c in logger.info.call_args_list
                   if "cc_settled_offset" in (c.kwargs.get("extra") or {})]
        return fired, settled

    def test_a_typed_time_passed_while_polling_is_not_tomorrows_correction(self):
        # 08:00 typed at 06:00, nothing parked, no window until 05:00 the next day
        # (reset 10:00): 08:00 was settled as -2 h against it and fired early.
        def get_block(now):
            return block(1, utc(2026, 6, 15, 10)) if now >= utc(2026, 6, 15, 5) else None

        fired, settled = self._watch(
            get_block=get_block, snapshot=lambda now, f: action_mod.Snapshot(known=True),
            stop_at=utc(2026, 6, 15, 10, 5), reset_offset=-3600)
        self.assertEqual((fired[:1], settled), ([utc(2026, 6, 15, 10)], [0]))

    def test_a_wait_past_the_typed_time_uses_it_on_the_way(self):
        # 08:00 typed; the sessions say their limit resets at 10:00. Stopped at 09:00:
        # 08:00 has come and gone, and the window must hear so, or a restart reads
        # it as 08:00 tomorrow and holds the 10:00 continue for a day.
        def snapshot(now, f):
            return action_mod.Snapshot(known=True, waiting=1, soonest=utc(2026, 6, 14, 10))

        fired, settled = self._watch(get_block=lambda now: None, snapshot=snapshot,
                                     stop_at=utc(2026, 6, 14, 9))
        self.assertEqual((fired, settled), ([], [0]))

    def test_a_gated_attempt_at_the_typed_time_uses_it_and_retries_as_told(self):
        def perform(fc, fired):
            def go(c, dry_run=False):
                fired.append(fc.now())
                if len(fired) == 1:
                    raise action_mod.NothingToResume("none parked",
                                                     retry_at=utc(2026, 6, 14, 8, 20))
                return ["s"]
            return go

        def snapshot(now, f):
            return action_mod.Snapshot(known=True, ready=1 if len(f) < 2 else 0)

        fired, settled = self._watch(get_block=lambda now: None, snapshot=snapshot,
                                     perform=perform, stop_at=utc(2026, 6, 14, 9))
        self.assertEqual(settled, [0])
        self.assertEqual(fired, [utc(2026, 6, 14, 8), utc(2026, 6, 14, 8, 20)])  # as told

    def test_a_poll_wait_past_the_typed_time_uses_it_on_the_way(self):
        # Polling every 5 min from 07:59:30, stopped at 08:01: 08:00 has come, and the
        # window must hear so (a restart would read it as 08:00 tomorrow).
        fc = FakeClock(utc(2026, 6, 14, 7, 59, 30))
        logger = mock.Mock()
        used_at = []
        logger.info.side_effect = lambda *a, **k: used_at.append(fc.now()) \
            if "cc_settled_offset" in (k.get("extra") or {}) else None
        at = utc(2026, 6, 14, 8).astimezone()
        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True, poll_interval=300),
                      logger=logger, clock=fc.now, sleep=fc.sleep, get_block=lambda t: None,
                      perform=lambda c, dry_run=False: ["s"],
                      snapshot=lambda: action_mod.Snapshot(known=True),
                      stop=lambda: fc.now() >= utc(2026, 6, 14, 8, 1), use_lock=False,
                      fire_clock=(at.hour, at.minute))
        settled = [c.kwargs["extra"]["cc_settled_offset"] for c in logger.info.call_args_list
                   if "cc_settled_offset" in (c.kwargs.get("extra") or {})]
        self.assertEqual(settled, [0])
        self.assertEqual(used_at, [utc(2026, 6, 14, 8)])  # at 08:00, not at the stop

    def test_the_instant_typed_is_the_floor_not_the_next_hhmm_after_start(self):
        # Typed for 08:00 today; Start's thread runs at 08:00:01. From HH:MM alone it
        # was 08:00 tomorrow, and the parked session waited a day.
        fc = FakeClock(utc(2026, 6, 14, 8, 0, 1))
        fired = []
        at = utc(2026, 6, 14, 8).astimezone()
        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True), clock=fc.now,
                      sleep=fc.sleep, get_block=lambda t: None,
                      perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                      snapshot=lambda: action_mod.Snapshot(known=True, ready=0 if fired else 1),
                      stop=lambda: fc.now() >= utc(2026, 6, 14, 8, 30), use_lock=False,
                      fire_clock=(at.hour, at.minute), fire_at=utc(2026, 6, 14, 8))
        self.assertEqual(fired, [utc(2026, 6, 14, 8, 0, 1)])

    def test_a_parked_session_waits_for_the_time_the_button_showed(self):
        # A correction in force (estimate 17:00, the user's 18:00): ccusage then saw
        # no window and a parked session was continued at once, before the time the
        # main button promised.
        fc = FakeClock(utc(2026, 6, 14, 17, 5))
        fired, logger = [], mock.Mock()
        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True), logger=logger, clock=fc.now,
                      sleep=fc.sleep, get_block=lambda t: None,
                      perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                      snapshot=lambda: action_mod.Snapshot(known=True, ready=0 if fired else 1),
                      stop=lambda: fc.now() >= utc(2026, 6, 14, 18, 30), use_lock=False,
                      not_before=utc(2026, 6, 14, 18))
        self.assertTrue(fired)
        self.assertGreaterEqual(fired[0], utc(2026, 6, 14, 18))
        # raised to the time shown, not a typed one: not marked as the user's
        armed = [c.kwargs["extra"] for c in logger.info.call_args_list
                 if "cc_fire_at" in (c.kwargs.get("extra") or {})]
        self.assertEqual(armed[0], {"cc_fire_at": utc(2026, 6, 14, 18), "cc_typed_fire": False})

    def test_a_window_read_earlier_than_shown_waits_for_the_time_shown(self):
        # The button showed 18:00 (estimate 17:00, the user's +1 h); the watch then
        # read a window resetting at 16:00, and with the gate off continued at
        # 17:01:30, before the time promised.
        fc = FakeClock(utc(2026, 6, 14, 15))
        fired = []
        watch.run(cfg(keystroke_all=True, reset_offset=3600), clock=fc.now, sleep=fc.sleep,
                  get_block=lambda t: block(1, utc(2026, 6, 14, 16)),
                  perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                  snapshot=lambda: action_mod.Snapshot(known=True, ready=0),
                  stop=lambda: False, use_lock=False, max_fires=1,
                  not_before=utc(2026, 6, 14, 18))
        self.assertEqual(fired, [utc(2026, 6, 14, 18, 1, 30)])  # the buffer follows it

    def test_a_window_fire_raised_to_the_time_shown_is_tried_once(self):
        # Raised before the dedupe: once tried, the window is handled, not fired
        # again at once on every pass at the (past) raised time.
        reset, shown = utc(2026, 6, 14, 16), utc(2026, 6, 14, 18)
        late = shown + timedelta(seconds=90)
        plan = watch._next_plan(cfg(reset_offset=3600), utc(2026, 6, 14, 18, 5),
                                lambda t: block(1, reset), mock.Mock(),
                                fired={"b1": {late}}, not_before=shown)
        self.assertEqual(plan.kind, "poll")
        # a window that already fires after the time shown is left as it is
        plan = watch._next_plan(cfg(reset_offset=3600), utc(2026, 6, 14, 15),
                                lambda t: block(1, utc(2026, 6, 14, 19)), mock.Mock(),
                                not_before=shown)
        self.assertEqual(plan.target, utc(2026, 6, 14, 20, 1, 30))

    def test_the_session_floor_is_the_typed_time_else_the_time_shown(self):
        typed, shown = utc(2026, 6, 14, 8), utc(2026, 6, 14, 9)
        self.assertEqual(watch.session_floor((8, 0), typed, shown), typed)
        self.assertEqual(watch.session_floor(None, typed, shown), shown)
        self.assertIsNone(watch.session_floor(None, None, None))

    def test_a_far_typed_time_is_used_up_then_fired_a_buffer_after_it(self):
        # the wait is split at the typed time (used up, settled 0 reported), then the
        # fire comes a buffer later on the same plan, not at the estimate's passed time
        T0, reset, typed_at = utc(2026, 6, 14, 20), utc(2026, 6, 15, 1), utc(2026, 6, 15, 7)
        local = typed_at.astimezone()
        fc, fired, events = FakeClock(T0), [], []
        logger = mock.Mock()
        logger.info.side_effect = lambda *a, **k: events.append(
            ("settled", (k.get("extra") or {})["cc_settled_offset"], fc.now()))\
            if "cc_settled_offset" in (k.get("extra") or {}) else None
        watch.run(cfg(buffer=90), logger=logger, clock=fc.now, sleep=fc.sleep,
                  get_block=lambda t: block(1, reset),
                  perform=lambda c, dry_run=False: fired.append(fc.now())
                  or events.append(("fired", None, fc.now())) or ["s"],
                  snapshot=lambda: action_mod.Snapshot(known=False),
                  stop=lambda: len(fired) >= 1, use_lock=False, max_fires=1,
                  fire_clock=(local.hour, local.minute), fire_at=typed_at)
        self.assertEqual(fired, [typed_at + timedelta(seconds=90)])
        self.assertEqual(events, [("settled", 0, typed_at),
                                  ("fired", None, typed_at + timedelta(seconds=90))])

    def test_the_armed_record_says_which_fires_are_the_typed_times(self):
        typed_at = utc(2026, 6, 15, 7)
        local = typed_at.astimezone()
        far = watch._next_plan(cfg(buffer=0), utc(2026, 6, 14, 20),
                               lambda t: block(1, utc(2026, 6, 15, 1)), mock.Mock(),
                               fire_clock=(local.hour, local.minute), fire_at=typed_at)
        self.assertTrue(far.typed)
        near_at = utc(2026, 6, 15, 1, 30)
        near_local = near_at.astimezone()
        near = watch._next_plan(cfg(buffer=0), utc(2026, 6, 14, 20),
                                lambda t: block(1, utc(2026, 6, 15, 1)), mock.Mock(),
                                fire_clock=(near_local.hour, near_local.minute),
                                fire_at=near_at)
        self.assertEqual((near.target, near.typed), (near_at, True))
        plain = watch._next_plan(cfg(buffer=0), utc(2026, 6, 14, 20),
                                 lambda t: block(1, utc(2026, 6, 15, 1)), mock.Mock())
        self.assertFalse(plain.typed)
        # and the record carries it
        fc, logger = FakeClock(utc(2026, 6, 14, 20)), mock.Mock()
        watch.run(cfg(buffer=0), logger=logger, clock=fc.now, sleep=fc.sleep,
                  get_block=lambda t: block(1, utc(2026, 6, 15, 1)),
                  perform=lambda c, dry_run=False: ["s"],
                  snapshot=lambda: action_mod.Snapshot(known=False),
                  stop=lambda: fc.now() >= utc(2026, 6, 15, 8), use_lock=False, max_fires=1,
                  fire_clock=(local.hour, local.minute), fire_at=typed_at)
        armed = [c.kwargs["extra"] for c in logger.info.call_args_list
                 if "cc_fire_at" in (c.kwargs.get("extra") or {})]
        self.assertEqual(armed[0], {"cc_fire_at": typed_at, "cc_typed_fire": True})

    def test_a_negative_buffer_never_continues_before_a_far_typed_time(self):
        T0, reset, typed_at = utc(2026, 6, 14, 20), utc(2026, 6, 15, 1), utc(2026, 6, 15, 7)
        local = typed_at.astimezone()
        plan = watch._next_plan(cfg(buffer=-300), T0, lambda t: block(1, reset), mock.Mock(),
                                fire_clock=(local.hour, local.minute), fire_at=typed_at)
        self.assertEqual(plan.target, typed_at)

    def test_a_sessions_fire_raised_to_the_typed_time_is_marked_as_it(self):
        # no window, a session parked: its fire is raised to the typed 07:00, and the
        # armed record must say it is the typed time's (only it labels it so)
        fc, fired, logger = FakeClock(utc(2026, 6, 14, 6)), [], mock.Mock()
        typed_at = utc(2026, 6, 14, 7)
        local = typed_at.astimezone()
        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            watch.run(cfg(keystroke_all=True, require_limit=True), logger=logger,
                      clock=fc.now, sleep=fc.sleep, get_block=lambda t: None,
                      perform=lambda c, dry_run=False: fired.append(fc.now()) or ["s"],
                      snapshot=lambda: action_mod.Snapshot(known=True, ready=0 if fired else 1),
                      stop=lambda: fc.now() >= utc(2026, 6, 14, 7, 30), use_lock=False,
                      fire_clock=(local.hour, local.minute), fire_at=typed_at)
        armed = [c.kwargs["extra"] for c in logger.info.call_args_list
                 if "cc_fire_at" in (c.kwargs.get("extra") or {})]
        self.assertEqual(fired[:1], [typed_at])
        self.assertEqual(armed[0], {"cc_fire_at": typed_at, "cc_typed_fire": True})

    def test_a_stop_before_the_typed_time_keeps_it(self):
        # Stopped at 07:00: the typed 08:00 hasn't been used, so it isn't reported as
        # settled (the window would drop it, and a restart would continue at once).
        fired, settled = self._typed_then_window(stop_at=utc(2026, 6, 14, 7))
        self.assertEqual((fired, settled), ([], []))



if __name__ == "__main__":
    unittest.main()
