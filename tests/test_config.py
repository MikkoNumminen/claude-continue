import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import _support  # noqa: F401

from claude_continue import config

from claude_continue.config import (
    DEFAULT_FILTER,
    MIN_TIMING_SECONDS,
    Config,
    clamp_timing,
    resolve,
    timing_issues,
)


class TestDefaults(unittest.TestCase):
    def test_sane_defaults(self):
        cfg = resolve(config_path=Path("/nonexistent/config.json"))
        self.assertEqual(cfg.buffer, 90)
        self.assertTrue(cfg.skip_busy)
        self.assertEqual(cfg.text, "continue")
        self.assertEqual(cfg.filter, ["claude", "✳"])
        self.assertEqual(cfg.retry_cap, 30)
        self.assertEqual(cfg.retry_interval, 120)
        self.assertEqual(cfg.reset_offset, 0)  # trust the estimate until corrected


class TestPrecedence(unittest.TestCase):
    def setUp(self):
        # isolate env
        self._saved = {k: v for k, v in os.environ.items() if k.startswith("CLAUDE_CONTINUE_")}
        for k in self._saved:
            del os.environ[k]

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("CLAUDE_CONTINUE_"):
                del os.environ[k]
        os.environ.update(self._saved)

    def _write(self, data):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        self.addCleanup(os.unlink, path)
        return Path(path)

    def test_file_over_defaults(self):
        path = self._write({"buffer": 200, "text": "go"})
        cfg = resolve(config_path=path)
        self.assertEqual(cfg.buffer, 200)
        self.assertEqual(cfg.text, "go")

    def test_env_over_file(self):
        path = self._write({"buffer": 200})
        os.environ["CLAUDE_CONTINUE_BUFFER"] = "300"
        cfg = resolve(config_path=path)
        self.assertEqual(cfg.buffer, 300)

    def test_overrides_over_env(self):
        os.environ["CLAUDE_CONTINUE_BUFFER"] = "300"
        cfg = resolve({"buffer": 400}, config_path=Path("/nonexistent"))
        self.assertEqual(cfg.buffer, 400)

    def test_none_override_ignored(self):
        os.environ["CLAUDE_CONTINUE_BUFFER"] = "300"
        cfg = resolve({"buffer": None}, config_path=Path("/nonexistent"))
        self.assertEqual(cfg.buffer, 300)

    def test_env_coercion_types(self):
        os.environ["CLAUDE_CONTINUE_SKIP_BUSY"] = "false"
        os.environ["CLAUDE_CONTINUE_RETRY_CAP"] = "3"
        os.environ["CLAUDE_CONTINUE_EVERY_HOURS"] = "5.0"
        os.environ["CLAUDE_CONTINUE_FILTER"] = "a, b ,c"
        os.environ["CLAUDE_CONTINUE_SKIP_DIRS"] = "HRManager, D:\\koodaamista\\rag"
        cfg = resolve(config_path=Path("/nonexistent"))
        self.assertIs(cfg.skip_busy, False)
        self.assertEqual(cfg.retry_cap, 3)
        self.assertEqual(cfg.every_hours, 5.0)
        self.assertEqual(cfg.filter, ["a", "b", "c"])
        self.assertEqual(cfg.skip_dirs, ["HRManager", "D:\\koodaamista\\rag"])

    def test_reset_offset_is_int_and_may_be_negative(self):
        # reset_offset is an int field (coerced from env/CLI) and is NOT floored —
        # a negative correction (estimate runs late) is valid.
        os.environ["CLAUDE_CONTINUE_RESET_OFFSET"] = "-600"
        cfg = resolve(config_path=Path("/nonexistent"))
        self.assertEqual(cfg.reset_offset, -600)
        self.assertEqual(timing_issues(cfg), [])  # not a clamped timing value

    def test_file_list_field_string_becomes_one_entry(self):
        # a hand-edited `"skip_dirs": "D:\\proj"` must act as ONE entry, not
        # char-iterate; NOT comma-split (paths may contain commas — the env var
        # is the comma-separated form).
        path = self._write({"skip_dirs": "D:\\proj,x", "filter": "claude"})
        cfg = resolve(config_path=path)
        self.assertEqual(cfg.skip_dirs, ["D:\\proj,x"])
        self.assertEqual(cfg.filter, ["claude"])

    def test_file_list_field_unusable_shape_keeps_default(self):
        # `"skip_dirs": true` fed verbatim would crash every iteration site —
        # including inside the GUI's Tk refresh callback, freezing the app.
        path = self._write({"skip_dirs": True, "filter": 5})
        cfg = resolve(config_path=path)
        self.assertEqual(cfg.skip_dirs, [])
        self.assertEqual(cfg.filter, DEFAULT_FILTER)

    def test_bad_file_falls_back_to_defaults(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            f.write("{not json")
        self.addCleanup(os.unlink, path)
        cfg = resolve(config_path=Path(path))
        self.assertEqual(cfg.buffer, 90)  # default, no crash

    def test_blank_window_cmd_restored_to_default(self):
        # a blanked window_cmd would make quota mode try to run an empty command
        cfg = resolve({"window_cmd": "   "}, config_path=Path("/nonexistent/config.json"))
        self.assertEqual(cfg.window_cmd, Config.window_cmd)


class TestTimingClamp(unittest.TestCase):
    def test_sane_values_report_no_issues(self):
        self.assertEqual(timing_issues(Config()), [])

    def test_nonpositive_values_are_flagged(self):
        cfg = Config(poll_interval=0, retry_interval=-5)
        flagged = {name for name, _v, _f in timing_issues(cfg)}
        self.assertEqual(flagged, {"poll_interval", "retry_interval"})

    def test_clamp_floors_in_place_and_reports(self):
        cfg = Config(poll_interval=0, retry_interval=-5, verify_delay=0, timeout=0)
        adjusted = clamp_timing(cfg)
        self.assertEqual(cfg.poll_interval, MIN_TIMING_SECONDS)
        self.assertEqual(cfg.retry_interval, MIN_TIMING_SECONDS)
        self.assertEqual(cfg.verify_delay, MIN_TIMING_SECONDS)
        self.assertEqual(cfg.timeout, MIN_TIMING_SECONDS)
        self.assertEqual(len(adjusted), 4)

    def test_clamp_leaves_good_values_untouched(self):
        cfg = Config()
        before = (cfg.poll_interval, cfg.retry_interval, cfg.verify_delay, cfg.timeout)
        self.assertEqual(clamp_timing(cfg), [])
        self.assertEqual((cfg.poll_interval, cfg.retry_interval, cfg.verify_delay, cfg.timeout), before)

    def test_wrong_type_from_file_is_treated_as_invalid(self):
        # The config-file path does not coerce types, so a stringy interval could
        # slip in; clamp_timing must not crash on the comparison, and must fix it.
        cfg = Config(poll_interval="0")
        adjusted = clamp_timing(cfg)
        self.assertEqual(cfg.poll_interval, MIN_TIMING_SECONDS)
        self.assertEqual([name for name, _v, _f in adjusted], ["poll_interval"])


if __name__ == "__main__":
    unittest.main()


class TestResolveRefusesUnusableValues(unittest.TestCase):
    """A hand-edited value of the wrong type used to reach the watch loop as is and
    stop it at the first plan; a bad environment value crashed the GUI at launch."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "config.json"

    def _resolve(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        return config.resolve(config_path=self.path)

    def test_a_number_written_as_text_is_read_as_a_number(self):
        self.assertEqual(self._resolve({"buffer": "90"}).buffer, 90)

    def test_text_that_is_not_a_number_keeps_the_default(self):
        self.assertEqual(self._resolve({"buffer": "soon"}).buffer, Config().buffer)

    def test_true_is_not_a_number(self):
        self.assertEqual(self._resolve({"retry_cap": True}).retry_cap, Config().retry_cap)

    def test_an_infinite_number_keeps_the_default(self):
        # json reads 1e999 and Infinity as float infinity; int() of it raised
        # OverflowError, which nothing caught, and resolve() crashed.
        for text in ('{"buffer": 1e999}', '{"buffer": "1e999"}', '{"buffer": Infinity}',
                     '{"every_hours": NaN}'):
            self.path.write_text(text, encoding="utf-8")
            cfg = config.resolve(config_path=self.path)
            self.assertEqual((cfg.buffer, cfg.every_hours), (Config().buffer, Config().every_hours))

    def test_an_infinite_environment_number_keeps_the_setting_below_it(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_EVERY_HOURS": "inf"}):
            self.assertEqual(config.resolve(config_path=self.path).every_hours, Config().every_hours)

    def test_an_impossible_clock_time_is_dropped(self):
        self.assertIsNone(self._resolve({"at": "25:00"}).at)
        self.assertEqual(self._resolve({"at": "06:30"}).at, "06:30")

    def test_a_switch_must_be_true_or_false(self):
        self.assertFalse(self._resolve({"keystroke": "false"}).keystroke)  # the default
        self.assertTrue(self._resolve({"keystroke": True}).keystroke)

    def test_a_huge_but_finite_number_keeps_the_default(self):
        # 1e100 passed the finiteness check and overflowed timedelta at the first plan.
        for text in ('{"buffer": 1e100}', '{"every_hours": 1e300}'):
            self.path.write_text(text, encoding="utf-8")
            cfg = config.resolve(config_path=self.path)
            self.assertEqual((cfg.buffer, cfg.every_hours), (Config().buffer, Config().every_hours))
        self.assertEqual(self._resolve({"buffer": 3600}).buffer, 3600)

    def test_an_empty_or_zero_environment_interval_turns_the_file_one_off(self):
        self.path.write_text('{"every_hours": 5}', encoding="utf-8")
        for raw in ("0", ""):
            with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_EVERY_HOURS": raw}):
                self.assertIsNone(config.resolve(config_path=self.path).every_hours)

    def test_the_command_line_interval_has_the_same_bounds(self):
        import argparse
        self.assertEqual(config.every_hours_arg("0"), 0)     # off
        self.assertEqual(config.every_hours_arg("0.5"), 0.5)
        for raw in ("0.001", "-1", "1e-310", "1e300", "soon"):
            with self.assertRaises(argparse.ArgumentTypeError) as e:
                config.every_hours_arg(raw)
            self.assertIn("1 minute", str(e.exception))  # says why, not a function name

    def test_a_zero_interval_in_the_file_is_off_without_a_warning(self):
        self.path.write_text('{"every_hours": 0}', encoding="utf-8")
        with mock.patch("claude_continue.config._warn") as warn:
            self.assertIsNone(config.resolve(config_path=self.path).every_hours)
        warn.assert_not_called()

    def test_a_repeat_interval_must_be_a_minute_or_more(self):
        # 0 or less raised at the first plan; 1e-310 overflowed it.
        for text in ('{"every_hours": 0}', '{"every_hours": -2}', '{"every_hours": 1e-310}'):
            # (0 is off, without a warning; the others are refused)
            self.path.write_text(text, encoding="utf-8")
            self.assertIsNone(config.resolve(config_path=self.path).every_hours)
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_EVERY_HOURS": "1e-310"}):
            self.assertIsNone(config.resolve(config_path=self.path).every_hours)
        self.assertEqual(self._resolve({"every_hours": 0.5}).every_hours, 0.5)

    def test_an_int_too_long_to_read_does_not_crash(self):
        # Python 3.11+ refuses int literals past 4300 digits with a ValueError that
        # isn't a JSONDecodeError.
        self.path.write_text('{"buffer": %s}' % ("9" * 5000), encoding="utf-8")
        self.assertEqual(config.resolve(config_path=self.path).buffer, Config().buffer)

    def test_a_huge_environment_number_keeps_the_setting_below_it(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_BUFFER": "1" + "0" * 400,
                                          "CLAUDE_CONTINUE_EVERY_HOURS": "1e300"}):
            cfg = config.resolve(config_path=self.path)
        self.assertEqual((cfg.buffer, cfg.every_hours), (Config().buffer, Config().every_hours))

    def test_an_empty_environment_clock_time_turns_the_file_one_off(self):
        self.path.write_text('{"at": "06:30"}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_AT": ""}):
            self.assertIsNone(config.resolve(config_path=self.path).at)

    def test_an_impossible_environment_clock_time_is_dropped(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_AT": "25:00"}):
            self.assertIsNone(config.resolve(config_path=self.path).at)
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_AT": "06:30"}):
            self.assertEqual(config.resolve(config_path=self.path).at, "06:30")

    def test_a_bad_environment_number_does_not_raise(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONTINUE_BUFFER": "ninety"}):
            cfg = config.resolve(config_path=self.path)
        self.assertEqual(cfg.buffer, Config().buffer)


class TestSaveSetting(unittest.TestCase):
    """The GUI could only ever READ config, so a mode chosen there was forgotten at
    every restart — silently reverting to the default. Fine for a fire time you
    retype anyway; not fine for a switch that decides which sessions get typed
    into."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "sub" / "config.json"
        self.addCleanup(self._tmp.cleanup)

    def test_round_trips_through_resolve(self):
        self.assertTrue(config.save_setting("require_limit", False, config_path=self.path))
        self.assertFalse(config.resolve(config_path=self.path).require_limit)

    def test_each_save_writes_through_a_file_of_its_own(self):
        # A fixed "config.json.tmp" was shared by two windows saving at once.
        seen = []
        real = tempfile.mkstemp

        def spy(*a, **kw):
            fd, name = real(*a, **kw)
            seen.append(name)
            return fd, name

        with mock.patch("claude_continue.config.tempfile.mkstemp", spy):
            config.save_setting("require_limit", False, config_path=self.path)
            config.save_setting("require_limit", True, config_path=self.path)
        self.assertEqual(len(set(seen)), 2)
        self.assertTrue(all(os.path.dirname(n) == str(self.path.parent) for n in seen))
        self.assertEqual(os.listdir(self.path.parent), ["config.json"])

    def test_creates_a_missing_config_dir(self):
        self.assertFalse(self.path.parent.exists())
        self.assertTrue(config.save_setting("require_limit", False, config_path=self.path))
        self.assertTrue(self.path.exists())

    def test_merges_instead_of_overwriting_hand_edited_keys(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"buffer": 120, "skip_dirs": ["HRManager"]}),
                             encoding="utf-8")
        config.save_setting("require_limit", False, config_path=self.path)
        cfg = config.resolve(config_path=self.path)
        self.assertEqual(cfg.buffer, 120)
        self.assertEqual(cfg.skip_dirs, ["HRManager"])
        self.assertFalse(cfg.require_limit)

    def test_leaves_no_temp_file_behind(self):
        config.save_setting("require_limit", True, config_path=self.path)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["config.json"])

    def test_unwritable_location_reports_failure_rather_than_raising(self):
        # a read-only config dir must not take the app down; the choice just lasts
        # for this session only, which the GUI says out loud
        bad = Path(self._tmp.name) / "config.json" / "nested.json"  # parent is a file
        Path(self._tmp.name, "config.json").write_text("{}", encoding="utf-8")
        self.assertFalse(config.save_setting("require_limit", False, config_path=bad))

    def test_an_unknown_setting_is_a_programming_error(self):
        with self.assertRaises(KeyError):
            config.save_setting("not_a_real_field", 1, config_path=self.path)

    def test_a_file_that_does_not_parse_is_left_alone(self):
        # Merging into the {} that _load_file answers for a broken file replaced a
        # hand-edited config holding one typo with this single key — exec_cmd,
        # skip_dirs and the rest gone for good. The GUI says the setting wasn't saved.
        self.path.parent.mkdir(parents=True)
        broken = '{"exec_cmd": "claude -p go", "skip_dirs": ["HRManager"],}'
        self.path.write_text(broken, encoding="utf-8")
        self.assertFalse(config.save_setting("require_limit", False, config_path=self.path))
        self.assertEqual(self.path.read_text(encoding="utf-8"), broken)

    def test_the_file_is_read_once_so_an_edit_in_between_cannot_empty_it(self):
        # Read twice, a hand-edit landing between the reads (a half-saved file) made
        # the second read answer {} and the merge wrote one key over the whole file.
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"exec_cmd": "claude -p go"}', encoding="utf-8")
        real_open, reads = open, []

        def counting_open(file, mode="r", *a, **k):
            if str(file) == str(self.path) and "r" in mode:
                reads.append(1)
            return real_open(file, mode, *a, **k)

        with mock.patch("builtins.open", counting_open):
            self.assertTrue(config.save_setting("require_limit", False, config_path=self.path))
        self.assertEqual(len(reads), 1)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved, {"exec_cmd": "claude -p go", "require_limit": False})

    def test_a_file_that_is_not_a_settings_object_is_left_alone(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('["exec_cmd"]', encoding="utf-8")
        self.assertFalse(config.save_setting("require_limit", False, config_path=self.path))
        self.assertEqual(self.path.read_text(encoding="utf-8"), '["exec_cmd"]')

    def test_an_empty_file_is_written_over(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("  \n", encoding="utf-8")
        self.assertTrue(config.save_setting("require_limit", False, config_path=self.path))
        self.assertFalse(config.resolve(config_path=self.path).require_limit)

    def test_a_bom_does_not_silently_discard_the_whole_file(self):
        # The config file is documented as hand-editable, and on Windows the obvious
        # editors (Notepad, PowerShell Out-File, VS Code "UTF-8 with BOM") prepend
        # one. Read with the platform default those bytes break json.load and EVERY
        # setting reverts to its default with nothing said.
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'\xef\xbb\xbf{"require_limit": false, "buffer": 120}')
        cfg = config.resolve(config_path=self.path)
        self.assertFalse(cfg.require_limit)
        self.assertEqual(cfg.buffer, 120)

    def test_a_plain_utf8_file_still_reads(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'{"require_limit": false}')
        self.assertFalse(config.resolve(config_path=self.path).require_limit)

    def test_non_ascii_values_survive_a_round_trip(self):
        # skip_dirs can hold a path with non-ASCII characters; writing utf-8 and
        # reading the platform default would mangle it
        config.save_setting("skip_dirs", [r"D:\koodaamista\Ääni"], config_path=self.path)
        self.assertEqual(config.resolve(config_path=self.path).skip_dirs,
                         [r"D:\koodaamista\Ääni"])

    def test_a_legacy_encoded_file_degrades_instead_of_crashing(self):
        # The explicit utf-8-sig replaced the platform default, which on Windows was
        # cp1252 and decoded ANY byte sequence. A config saved in a legacy encoding
        # therefore used to load; raising UnicodeDecodeError out of resolve() would
        # be a hard crash at startup — strictly worse than the silent default this
        # encoding change exists to fix.
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(r'{"skip_dirs": ["D:\Ääni"]}'.encode("cp1252"))
        cfg = config.resolve(config_path=self.path)  # must not raise
        self.assertEqual(cfg.skip_dirs, [])  # unreadable -> defaults, not a crash
