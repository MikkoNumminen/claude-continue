import subprocess
import unittest
from unittest import mock

import _support  # noqa: F401

from claude_continue import winterm



def _rows(instances):
    """The (name, pid, cwd) a reader sees; the creation time is checked on its own."""
    return [tuple(inst[:3]) for inst in instances]


class TestSendKeysEscaping(unittest.TestCase):
    def test_specials_wrapped(self):
        self.assertEqual(winterm._escape_sendkeys("a+b(c)"), "a{+}b{(}c{)}")

    def test_plain_text_unchanged(self):
        self.assertEqual(winterm._escape_sendkeys("continue"), "continue")

    def test_ps_quote_doubles_single_quotes(self):
        self.assertEqual(winterm._ps_quote("it's"), "it''s")


class TestBuildScript(unittest.TestCase):
    def test_targets_window_and_sends_enter(self):
        s = winterm.build_script("continue", "My Term")
        self.assertIn("$want = ('My Term')", s)
        self.assertIn("AppActivate($want)", s)
        self.assertIn("continue{ENTER}", s)
        self.assertIn("SendKeys", s)

    def test_special_text_escaped_in_script(self):
        s = winterm.build_script("a(b)", "Windows Terminal")
        self.assertIn("a{(}b{)}{ENTER}", s)


class TestParseInstances(unittest.TestCase):
    def test_parses_pid_and_strips_exe(self):
        out = winterm.parse_instances("22108\tclaude.exe\n35552\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "22108", ""), ("claude", "35552", "")])

    def test_node_based_cli_kept_as_node(self):
        self.assertEqual(_rows(winterm.parse_instances("900\tnode.exe\n")), [("node", "900", "")])

    def test_blank_and_non_numeric_and_tabless_lines_dropped(self):
        # blank lines, a stray header row (non-numeric pid), and lines without a
        # tab are all ignored; only the real "<pid>\t<name>" row survives.
        out = winterm.parse_instances("\nProcessId\tName\n123\tclaude.exe\nno_tab\n")
        self.assertEqual(_rows(out), [("claude", "123", "")])

    def test_dedup_by_pid(self):
        out = winterm.parse_instances("123\tclaude.exe\n123\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "123", "")])

    def test_four_column_unrelated_parents_keeps_both(self):
        # "<pid>\t<ppid>\t<ctime>\t<name>" — two sessions whose parents are shells
        # (not in the matched set) are both kept.
        out = winterm.parse_instances(
            "40996\t34540\t1000\tclaude.exe\n16828\t22768\t1500\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "40996", ""), ("claude", "16828", "")])

    def test_worker_child_folded_onto_older_launcher(self):
        # the real shim pair: claude --resume (30880) is a child of claude
        # --continue (40996), created later and sharing its console -> one row.
        out = winterm.parse_instances(
            "40996\t34540\t1000\tclaude.exe\n30880\t40996\t2000\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "40996", "")])

    def test_fold_holds_when_child_listed_before_parent(self):
        # listing order must not matter — the worker can appear before its launcher.
        out = winterm.parse_instances(
            "30880\t40996\t2000\tclaude.exe\n40996\t34540\t1000\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "40996", "")])

    def test_two_sessions_plus_one_worker(self):
        # two real sessions; the first also has a worker child -> two rows total.
        out = winterm.parse_instances(
            "40996\t34540\t1000\tclaude.exe\n"
            "30880\t40996\t2000\tclaude.exe\n"   # worker of 40996 (folded)
            "16828\t22768\t1500\tclaude.exe\n")  # independent session (kept)
        self.assertEqual(_rows(out), [("claude", "40996", ""), ("claude", "16828", "")])

    def test_recycled_ppid_not_folded(self):
        # ppid 100 is in the matched set, but that process was created AFTER 5000
        # (5000's real parent shell exited and pid 100 was recycled to a new claude)
        # -> 5000 is a separate live session and must be kept, not folded away.
        out = winterm.parse_instances(
            "5000\t100\t1000\tclaude.exe\n100\t34540\t9000\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "5000", ""), ("claude", "100", "")])

    def test_unknown_creation_time_not_folded(self):
        # no creation times -> can't confirm parentage -> keep both (never drop a
        # live session on a guess).
        out = winterm.parse_instances(
            "40996\t34540\t\tclaude.exe\n30880\t40996\t\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "40996", ""), ("claude", "30880", "")])

    def test_one_known_one_unknown_ctime_not_folded(self):
        # docstring contract: when EITHER time is unknown, keep the row (never fold
        # on a guess) — both the child-unknown and parent-unknown directions.
        child_unknown = winterm.parse_instances(
            "40996\t34540\t1000\tclaude.exe\n30880\t40996\t\tclaude.exe\n")
        self.assertEqual(_rows(child_unknown), [("claude", "40996", ""), ("claude", "30880", "")])
        parent_unknown = winterm.parse_instances(
            "40996\t34540\t\tclaude.exe\n30880\t40996\t2000\tclaude.exe\n")
        self.assertEqual(_rows(parent_unknown), [("claude", "40996", ""), ("claude", "30880", "")])

    def test_non_ascii_digit_ctime_does_not_crash(self):
        # isdigit() is True for a superscript '²' but int() rejects it — parse must
        # not raise on odd input; the row is simply kept (treated as unknown time).
        out = winterm.parse_instances(
            "40996\t34540\t1000\tclaude.exe\n30880\t40996\t²\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "40996", ""), ("claude", "30880", "")])

    def test_legacy_three_column_without_ctime_not_folded(self):
        # a 3-column legacy row has no creation time -> never folded.
        out = winterm.parse_instances(
            "40996\t34540\tclaude.exe\n30880\t40996\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "40996", ""), ("claude", "30880", "")])

    def test_non_numeric_ppid_keeps_row(self):
        # a garbage ppid can't be in the matched set -> the row is kept.
        out = winterm.parse_instances("123\tNOPE\t1000\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "123", "")])

    def test_mixed_legacy_and_new_format(self):
        # a 2-col legacy line alongside a 4-col line: both parsed, neither folded
        # (the 2-col has no ppid; the 4-col's parent isn't matched).
        out = winterm.parse_instances(
            "111\tclaude.exe\n222\t999\t1000\tclaude.exe\n")
        self.assertEqual(_rows(out), [("claude", "111", ""), ("claude", "222", "")])


class TestArgvFromCmdline(unittest.TestCase):
    def test_quoted_program_then_flag(self):
        # the real Chrome native-host command line shape
        argv = winterm._argv_from_cmdline(
            '"C:\\Users\\u\\.local\\bin\\claude.exe"  --chrome-native-host')
        self.assertEqual(argv, ["C:\\Users\\u\\.local\\bin\\claude.exe", "--chrome-native-host"])

    def test_unquoted_program(self):
        self.assertEqual(winterm._argv_from_cmdline("claude --continue"),
                         ["claude", "--continue"])

    def test_quoted_argument_is_one_token(self):
        # the safety property everything rests on: a PROMPT mentioning a flag is
        # a single argv token and never equals the bare flag.
        argv = winterm._argv_from_cmdline('claude "tell me about -p and --print"')
        self.assertEqual(argv, ["claude", "tell me about -p and --print"])

    def test_backslash_quote_escaping(self):
        # 2n backslashes + quote -> n backslashes, quote toggles; 2n+1 -> literal quote
        self.assertEqual(winterm._argv_from_cmdline('x a\\\\"b c"'), ["x", "a\\b c"])
        self.assertEqual(winterm._argv_from_cmdline('x a\\"b'), ["x", 'a"b'])

    def test_double_quote_inside_quotes_is_literal(self):
        self.assertEqual(winterm._argv_from_cmdline('x "a""b"'), ["x", 'a"b'])

    def test_empty_and_blank(self):
        self.assertEqual(winterm._argv_from_cmdline(""), [])
        self.assertEqual(winterm._argv_from_cmdline("   "), [])


class TestKindClassification(unittest.TestCase):
    # Rows are "<pid>\t<ppid>\t<ctime>\t<name>\t<cmdline>" — the 5-column format.
    def test_chrome_native_host_not_listed(self):
        # the Chrome extension's helper is a claude.exe but NOT a terminal session;
        # listing it made a fire inject `continue` into Chrome's console (observed
        # live) and showed a phantom 4th "terminal" in the panel.
        out = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe"  --chrome-native-host\n'
            '200\t2\t1000\tclaude.exe\t"C:\\bin\\claude.exe"\n')
        self.assertEqual(_rows(out), [("claude", "200", "")])

    def test_claude_desktop_app_and_its_helpers_not_listed(self):
        # The desktop app's executable is also claude.exe. It showed up as
        # "claude · system32" (app activation gives it that working directory), has
        # no console to write into, and its Electron helpers carry --type=<role>.
        app = '"C:\\Program Files\\WindowsApps\\Claude_1.2.3_x64__ab\\app\\claude.exe"'
        out = winterm.parse_instances(
            '500\t1\t1000\tclaude.exe\t%s\n' % app
            + '501\t500\t1001\tclaude.exe\t%s --type=renderer --lang=en\n' % app
            + '502\t500\t1001\tclaude.exe\t%s --type=gpu-process\n' % app
            + '503\t9\t1001\tclaude.exe\t%s --type=crashpad-handler\n' % app  # orphan
            + '600\t2\t1000\tclaude.exe\t"C:\\Users\\u\\.local\\bin\\claude.exe"\n')
        self.assertEqual(_rows(out), [("claude", "600", "")])

    def test_per_user_desktop_install_not_listed(self):
        out = winterm.parse_instances(
            '500\t1\t1000\tclaude.exe\t"C:\\Users\\u\\AppData\\Local\\AnthropicClaude'
            '\\app-1.0.0\\claude.exe"\n')
        self.assertEqual(out, [])

    def test_a_cli_session_with_no_readable_path_is_kept(self):
        out = winterm.parse_instances('600\t2\t1000\tclaude.exe\tclaude\n')
        self.assertEqual(_rows(out), [("claude", "600", "")])

    def test_headless_print_one_shot_not_listed(self):
        # `claude -p "..."` / `--print` is a one-shot some other app owns
        out = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" -p "Reply with only: ok"\n'
            '200\t2\t1000\tclaude.exe\t"C:\\bin\\claude.exe" --print "hi"\n')
        self.assertEqual(out, [])

    def test_node_sdk_worker_not_listed_but_node_session_kept(self):
        out = winterm.parse_instances(
            '100\t1\t1000\tnode.exe\t"C:\\nodejs\\node.exe" C:\\x\\@anthropic-ai\\claude-code\\cli.js -p\n'
            '200\t2\t1000\tnode.exe\t"C:\\nodejs\\node.exe" C:\\x\\@anthropic-ai\\claude-code\\cli.js\n')
        self.assertEqual(_rows(out), [("node", "200", "")])

    def test_prompt_mentioning_flag_is_kept(self):
        # the adversarial case that killed the old substring-regex approach: an
        # interactive session whose quoted prompt CONTAINS "-p" must never be
        # classified away (a dropped live session is silently never resumed).
        out = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" "what does -p do vs --print?"\n')
        self.assertEqual(_rows(out), [("claude", "100", "")])

    def test_interactive_flags_are_kept(self):
        out = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" --continue\n'
            '200\t2\t1000\tclaude.exe\t"C:\\bin\\claude.exe" --resume abc123\n')
        self.assertEqual(_rows(out), [("claude", "100", ""), ("claude", "200", "")])

    def test_empty_cmdline_column_is_kept(self):
        # no evidence -> keep (never drop a live session on a guess)
        out = winterm.parse_instances("100\t1\t1000\tclaude.exe\t\n")
        self.assertEqual(_rows(out), [("claude", "100", "")])

    def test_fold_still_applies_to_classified_rows(self):
        # a --continue launcher and its --resume worker, both with command lines:
        # classification keeps both, the ctime fold still collapses them to one.
        out = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" --continue\n'
            '200\t100\t2000\tclaude.exe\t"C:\\bin\\claude.exe" --resume abc\n')
        self.assertEqual(_rows(out), [("claude", "100", "")])

    def test_prompt_after_double_dash_is_positional_not_a_flag(self):
        # `claude -- -p` is an interactive session whose PROMPT is "-p" — the scan
        # stops at the bare `--` (end of options), so the row is kept. A real
        # print-mode `-p` always precedes any `--` and is still dropped.
        kept = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" -- -p\n')
        self.assertEqual(_rows(kept), [("claude", "100", "")])
        dropped = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" -p -- x\n')
        self.assertEqual(dropped, [])

    def test_stray_control_char_cannot_split_a_row(self):
        # the lister flattens \s server-side, but parse must not trust that: a
        # vertical tab inside a quoted argument once split the row via
        # splitlines(), truncating the cmdline to `... "-p` — a false exclusion.
        # Rows are newline-delimited ONLY; the VT stays inside the argument.
        out = winterm.parse_instances(
            '100\t1\t1000\tclaude.exe\t"C:\\bin\\claude.exe" "-p\x0bmore stuff"\n'
            '200\t2\t1000\tclaude.exe\t"C:\\bin\\claude.exe"\n')
        self.assertEqual(_rows(out), [("claude", "100", ""), ("claude", "200", "")])

    def test_crlf_rows_from_injected_runner_still_parse(self):
        out = winterm.parse_instances("100\t1\t1000\tclaude.exe\r\n200\t2\t1000\tclaude.exe\r\n")
        self.assertEqual(_rows(out), [("claude", "100", ""), ("claude", "200", "")])


class TestDirHelpers(unittest.TestCase):
    def test_dir_label_is_final_component(self):
        self.assertEqual(winterm.dir_label("D:\\koodaamista\\HRManager\\"), "HRManager")
        self.assertEqual(winterm.dir_label("D:\\koodaamista\\HRManager"), "HRManager")

    def test_dir_label_unknown_and_root(self):
        self.assertEqual(winterm.dir_label(""), "")
        self.assertEqual(winterm.dir_label("C:\\"), "C:\\")  # a drive root has no basename

    def test_skip_by_full_path_and_subdir(self):
        skips = ["D:\\koodaamista\\HRManager"]
        self.assertTrue(winterm.dir_skipped("D:\\koodaamista\\HRManager\\", skips))
        self.assertTrue(winterm.dir_skipped("D:\\koodaamista\\HRManager\\sub\\dir", skips))
        self.assertFalse(winterm.dir_skipped("D:\\koodaamista\\HRManager2", skips))

    def test_skip_by_bare_folder_name_case_insensitive(self):
        self.assertTrue(winterm.dir_skipped("D:\\koodaamista\\HRManager\\", ["hrmanager"]))
        self.assertFalse(winterm.dir_skipped("D:\\koodaamista\\HRManager\\sub", ["hrmanager"]))

    def test_unknown_cwd_never_skipped(self):
        # an unidentifiable session keeps being resumed rather than silently dropped
        self.assertFalse(winterm.dir_skipped("", ["HRManager"]))
        self.assertFalse(winterm.dir_skipped("D:\\x", []))

    def test_blank_entries_ignored(self):
        self.assertFalse(winterm.dir_skipped("D:\\x", ["", "  "]))

    def test_bare_drive_entry_means_the_whole_drive(self):
        # "D:" and "D:\" both deliberately cover the drive — documented behavior,
        # not an accident of prefix matching.
        self.assertTrue(winterm.dir_skipped("D:\\anything\\at\\all", ["D:"]))
        self.assertTrue(winterm.dir_skipped("D:\\anything", ["D:\\"]))
        self.assertFalse(winterm.dir_skipped("C:\\other", ["D:"]))

    def test_drive_relative_entry_reads_as_absolute(self):
        # "D:proj" taken literally is drive-relative and would match NOTHING
        # (a session cwd is always fully qualified) — it reads as "D:\proj".
        self.assertTrue(winterm.dir_skipped("D:\\proj\\sub", ["D:proj"]))
        self.assertFalse(winterm.dir_skipped("D:\\project", ["D:proj"]))

    def test_lone_separator_entry_ignored(self):
        # "\" would prefix-match every UNC cwd — never resuming those sessions.
        self.assertFalse(winterm.dir_skipped("\\\\server\\share\\proj", ["\\"]))
        self.assertFalse(winterm.dir_skipped("\\\\server\\share\\proj", ["/"]))

    def test_unc_entry_matches_its_subtree_only(self):
        self.assertTrue(winterm.dir_skipped("\\\\srv\\share\\proj\\x", ["\\\\srv\\share\\proj"]))
        self.assertFalse(winterm.dir_skipped("\\\\srv\\shareX\\proj", ["\\\\srv\\share"]))

    def test_string_skip_dirs_treated_as_one_entry_not_chars(self):
        # a bare string (mis-shaped config) must act as a single entry — char
        # iteration would turn "\\" into a match-everything-UNC entry.
        self.assertTrue(winterm.dir_skipped("D:\\x\\HRManager", "HRManager"))
        self.assertFalse(winterm.dir_skipped("\\\\srv\\share\\proj", "D:\\HRManager"))


class TestListClaudeInstances(unittest.TestCase):
    def test_build_instances_script_matches_claude_processes(self):
        s = winterm.build_instances_script()
        self.assertIn("Win32_Process", s)
        self.assertIn("claude.exe", s)
        self.assertIn("ProcessId", s)
        # the claude-code command-line match is scoped to node.exe so the query's
        # own PowerShell process (whose command line contains "claude-code") and
        # other shells don't self-match.
        self.assertIn("node.exe", s)
        # anchored to the scoped install path (@anthropic-ai/claude-code), not a
        # bare "claude-code" substring that an `npm install claude-code` line would
        # also hit. [\/] matches either path separator.
        self.assertIn(r"@anthropic-ai[\\/]claude-code", s)
        self.assertNotIn("-match 'claude-code'", s)
        # ParentProcessId + CreationDate are emitted so the launcher/worker pair can
        # be folded (one row per session) under PID recycling in parse_instances.
        self.assertIn("ParentProcessId", s)
        self.assertIn("CreationDate", s)
        # the query narrows to the two image names server-side (WQL -Filter) so each
        # poll marshals a handful of processes, not the whole table.
        self.assertIn("-Filter", s)
        self.assertIn("Name='claude.exe'", s)
        # the CommandLine column feeds the terminal-vs-helper classification; ALL
        # embedded whitespace (\s — not just CR/LF/TAB: also VT/FF/NEL-class chars
        # Python's splitlines() would split a row on) is flattened so a prompt
        # can't break (or forge) the one-line-per-process tab protocol.
        self.assertIn("$_.CommandLine -replace '\\s', ' '", s)

    def test_list_with_injected_runner(self):
        out = winterm.list_claude_instances(
            run=lambda t: "22108\tclaude.exe\n35552\tclaude.exe\n", cwd_fn=lambda pid: "")
        self.assertEqual(_rows(out), [("claude", "22108", ""), ("claude", "35552", "")])

    def test_list_folds_launcher_worker_pair(self):
        # the lister now emits ppid + ctime; list_claude_instances returns one row
        # per session (the worker child of an older launcher is folded away).
        out = winterm.list_claude_instances(
            run=lambda t: "40996\t34540\t1000\tclaude.exe\n30880\t40996\t2000\tclaude.exe\n",
            cwd_fn=lambda pid: "")
        self.assertEqual(_rows(out), [("claude", "40996", "")])

    def test_list_fills_cwd_per_instance(self):
        # the injectable cwd_fn stands in for the PEB read; each pid gets its own dir.
        cwds = {"111": "D:\\koodaamista\\HRManager\\", "222": ""}
        out = winterm.list_claude_instances(
            run=lambda t: "111\tclaude.exe\n222\tclaude.exe\n", cwd_fn=lambda pid: cwds[pid])
        self.assertEqual(_rows(out), [("claude", "111", "D:\\koodaamista\\HRManager\\"),
                               ("claude", "222", "")])

    def test_cwd_reader_failure_degrades_to_empty(self):
        # a cwd_fn blowing up must never break the listing — cwd is garnish.
        def boom(pid):
            raise OSError("access denied")
        out = winterm.list_claude_instances(run=lambda t: "111\tclaude.exe\n", cwd_fn=boom)
        self.assertEqual(_rows(out), [("claude", "111", "")])

    def test_empty_when_no_instances(self):
        self.assertEqual(winterm.list_claude_instances(run=lambda t: ""), [])

    def test_run_instances_nonzero_raises(self):
        fail = subprocess.CompletedProcess([], 1, "", "boom")
        with mock.patch("claude_continue.winterm._powershell_bin", return_value="powershell"), \
             mock.patch("claude_continue.winterm.subprocess.run", return_value=fail):
            with self.assertRaises(RuntimeError):
                winterm._run_instances(30.0)

    def test_run_instances_passes_no_window_flag_on_windows(self):
        # the GUI poll must not flash a console; _run_instances passes the
        # no-window creationflags from osenv on Windows.
        ok = subprocess.CompletedProcess([], 0, "", "")
        captured = {}

        def fake_run(*a, **kw):
            captured.update(kw)
            return ok

        with mock.patch("claude_continue.winterm._powershell_bin", return_value="powershell"), \
             mock.patch("claude_continue.winterm.osenv.no_window_kwargs", return_value={"creationflags": 0x08000000}), \
             mock.patch("claude_continue.winterm.subprocess.run", side_effect=fake_run):
            winterm._run_instances(30.0)
        self.assertEqual(captured.get("creationflags"), 0x08000000)


class TestWindowTitles(unittest.TestCase):
    def test_parse_strips_blanks_and_keeps_repeats(self):
        # two windows with one title are two windows: SendKeys won't pick between them
        out = winterm.parse_window_titles("Term A\nChrome\nTerm A\n\n")
        self.assertEqual(out, ["Term A", "Chrome", "Term A"])
        # kept as they are: the SendKeys script trims nothing either
        self.assertEqual(winterm.parse_window_titles(" Claude \r\n"), [" Claude "])

    def test_the_lister_searches_the_windows_sendkeys_searches(self):
        # Every visible top-level window via the same helper as the SendKeys script,
        # not each process's main window (which shows two terminal windows as one).
        s = winterm.build_window_titles_script()
        self.assertIn(winterm._helper_member(), s)
        self.assertIn("[CC.Fg]::Titles()", s)
        self.assertNotIn("MainWindowTitle", s)

    def test_count_matching_windows(self):
        titles = ["a - Windows Terminal", "b - Windows Terminal", "Chrome"]
        self.assertEqual(winterm.count_matching_windows("Windows Terminal", titles), 2)
        self.assertEqual(winterm.count_matching_windows("Chrome", titles), 1)
        self.assertEqual(winterm.count_matching_windows("Claude", ["Claude", " Claude "]), 1)
        # OrdinalIgnoreCase: per character, no "ß" -> "SS"
        self.assertEqual(winterm.count_matching_windows("STRASSE", ["Straße"]), 0)
        self.assertEqual(winterm.count_matching_windows("straße", ["STRAßE - x"]), 1)

    def test_the_title_seen_at_the_search_must_still_be_there(self):
        # Two tabs of one window share its handle, and "Claude - Windows Terminal"
        # and "PowerShell - Windows Terminal" both end with the target: only the
        # exact title noted when the one window was found lets the keys through.
        script = winterm.build_script("continue", "Windows Terminal")
        # the title read in the SAME pass that matched the window, not a second
        # read after it, when the tab may already have changed
        self.assertLess(script.index("$seen = [CC.Fg]::Seen[0]"),
                        script.index("$w.AppActivate($want)"))
        self.assertIn("if (Match(t, w)) { r.Add(h); s.Add(t); }", winterm._FG_HELPER)
        self.assertIn("[CC.Fg]::Title($fg) -cne $seen", script)

    def test_list_with_injected_runner(self):
        out = winterm.list_window_titles(run=lambda t: "Term A\nChrome\n")
        self.assertEqual(out, ["Term A", "Chrome"])

    def test_match_is_prefix_or_suffix_and_case_insensitive(self):
        # AppActivate tries an exact title, then one that starts with the text, then
        # one that ends with it (WScript.Shell docs) — never a mid-string occurrence.
        count = winterm.count_matching_windows
        self.assertEqual(count("windows terminal", ["Windows Terminal - claude"]), 1)
        self.assertEqual(count("WT", ["wt: a job"]), 1)
        self.assertEqual(count("Terminal", ["Windows Terminal"]), 1)
        self.assertEqual(count("Term", ["Windows Terminal"]), 0)

    def test_an_empty_target_is_refused_before_any_search(self):
        # C#'s StartsWith("") is true for every title: with one window open it would
        # be "the one match". The script refuses it first; the doctor counts none.
        script = winterm.build_script("continue", "")
        self.assertLess(script.index("if ($want.Length -eq 0)"),
                        script.index("[CC.Fg]::Find($want)"))
        self.assertEqual(winterm.count_matching_windows("", ["Notepad"]), 0)

    def test_match_real_wt_tab_title_fails(self):
        # the exact bug: Windows Terminal's window title is the active TAB's name,
        # never the literal "Windows Terminal", so the default target finds nothing.
        self.assertEqual(winterm.count_matching_windows(
            "Windows Terminal", ["⠂ Debug GUI app", "Chrome"]), 0)

    def test_run_window_titles_nonzero_raises(self):
        fail = subprocess.CompletedProcess([], 1, "", "boom")
        with mock.patch("claude_continue.winterm._powershell_bin", return_value="powershell"), \
             mock.patch("claude_continue.winterm.subprocess.run", return_value=fail):
            with self.assertRaises(RuntimeError):
                winterm._run_window_titles(30.0)


class TestUtf16Units(unittest.TestCase):
    # a console UnicodeChar is a single UTF-16 code unit, so non-BMP text must be
    # split into surrogate halves or assigning it to a WCHAR raises TypeError.
    def test_bmp_text_is_one_unit_per_char(self):
        self.assertEqual(winterm._utf16_units("continue\r"), list("continue\r"))

    def test_non_bmp_char_splits_into_two_surrogate_units(self):
        units = winterm._utf16_units("a😀b")  # emoji is non-BMP -> 2 code units
        self.assertEqual(len(units), 4)        # a, hi-surrogate, lo-surrogate, b
        self.assertTrue(all(len(u) == 1 for u in units))  # each a valid 1-char WCHAR
        self.assertEqual(units[0], "a")
        self.assertEqual(units[-1], "b")


class TestContinueInstances(unittest.TestCase):
    # console-input injection: continue EVERY running Claude session by PID, no
    # tabs/panes/focus. _inject_one is Windows-ctypes (not unit-tested off-Windows);
    # the orchestration is tested with injected inject/is_alive/instances/list_fn.
    _ALIVE = staticmethod(lambda pid: True)

    def test_injects_continue_plus_enter_into_each_pid(self):
        calls = []
        out = winterm.continue_instances(
            "continue",
            instances=[("claude", "22108", ""), ("claude", "35552", "")],
            inject=lambda pid, keys: calls.append((pid, keys)), is_alive=self._ALIVE,
        )
        self.assertEqual(calls, [("22108", "continue\r"), ("35552", "continue\r")])
        self.assertEqual(len(out), 2)
        self.assertIn("22108", out[0])

    def test_dry_run_lists_without_injecting(self):
        calls = []
        out = winterm.continue_instances(
            "continue", instances=[("claude", "1")],
            inject=lambda pid, keys: calls.append(pid), dry_run=True)
        self.assertEqual(calls, [])
        self.assertEqual(len(out), 1)

    def test_uses_list_fn_when_instances_not_given(self):
        out = winterm.continue_instances(
            "continue", list_fn=lambda timeout: [("claude", "7")],
            inject=lambda pid, keys: None, is_alive=self._ALIVE)
        self.assertEqual(len(out), 1)
        self.assertIn("pid 7", out[0])

    def test_dead_pid_skipped_without_injecting(self):
        # a session that exited between listing and now -> skipped quietly (the
        # pid_alive recheck narrows the TOCTOU window before AttachConsole)
        injected = []
        out = winterm.continue_instances(
            "continue", instances=[("claude", "1"), ("claude", "2")],
            inject=lambda pid, keys: injected.append(pid),
            is_alive=lambda pid: pid == 2)  # is_alive sees int(pid); pid 1 has exited
        self.assertEqual(injected, ["2"])   # inject receives the original pid value
        self.assertEqual(len(out), 1)
        self.assertIn("pid 2", out[0])

    def test_partial_failure_returns_successes_and_surfaces_warning(self):
        # inject raising (e.g. attach denied) is isolated; the others still resume AND
        # the failure is surfaced (logged), not silently dropped — else a paused session
        # is left with no signal to retry.
        def inject(pid, keys):
            if pid == "1":
                raise RuntimeError("attach failed")
        with self.assertLogs("claude-continue", level="WARNING") as cm:
            out = winterm.continue_instances(
                "continue", instances=[("claude", "1"), ("claude", "2")], inject=inject, is_alive=self._ALIVE)
        self.assertEqual(len(out), 1)
        self.assertIn("pid 2", out[0])
        self.assertTrue(any("failed to resume" in m and "1 of 2" in m for m in cm.output))

    def test_total_failure_raises(self):
        def inject(pid, keys):
            raise RuntimeError("attach failed")
        with self.assertRaises(RuntimeError):
            winterm.continue_instances(
                "continue", instances=[("claude", "1")], inject=inject, is_alive=self._ALIVE)

    def test_no_instances_returns_empty(self):
        self.assertEqual(winterm.continue_instances("continue", instances=[]), [])

    def test_skip_dirs_leaves_matching_session_untouched(self):
        # the "that terminal is doing its own thing" control: a session whose cwd
        # matches skip_dirs is neither injected nor counted as acted-on.
        injected = []
        out = winterm.continue_instances(
            "continue",
            instances=[("claude", "1", "D:\\koodaamista\\HRManager\\"),
                       ("claude", "2", "D:\\koodaamista\\claude-continue\\")],
            inject=lambda pid, keys: injected.append(pid), is_alive=self._ALIVE,
            skip_dirs=["HRManager"])
        self.assertEqual(injected, ["2"])
        self.assertEqual(len(out), 1)
        self.assertIn("pid 2", out[0])

    def test_skip_dirs_honored_in_dry_run(self):
        out = winterm.continue_instances(
            "continue", instances=[("claude", "1", "D:\\x\\HRManager")],
            inject=lambda pid, keys: None, dry_run=True, skip_dirs=["HRManager"])
        self.assertEqual(out, [])

    def test_unknown_cwd_still_continued_despite_skip_dirs(self):
        # bias toward resuming: a session whose cwd couldn't be read (or a legacy
        # 2-tuple with no cwd at all) is never silently dropped by skip_dirs.
        injected = []
        out = winterm.continue_instances(
            "continue", instances=[("claude", "1", ""), ("claude", "2")],
            inject=lambda pid, keys: injected.append(pid), is_alive=self._ALIVE,
            skip_dirs=["HRManager"])
        self.assertEqual(injected, ["1", "2"])
        self.assertEqual(len(out), 2)

    def test_label_names_the_working_folder(self):
        out = winterm.continue_instances(
            "continue", instances=[("claude", "1", "D:\\koodaamista\\HRManager\\")],
            inject=lambda pid, keys: None, is_alive=self._ALIVE)
        self.assertIn("HRManager", out[0])


class TestSendKeysTypesOnlyIntoTheTarget(unittest.TestCase):
    """SendKeys types into whatever window is in front; AppActivate can pick another
    window, be refused the foreground, or lose it to a click during the pause."""

    def test_the_one_matching_window_is_found_then_compared_right_before_typing(self):
        # Order matters: find the single match, activate, then compare the foreground
        # HANDLE with it, then type — and nothing types on the way out of a refusal.
        script = winterm.build_script("continue", "Windows Terminal")
        steps = ["$hits = @([CC.Fg]::Find($want))", "if ($hits.Count -eq 0)",
                 "if ($hits.Count -gt 1)", "$w.AppActivate($want)",
                 "$fg = [CC.Fg]::GetForegroundWindow()",
                 "if ($fg -ne $hits[0] -or [CC.Fg]::Title($fg) -cne $seen -or -not [CC.Fg]::Match($seen, $want))",
                 "$w.SendKeys("]
        at = [script.index(step) for step in steps]
        self.assertEqual(at, sorted(at))
        self.assertEqual(script.count("SendKeys("), 1)
        compare = script[at[5]:at[6]]
        self.assertIn("exit 4", compare)
        self.assertIn("exit 3", script[at[2]:at[3]])  # two windows match: refuse

    def test_matching_is_the_rule_appactivate_uses(self):
        helper = winterm._FG_HELPER
        for rule in ("t.Equals(w,", "t.StartsWith(w,", "t.EndsWith(w,", "IsWindowVisible(h)"):
            self.assertIn(rule, helper)

    def test_no_double_quote_goes_on_the_command_line(self):
        # WSL interop rebuilds the Windows command line and may not keep embedded
        # quotes; then Add-Type fails and every SendKeys fire fails.
        for script in (winterm.build_script("continue", "Windows Terminal"),
                       winterm.build_window_titles_script()):
            self.assertNotIn('"', script)
        self.assertIn('"user32.dll"', winterm._FG_HELPER)

    def test_titles_are_read_whole_not_cut_at_a_fixed_length(self):
        # Two tabs whose titles shared their first 511 characters passed the exact
        # check for each other when every read stopped there.
        helper = winterm._FG_HELPER
        self.assertIn("GetWindowTextLength(h) + 2", helper)
        # a read that fills the buffer may be cut: read again, else no title at all
        self.assertIn("if (GetWindowText(h, s, n) < n - 1) return s.ToString();", helper)
        self.assertIn("return String.Empty;", helper)
        self.assertNotIn("StringBuilder(512)", helper)

    def test_the_title_in_the_check_is_quoted_like_the_activation(self):
        script = winterm.build_script("continue", "it's mine")
        self.assertIn("$want = ('it''s mine')", script)

    def test_a_typographic_apostrophe_does_not_end_the_string(self):
        # PowerShell reads ’ as a single quote: undoubled, "user’s" ended the string.
        script = winterm.build_script("don’t stop", "Fix user’s login")
        self.assertIn("$want = ('Fix user’’s login')", script)
        self.assertEqual(winterm._ps_quote("a‘b‚c‛d'e"), "a‘‘b‚‚c‛‛d''e")

    def test_double_quotes_in_a_title_or_the_text_stay_off_the_command_line(self):
        script = winterm.build_script('say "go"', 'the "main" tab')
        self.assertNotIn('"', script)
        self.assertIn("$want = ('the ' + [string][char]34 + 'main' + [string][char]34 + ' tab')",
                      script)

    def test_doctor_probe_matches_a_title_ending_with_the_target(self):
        self.assertEqual(winterm.count_matching_windows(
            "Windows Terminal", ["proj - Windows Terminal", "Notepad"]), 1)

    def test_the_title_seen_must_still_match_the_target(self):
        script = winterm.build_script("continue", "Claude")
        self.assertLess(script.index("-not [CC.Fg]::Match($seen, $want)"),
                        script.index("$w.SendKeys("))


class TestRecycledPidIsNotTypedInto(unittest.TestCase):
    """A session can exit between listing and injection, and Windows can give its pid
    to another console process; pid_alive alone then says alive."""

    def test_the_listing_carries_each_process_creation_time(self):
        found = winterm.parse_instances(
            '4100\t1\t50000000\tclaude.exe\t"C:\\bin\\claude.exe"\n')
        self.assertEqual(found[0].started, 50000000)

    def test_the_same_process_matches_within_wmi_precision(self):
        self.assertTrue(winterm._same_start(50000000, 50000007))

    def test_a_process_created_a_millisecond_later_does_not(self):
        self.assertFalse(winterm._same_start(50000000, 50010000))

    def test_unknown_on_either_side_keeps_the_session(self):
        self.assertTrue(winterm._same_start(5, None))
        self.assertTrue(winterm._same_start(None, 1))

    def test_the_real_check_skips_a_pid_now_held_by_a_later_process(self):
        # Through the production comparator and the OS lookup it asks, not a stand-in:
        # 4100 was listed created at 11, and now belongs to a process created at 99.
        injected = []
        starts = {4100: 99 * 10**7, 4200: 22}
        with mock.patch.object(winterm, "still_the_listed_process",
                               _support.REAL_STILL_THE_LISTED_PROCESS), \
             mock.patch("claude_continue.winterm.osenv.process_start_time",
                        side_effect=lambda pid: starts[pid]):
            winterm.continue_instances(
                "continue", instances=[winterm.Instance("claude", "4100", "", 11),
                                       winterm.Instance("claude", "4200", "", 22)],
                inject=lambda pid, keys: injected.append(pid), is_alive=lambda pid: True)
        self.assertEqual(injected, ["4200"])

    def test_continue_instances_checks_each_target_against_its_own_listing(self):
        # Not against whatever another thread listed last: the GUI polls concurrently.
        seen, injected = [], []

        def same(pid, listed):
            seen.append((pid, listed))
            return pid != "4100"

        out = winterm.continue_instances(
            "continue", instances=[winterm.Instance("claude", "4100", "", 11),
                                   winterm.Instance("claude", "4200", "", 22)],
            inject=lambda pid, keys: injected.append(pid), is_alive=lambda pid: True,
            same_process=same)
        self.assertEqual(seen, [("4100", 11), ("4200", 22)])
        self.assertEqual(injected, ["4200"])
        self.assertEqual(len(out), 1)


class TestSendKeystroke(unittest.TestCase):
    def test_dry_run_sends_nothing(self):
        out = winterm.send_keystroke("continue", window_title="WT", dry_run=True)
        self.assertEqual(len(out), 1)
        self.assertIn("continue", out[0])
        self.assertIn("WT", out[0])

    def test_success_returns_label(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("claude_continue.winterm._powershell_bin", return_value="powershell"), \
             mock.patch("claude_continue.winterm.subprocess.run", return_value=ok):
            out = winterm.send_keystroke("continue", window_title="WT")
        self.assertTrue(out and "WT" in out[0])

    def test_nonzero_exit_raises(self):
        fail = subprocess.CompletedProcess([], 1, "", "window not found")
        with mock.patch("claude_continue.winterm._powershell_bin", return_value="powershell"), \
             mock.patch("claude_continue.winterm.subprocess.run", return_value=fail):
            with self.assertRaises(RuntimeError):
                winterm.send_keystroke("continue")


class TestSubprocessStdinHardening(unittest.TestCase):
    """Every PowerShell call from the GUI must redirect stdin to DEVNULL. A windowed
    app's STDIN handle can be left invalid by the console-injection fire
    (AttachConsole/FreeConsole), and inheriting it makes CreateProcess fail with
    "[WinError 6] The handle is invalid" — silently breaking the instance/ccusage
    polls for the rest of the session."""

    def _captured_kwargs(self, call):
        seen = {}

        def fake_run(*a, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess([], 0, "", "")

        with mock.patch("claude_continue.winterm._powershell_bin", return_value="powershell"), \
             mock.patch("claude_continue.winterm.subprocess.run", fake_run):
            call()
        return seen

    def test_run_instances_redirects_stdin(self):
        self.assertEqual(self._captured_kwargs(lambda: winterm._run_instances(5)).get("stdin"),
                         subprocess.DEVNULL)

    def test_run_window_titles_redirects_stdin(self):
        self.assertEqual(self._captured_kwargs(lambda: winterm._run_window_titles(5)).get("stdin"),
                         subprocess.DEVNULL)

    def test_window_titles_come_as_utf8_whatever_the_code_page(self):
        # One title outside the console code page ("Müller…" under cp1252 vs cp850)
        # raised UnicodeDecodeError, and the doctor then skipped the check silently.
        kw = self._captured_kwargs(lambda: winterm._run_window_titles(5))
        self.assertEqual((kw.get("encoding"), kw.get("errors")), ("utf-8", "replace"))
        self.assertIn("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
                      winterm.build_window_titles_script())

    def test_send_keystroke_redirects_stdin(self):
        self.assertEqual(
            self._captured_kwargs(lambda: winterm.send_keystroke("continue", window_title="WT")).get("stdin"),
            subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
