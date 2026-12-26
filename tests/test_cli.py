# SPDX-License-Identifier: GPL-3.0-or-later
"""Command line tests. Everything is faked: no mailbox, no network, no real Desktop or home folder."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cleanup import cli
from cleanup.mail_imap import MailError
from cleanup.models import ApplyResult, LabelAction, Move, Report, Rules, TrashAction
from cleanup.rules import RulesError
from cleanup.safety import SafetyError, account_fingerprint
from cleanup.undo import UndoError, UndoLog
from tests import shell_quoted

# Distinctive on purpose: if it ever shows up in output the assertions below catch it.
FAKE_PASSWORD = "Zq7-fake-app-password-0451"
DRY_RUN = "Dry run: nothing was changed. Add --apply to do it."
TRASHED = "Moved to Trash (recoverable). Nothing was permanently deleted."
REPO_ROOT = Path(__file__).resolve().parent.parent

LABELS = [
    LabelAction(1, "INBOX", "Bot/Receipts", "shop@example.com", "Your order"),
    LabelAction(2, "INBOX", "Bot/Newsletters", "news@example.org", "Weekly news"),
]
TRASH = [
    TrashAction(10, "INBOX", "deals@example.com", "50% off", "promotion", "<a@example.com>"),
    TrashAction(11, "INBOX", "news@example.org", "Weekly news", "newsletter", "<b@example.com>"),
    TrashAction(12, "INBOX", "news@example.org", "Weekly news 2", "newsletter", "<c@example.com>"),
]


def make_session_class(is_gmail=True, scan_error=None, failed=(), folder_total=4, candidates=4):
    """A stand-in for mail_imap.MailSession that records what the command line asks of it.
    `folder_total` is what folder_size reports, `candidates` the server's count for the trash search
    (scan_trash_candidates "reads" 4 of them, like scan() reads 4 messages)."""

    class FakeSession:
        connected_with = []   # credentials of every connect()
        instances = []
        connect_error = None

        def __init__(self):
            self.is_gmail = is_gmail
            self.closed = False
            self.scanned_with = []
            self.labels_applied = []
            self.trash_applied = []
            self.undone = []
            FakeSession.instances.append(self)

        @classmethod
        def connect(cls, creds, **kwargs):
            cls.connected_with.append(creds)
            if cls.connect_error is not None:
                raise cls.connect_error
            return cls()

        def scan(self, rules):
            self.scanned_with.append(rules)
            if scan_error is not None:
                raise scan_error
            return ["message-placeholder"] * 4

        def scan_trash_candidates(self, rules, now=None):
            self.scanned_with.append(rules)
            if scan_error is not None:
                raise scan_error
            return ["message-placeholder"] * 4, candidates

        def folder_size(self, rules):
            return folder_total

        def trash_candidate_uids(self, rules, now=None):
            return list(range(1, candidates + 1))

        def _apply(self, actions, log, record):
            record.append(list(actions))
            for action in actions:
                log.add({"uid": action.uid, "folder": action.folder})
            log.save()
            return ApplyResult(done=len(actions) - len(failed), failed=list(failed))

        def apply_labels(self, actions, log):
            return self._apply(actions, log, self.labels_applied)

        def apply_trash(self, actions, log):
            return self._apply(actions, log, self.trash_applied)

        def undo(self, log):
            self.undone.append(log)
            return ApplyResult(done=len(log.entries))

        def close(self):
            self.closed = True

    return FakeSession


class CliTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "cleanup-home"
        self.rules = Rules()
        self.rules_calls = []

        # Nearly empty environment: no CLEANUP_IMAP_* variable of the person running the tests can leak in.
        # A throwaway home, so the real one is never used; SYSTEMROOT is needed to start Python on Windows.
        user_home = self.root / "user-home"
        user_home.mkdir()
        environment = {"CLEANUP_HOME": str(self.home), "HOME": str(user_home), "USERPROFILE": str(user_home)}
        if "SYSTEMROOT" in os.environ:
            environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        self.start(mock.patch.dict(os.environ, environment, clear=True))
        self.session_class = make_session_class()
        self.start(mock.patch("cleanup.cli.MailSession", self.session_class))
        self.start(mock.patch("cleanup.cli.load_rules", side_effect=self.fake_load_rules))
        self.start(mock.patch("cleanup.cli.plan_labels", side_effect=self.fake_plan_labels))
        self.start(mock.patch("cleanup.cli.plan_trash", side_effect=self.fake_plan_trash))
        self.start(mock.patch("cleanup.cli.build_report",
                              side_effect=lambda msgs, rules: Report(len(msgs), [], [], [], 0, 0)))
        self.format_report_calls = []
        self.start(mock.patch("cleanup.cli.format_report", side_effect=self.fake_format_report))
        self.label_plan = list(LABELS)
        self.trash_plan = (list(TRASH), len(TRASH))
        self.planned_rules = []
        self.move_modes = []

    def start(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def fake_format_report(self, report, older_than_days=None):
        self.format_report_calls.append((report, older_than_days))
        return "REPORT TEXT %d" % report.total_scanned

    def fake_load_rules(self, path):
        self.rules_calls.append(path)
        return self.rules

    def fake_plan_labels(self, msgs, rules, move_mode=False):
        self.planned_rules.append(rules)
        self.move_modes.append(move_mode)
        return list(self.label_plan)

    def fake_plan_trash(self, msgs, rules):
        self.planned_rules.append(rules)
        return self.trash_plan

    def run_cli(self, *argv, tty=False):
        """Run main(argv). Returns (exit code, stdout, stderr). Also checks the password never leaked."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("cleanup.cli._is_tty", return_value=tty):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:  # argparse: --version, --help and usage errors
                code = exc.code
        self.assertNotIn(FAKE_PASSWORD, out.getvalue())
        self.assertNotIn(FAKE_PASSWORD, err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def write_credentials(self, name="credentials", host="imap.example.org", user="file@example.org",
                          password=FAKE_PASSWORD, port=None):
        path = self.root / name
        lines = ["# test file", "CLEANUP_IMAP_HOST=%s" % host, "CLEANUP_IMAP_USER=%s" % user,
                 "CLEANUP_IMAP_PASSWORD=%s" % password]
        if port:
            lines.append("CLEANUP_IMAP_PORT=%d" % port)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def sign_in_args(self):
        return ["--credentials", str(self.write_credentials())]

    def assert_one_line_error(self, err):
        self.assertTrue(err.startswith("cleanup: error: "), err)
        self.assertEqual(err.count("\n"), 1, err)


class ParsingTests(CliTestCase):
    def test_version(self):
        code, out, _ = self.run_cli("--version")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "cleanup 0.1.0")

    def test_module_entry_point_prints_version(self):
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        proc = subprocess.run([sys.executable, "-m", "cleanup", "--version"], capture_output=True, text=True,
                              env=env, cwd=str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "cleanup 0.1.0")

    def test_usage_errors_exit_2(self):
        for argv in (
            [],                                   # no command
            ["frobnicate"],                       # unknown command
            ["trash", "--bogus"],                 # unknown option
            ["undo"],                             # missing FILE
            ["label", "--password", "x"],         # there is deliberately no password flag
            ["trash", "--older-than", "abc"],
            ["trash", "--older-than", "0"],
            ["trash", "--older-than", "3651"],
            ["trash", "--max", "0"],
            ["trash", "--max", "5001"],
            ["report", "--port", "0"],
            ["report", "--port", "65536"],
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err)
        self.assertEqual(self.session_class.connected_with, [])

    def test_range_edges_are_accepted(self):
        for flag, value in (("--older-than", "1"), ("--older-than", "3650"), ("--max", "1"), ("--max", "5000")):
            with self.subTest(flag=flag, value=value):
                code, _, _ = self.run_cli("trash", flag, value, *self.sign_in_args())
                self.assertEqual(code, 0)

    def test_data_dir_follows_environment_and_defaults_to_home(self):
        self.assertEqual(cli.data_dir(), self.home)
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("pathlib.Path.home", return_value=self.root):
            self.assertEqual(cli.data_dir(), self.root / ".cleanup")


class MailCommandTests(CliTestCase):
    def undo_file_from(self, out):
        match = re.search(r"^Undo file: (.+)$", out, re.M)
        self.assertIsNotNone(match, out)
        return Path(match.group(1))

    def test_report_prints_and_saves_to_reports_folder(self):
        code, out, _ = self.run_cli("report", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn("REPORT TEXT 4\n", out)
        saved = list((self.home / "reports").glob("report-*.txt"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_text(encoding="utf-8"), "REPORT TEXT 4\n")
        self.assertIn(str(saved[0]), out)
        self.assertTrue(self.session_class.instances[0].closed)

    def test_two_reports_in_one_second_do_not_overwrite(self):
        with mock.patch("cleanup.cli.datetime") as fake_datetime:
            fake_datetime.now.return_value.strftime.return_value = "20260101-120000"
            self.run_cli("report", *self.sign_in_args())
            self.run_cli("report", *self.sign_in_args())
        self.assertEqual(len(list((self.home / "reports").glob("report-*.txt"))), 2)

    def test_label_dry_run_is_the_default_and_applies_nothing(self):
        code, out, _ = self.run_cli("label", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn(DRY_RUN + "\n", out)
        self.assertIn("Bot/Receipts", out)
        self.assertIn("Bot/Newsletters", out)
        self.assertEqual(self.session_class.instances[0].labels_applied, [])
        self.assertFalse((self.home / "undo").exists())

    def test_label_apply_calls_apply_and_prints_undo_file(self):
        code, out, _ = self.run_cli("label", "--apply", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertNotIn(DRY_RUN, out)
        self.assertEqual(self.session_class.instances[0].labels_applied, [LABELS])
        undo_file = self.undo_file_from(out)
        self.assertTrue(undo_file.is_file())
        self.assertEqual(undo_file.parent, self.home / "undo")
        self.assertTrue(undo_file.name.startswith("mail-"))
        self.assertIn("cleanup undo", out)

    def test_label_note_appears_only_on_servers_without_labels(self):
        for is_gmail, expected in ((False, True), (True, False)):
            with self.subTest(is_gmail=is_gmail):
                self.start(mock.patch("cleanup.cli.MailSession", make_session_class(is_gmail=is_gmail)))
                _, out, _ = self.run_cli("label", *self.sign_in_args())
                self.assertEqual("moved into a folder" in out, expected)

    def test_label_plan_leaves_protected_mail_out_on_servers_that_move(self):
        for is_gmail in (False, True):
            with self.subTest(is_gmail=is_gmail):
                self.move_modes.clear()
                self.start(mock.patch("cleanup.cli.MailSession", make_session_class(is_gmail=is_gmail)))
                self.run_cli("label", *self.sign_in_args())
                self.assertEqual(self.move_modes, [not is_gmail])

    def test_apply_reports_created_folders_and_skip_reasons_from_the_session(self):
        session_class = make_session_class(is_gmail=False)
        original_apply = session_class.apply_labels

        def apply_with_notes(session, actions, log):
            session.created_folders = ["Bot/Receipts", "Bot/Newsletters"]
            session.skip_reasons = [("INBOX UID 7", "now starred")]
            return original_apply(session, actions, log)

        session_class.apply_labels = apply_with_notes
        self.start(mock.patch("cleanup.cli.MailSession", session_class))
        code, out, _ = self.run_cli("label", "--apply", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn("Created mail folders: Bot/Receipts, Bot/Newsletters", out)
        self.assertIn("skipped INBOX UID 7: now starred", out)

    def test_undo_without_a_file_name_gives_a_plain_one_line_error(self):
        code, _, err = self.run_cli("undo", "")
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.assertIn("undo file", err)
        self.assertNotIn("TypeError", err)

    def test_label_max_overrides_the_rules_value_and_is_range_checked(self):
        self.run_cli("label", "--max", "7", *self.sign_in_args())
        self.assertEqual(self.planned_rules[-1].max_per_run, 7)
        self.assertEqual(self.rules.max_per_run, Rules().max_per_run)  # the loaded rules object is not changed
        code, _, err = self.run_cli("label", "--max", "0", *self.sign_in_args())
        self.assertEqual(code, 2)

    def test_nothing_to_label_never_applies(self):
        self.label_plan = []
        code, out, _ = self.run_cli("label", "--apply", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn("Nothing to label.", out)
        self.assertEqual(self.session_class.instances[0].labels_applied, [])

    def test_trash_dry_run_is_the_default_and_applies_nothing(self):
        code, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn(DRY_RUN + "\n", out)
        self.assertNotIn(TRASHED, out)
        self.assertIn("[promotion]", out)
        self.assertEqual(self.session_class.instances[0].trash_applied, [])
        self.assertFalse((self.home / "undo").exists())

    def test_trash_apply_prints_the_recoverable_line_and_undo_file(self):
        code, out, _ = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn(TRASHED + "\n", out)
        self.assertNotIn(DRY_RUN, out)
        self.assertEqual(self.session_class.instances[0].trash_applied, [TRASH])
        undo_file = self.undo_file_from(out)
        self.assertTrue(undo_file.is_file())
        self.assertIn("cleanup undo %s --user %s" % (shell_quoted(undo_file), shell_quoted("file@example.org")), out)
        self.assertTrue(self.session_class.instances[0].closed)

    def test_trash_nothing_eligible_never_applies(self):
        self.trash_plan = ([], 0)
        code, out, _ = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn("Nothing to move to Trash.", out)
        self.assertNotIn(TRASHED, out)
        self.assertEqual(self.session_class.instances[0].trash_applied, [])

    def test_trash_flags_override_the_rules_values(self):
        self.rules = Rules(older_than_days=90, max_per_run=200)
        self.run_cli("trash", "--older-than", "30", "--max", "5", *self.sign_in_args())
        planned = self.planned_rules[-1]
        self.assertEqual((planned.older_than_days, planned.max_per_run), (30, 5))
        self.assertEqual(self.session_class.instances[-1].scanned_with[0].max_per_run, 5)
        # the loaded rules object itself is not modified
        self.assertEqual((self.rules.older_than_days, self.rules.max_per_run), (90, 200))

    def test_trash_without_flags_uses_the_rules_values(self):
        self.rules = Rules(older_than_days=45, max_per_run=77)
        self.run_cli("trash", *self.sign_in_args())
        planned = self.planned_rules[-1]
        self.assertEqual((planned.older_than_days, planned.max_per_run), (45, 77))

    def test_rules_file_and_folder_flags_are_used(self):
        self.run_cli("trash", "--rules", "my-rules.json", "--folder", "Archive", *self.sign_in_args())
        self.assertEqual(self.rules_calls, [Path("my-rules.json")])
        self.assertEqual(self.session_class.instances[-1].scanned_with[0].scan_folder, "Archive")
        self.run_cli("trash", *self.sign_in_args())
        self.assertIsNone(self.rules_calls[-1])
        self.assertEqual(self.session_class.instances[-1].scanned_with[0].scan_folder, "INBOX")

    def test_cap_truncation_says_how_many_were_left(self):
        self.trash_plan = (list(TRASH), 10)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("7 more eligible messages left for the next run", out)

    def test_single_message_left_is_singular(self):
        self.trash_plan = (list(TRASH), 4)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("1 more eligible message left for the next run", out)

    def test_no_left_for_next_run_message_when_nothing_was_cut(self):
        _, out, _ = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertNotIn("next run", out)

    def test_long_plans_are_shortened_on_screen_but_fully_applied(self):
        many = [TrashAction(i, "INBOX", "n@example.com", "News %d" % i, "newsletter") for i in range(120)]
        self.trash_plan = (many, 120)
        _, out, _ = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertIn("... and 70 more", out)
        self.assertEqual(len(self.session_class.instances[0].trash_applied[0]), 120)

    def test_control_characters_in_subjects_are_not_printed(self):
        self.trash_plan = ([TrashAction(1, "INBOX", "a@example.com", "Hi \x1b[31mred\x07", "newsletter")], 1)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertIn("Hi", out)

    def test_failed_items_are_reported_and_exit_1(self):
        self.start(mock.patch("cleanup.cli.MailSession", make_session_class(failed=[("uid 11", "server said no")])))
        code, out, err = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(code, 1)
        self.assertIn("uid 11", err)
        self.assertIn("server said no", err)
        self.assertIn("Undo file:", out)

    def test_failure_text_is_scrubbed_of_the_password(self):
        leaky = ("uid 5", "rejected %s" % FAKE_PASSWORD)
        self.start(mock.patch("cleanup.cli.MailSession", make_session_class(failed=[leaky])))
        code, _, err = self.run_cli("label", "--apply", *self.sign_in_args())  # run_cli asserts no leak
        self.assertEqual(code, 1)
        self.assertIn("***", err)


class CredentialTests(CliTestCase):
    def connected(self):
        self.assertEqual(len(self.session_class.connected_with), 1)
        return self.session_class.connected_with[0]

    def test_file_is_used_when_nothing_else_is_given(self):
        code, _, _ = self.run_cli("report", "--credentials", str(self.write_credentials(port=1993)))
        self.assertEqual(code, 0)
        creds = self.connected()
        self.assertEqual((creds.host, creds.username, creds.password, creds.port),
                         ("imap.example.org", "file@example.org", FAKE_PASSWORD, 1993))

    def test_default_credentials_file_in_the_data_dir_is_used(self):
        self.home.mkdir(parents=True)
        default = self.write_credentials(host="default.example.org")
        default.replace(self.home / "credentials")
        code, _, _ = self.run_cli("report")
        self.assertEqual(code, 0)
        self.assertEqual(self.connected().host, "default.example.org")

    def test_environment_beats_file(self):
        os.environ.update({"CLEANUP_IMAP_HOST": "env.example.com", "CLEANUP_IMAP_USER": "env@example.com",
                           "CLEANUP_IMAP_PORT": "1143"})
        self.run_cli("report", *self.sign_in_args())
        creds = self.connected()
        self.assertEqual((creds.host, creds.username, creds.port), ("env.example.com", "env@example.com", 1143))
        self.assertEqual(creds.password, FAKE_PASSWORD)  # only the file had it

    def test_flags_beat_environment_and_file(self):
        os.environ.update({"CLEANUP_IMAP_HOST": "env.example.com", "CLEANUP_IMAP_USER": "env@example.com",
                           "CLEANUP_IMAP_PORT": "1143"})
        self.run_cli("report", "--host", "flag.example.net", "--user", "flag@example.net", "--port", "2993",
                     *self.sign_in_args())
        creds = self.connected()
        self.assertEqual((creds.host, creds.username, creds.port), ("flag.example.net", "flag@example.net", 2993))

    def test_password_from_environment_beats_file(self):
        os.environ["CLEANUP_IMAP_PASSWORD"] = FAKE_PASSWORD + "-from-env"
        code, _, _ = self.run_cli("report", *self.sign_in_args())  # run_cli also checks nothing was printed
        self.assertEqual(code, 0)
        self.assertEqual(self.connected().password, FAKE_PASSWORD + "-from-env")

    def test_prompts_are_used_only_on_a_terminal_and_last(self):
        with mock.patch("builtins.input", return_value="typed@example.com") as ask, \
                mock.patch("getpass.getpass", return_value=FAKE_PASSWORD) as ask_password:
            code, _, _ = self.run_cli("report", "--host", "imap.example.com", tty=True)
        self.assertEqual(code, 0)
        self.assertEqual(ask.call_count, 1)       # the address; the host came from the flag
        self.assertEqual(ask_password.call_count, 1)
        creds = self.connected()
        self.assertEqual((creds.host, creds.username, creds.password),
                         ("imap.example.com", "typed@example.com", FAKE_PASSWORD))

    def test_no_prompt_without_a_terminal(self):
        with mock.patch("builtins.input") as ask, mock.patch("getpass.getpass") as ask_password:
            code, out, err = self.run_cli("report", "--host", "imap.example.com", "--user", "me@example.com")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assert_one_line_error(err)
        ask.assert_not_called()
        ask_password.assert_not_called()
        self.assertEqual(self.session_class.connected_with, [])

    def test_missing_credentials_file_is_a_one_line_error(self):
        code, _, err = self.run_cli("report", "--credentials", str(self.root / "nope"))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.assertIn("not found", err)

    @unittest.skipIf(os.name == "nt", "file permission bits are a POSIX feature")
    def test_credentials_file_that_others_can_read_is_refused(self):
        path = self.write_credentials()
        os.chmod(path, 0o644)
        code, _, err = self.run_cli("report", "--credentials", str(path))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.assertIn("chmod 600", err)
        self.assertEqual(self.session_class.connected_with, [])

    def test_password_in_a_mail_error_is_scrubbed(self):
        self.session_class.connect_error = MailError("login failed for password %s" % FAKE_PASSWORD)
        code, _, err = self.run_cli("report", *self.sign_in_args())  # run_cli asserts the password is absent
        self.assertEqual(code, 3)
        self.assert_one_line_error(err)
        self.assertIn("***", err)


class TrashSearchMessageTests(CliTestCase):
    """What `trash`, `label` and `report` say about the WHOLE folder (the session is a stand-in)."""

    def use_session(self, **kwargs):
        self.session_class = make_session_class(**kwargs)
        self.start(mock.patch("cleanup.cli.MailSession", self.session_class))

    def test_trash_says_how_many_candidates_the_server_has_and_how_many_were_read(self):
        self.use_session(candidates=49397)
        self.rules = Rules(older_than_days=90)
        code, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn("Looked at the oldest 4 of 49397 candidates older than 90 days (the server's count).\n", out)
        self.assertLess(out.index("Looked at the oldest"), out.index("to move to Trash:"))
        self.assertNotIn("Scanned", out)

    def test_the_age_in_the_line_follows_the_flag(self):
        _, out, _ = self.run_cli("trash", "--older-than", "30", *self.sign_in_args())
        self.assertIn("candidates older than 30 days (the server's count)", out)

    def test_one_candidate_is_singular(self):
        self.use_session(candidates=1)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("of 1 candidate older than 90 days", out)

    def test_more_candidates_than_the_cap_say_so_plainly(self):
        self.use_session(candidates=500)
        self.rules = Rules(max_per_run=3)
        self.trash_plan = (list(TRASH), 3)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("496 more candidates not looked at yet; run 'cleanup trash' again after this run", out)
        self.assertNotIn("left for the next run", out)    # nothing eligible was cut

    def test_eligible_over_the_cap_still_says_left_for_the_next_run(self):
        self.use_session(candidates=4)
        self.trash_plan = (list(TRASH), 10)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("7 more eligible messages left for the next run (at most 200 per run).", out)
        self.assertNotIn("not looked at", out)

    def test_candidates_beyond_scan_limit_point_at_the_rules_file(self):
        self.use_session(candidates=9000)
        self.rules = Rules(scan_limit=2000, max_per_run=200)
        self.trash_plan = (list(TRASH), 3)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("8996 more candidates not looked at (scan_limit is 2000); raise it in a rules file", out)

    def test_nothing_eligible_among_the_candidates_says_why(self):
        for is_gmail, expected in ((True, "labelled, a receipt"), (False, "not a newsletter")):
            with self.subTest(is_gmail=is_gmail):
                self.use_session(is_gmail=is_gmail, candidates=4)
                self.trash_plan = ([], 0)
                code, out, _ = self.run_cli("trash", "--apply", *self.sign_in_args())
                self.assertEqual(code, 0)
                self.assertIn("Nothing to move to Trash.", out)
                self.assertIn("None of the oldest 4 candidates can be moved", out)
                self.assertIn("protected", out)
                self.assertIn(expected, out)
                self.assertNotIn("scan_limit", out)    # everything was looked at
                self.assertEqual(self.session_class.instances[0].trash_applied, [])

    def test_nothing_eligible_and_more_candidates_unread_mentions_scan_limit(self):
        self.use_session(candidates=5000)
        self.rules = Rules(scan_limit=2000)
        self.trash_plan = ([], 0)
        _, out, _ = self.run_cli("trash", *self.sign_in_args())
        self.assertIn("Raise scan_limit (now 2000) in a rules file to look at more of them.", out)

    def test_no_candidates_at_all(self):
        for is_gmail, where in ((True, "Gmail: category Promotions"), (False, "any message")):
            with self.subTest(is_gmail=is_gmail):
                self.use_session(is_gmail=is_gmail, candidates=0)
                self.trash_plan = ([], 0)
                _, out, _ = self.run_cli("trash", *self.sign_in_args())
                self.assertIn("Looked at the oldest 4 of 0 candidates older than 90 days", out)
                self.assertIn("Nothing to move to Trash.", out)
                self.assertIn("The server has no messages in INBOX older than 90 days that match the trash search (%s)."
                              % where, out)
                self.assertNotIn("None of the oldest", out)

    def test_trash_uses_the_candidate_search_not_the_newest_scan(self):
        calls = []

        class Session(make_session_class()):
            def scan(self, rules):
                calls.append("scan")
                return super().scan(rules)

            def scan_trash_candidates(self, rules, now=None):
                calls.append("scan_trash_candidates")
                return super().scan_trash_candidates(rules, now)

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(calls, ["scan_trash_candidates"])

    def test_report_gets_the_whole_folder_numbers_and_the_age(self):
        self.use_session(folder_total=82530, candidates=49397)
        self.rules = Rules(older_than_days=45)
        code, out, _ = self.run_cli("report", *self.sign_in_args())
        self.assertEqual(code, 0)
        report, older_than_days = self.format_report_calls[-1]
        self.assertEqual((report.inbox_total, report.trash_candidates, older_than_days), (82530, 49397, 45))

    def test_report_survives_the_two_extra_calls_failing(self):
        class Session(make_session_class()):
            def folder_size(self, rules):
                raise MailError("folder_size refused")

            def trash_candidate_uids(self, rules, now=None):
                raise MailError("search refused")

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        code, out, err = self.run_cli("report", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("REPORT TEXT 4", out)
        report, _ = self.format_report_calls[-1]
        self.assertEqual((report.inbox_total, report.trash_candidates), (0, None))
        self.assertEqual(len(list((self.home / "reports").glob("report-*.txt"))), 1)

    def test_report_survives_one_extra_call_failing(self):
        class Session(make_session_class(folder_total=900, candidates=7)):
            def trash_candidate_uids(self, rules, now=None):
                raise MailError("search refused")

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        self.run_cli("report", *self.sign_in_args())
        report, _ = self.format_report_calls[-1]
        self.assertEqual((report.inbox_total, report.trash_candidates), (900, None))

    def test_label_says_it_only_looked_at_the_newest_messages(self):
        self.use_session(folder_total=82530)
        code, out, _ = self.run_cli("label", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertIn("Looked at the newest 4 of 82530 messages.\n", out)
        self.assertIn("Scanned 4 messages in INBOX.", out)

    def test_label_says_nothing_extra_when_it_saw_everything(self):
        for total in (4, 3, 0):
            with self.subTest(total=total):
                self.use_session(folder_total=total)
                _, out, _ = self.run_cli("label", *self.sign_in_args())
                self.assertNotIn("Looked at the newest", out)

    def test_label_is_unchanged_when_the_folder_size_is_unknown(self):
        class Session(make_session_class()):
            def folder_size(self, rules):
                raise MailError("refused")

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        code, out, _ = self.run_cli("label", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertNotIn("Looked at", out)
        self.assertIn("Bot/Receipts", out)


class ErrorTests(CliTestCase):
    def test_mail_error_exits_3(self):
        self.session_class.connect_error = MailError("Sign-in failed. Check the address and app password.")
        for command in ("report", "label", "trash"):
            with self.subTest(command=command):
                code, out, err = self.run_cli(command, *self.sign_in_args())
                self.assertEqual(code, 3)
                self.assertEqual(out, "")
                self.assert_one_line_error(err)
                self.assertIn("Sign-in failed", err)

    def test_session_is_closed_when_the_scan_fails(self):
        session_class = make_session_class(scan_error=MailError("connection dropped"))
        self.start(mock.patch("cleanup.cli.MailSession", session_class))
        code, _, err = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(code, 3)
        self.assert_one_line_error(err)
        self.assertTrue(session_class.instances[0].closed)
        self.assertEqual(session_class.instances[0].trash_applied, [])

    def test_user_mistakes_exit_1_with_one_line(self):
        for exc in (SafetyError("Refusing to touch your home folder."), RulesError("Unknown rules key: nope"),
                    UndoError("Undo file is damaged.")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch("cleanup.cli.load_rules", side_effect=exc):
                    code, out, err = self.run_cli("label", *self.sign_in_args())
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assert_one_line_error(err)
                self.assertIn(str(exc), err)
        self.assertEqual(self.session_class.connected_with, [])  # rules are checked before signing in

    def test_operating_system_errors_are_one_line_too(self):
        with mock.patch("cleanup.cli.plan_desktop", side_effect=PermissionError("Permission denied: 'x'")):
            code, _, err = self.run_cli("desktop", "--path", str(self.root))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)

    def test_multi_line_error_text_is_flattened(self):
        with mock.patch("cleanup.cli.load_rules", side_effect=RulesError("first\nsecond\n  at line 3")):
            code, _, err = self.run_cli("report", *self.sign_in_args())
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)


class DesktopTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.target = self.root / "Desktop"
        self.target.mkdir()
        self.moves = [Move(self.target / "a.pdf", self.target / "Sorted" / "Documents" / "a.pdf", "Documents"),
                      Move(self.target / "b.png", self.target / "Sorted" / "Images" / "b.png", "Images")]
        self.plan = self.start(mock.patch("cleanup.cli.plan_desktop", side_effect=lambda folder, rules: self.moves))
        self.default_path = self.start(mock.patch("cleanup.cli.default_desktop_path", return_value=self.target))

        def fake_apply(moves, log, **kwargs):
            for move in moves:
                log.add({"from": str(move.src), "to": str(move.dst)})
            log.save()
            return ApplyResult(done=len(moves))

        self.apply = self.start(mock.patch("cleanup.cli.apply_moves", side_effect=fake_apply))

    def test_dry_run_is_the_default_and_moves_nothing(self):
        code, out, _ = self.run_cli("desktop", "--path", str(self.target))
        self.assertEqual(code, 0)
        self.assertIn(DRY_RUN + "\n", out)
        self.assertIn("a.pdf", out)
        self.assertIn("Documents", out)
        self.apply.assert_not_called()
        self.assertFalse((self.home / "undo").exists())

    def test_apply_moves_and_prints_undo_file(self):
        code, out, _ = self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(code, 0)
        self.assertNotIn(DRY_RUN, out)
        self.apply.assert_called_once()
        moves, log = self.apply.call_args[0]
        self.assertEqual(moves, self.moves)
        self.assertEqual(log.kind, "desktop")
        self.assertIn("Undo file: %s" % log.path, out)
        self.assertTrue(log.path.is_file())
        self.assertEqual(log.path.parent, self.home / "undo")
        self.assertIn("Nothing was deleted.", out)

    def test_default_path_is_the_desktop(self):
        self.run_cli("desktop")
        self.default_path.assert_called_once()
        self.assertEqual(self.plan.call_args[0][0], self.target)

    def test_explicit_path_skips_the_default(self):
        self.run_cli("desktop", "--path", str(self.target))
        self.default_path.assert_not_called()

    def test_nothing_to_sort_never_applies(self):
        self.moves = []
        code, out, _ = self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to sort", out)
        self.apply.assert_not_called()

    def test_unsafe_folder_is_refused_with_exit_1(self):
        self.plan.side_effect = SafetyError("Refusing to sort your home folder.")
        code, out, err = self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.apply.assert_not_called()

    def test_rules_file_is_used(self):
        self.run_cli("desktop", "--path", str(self.target), "--rules", "r.json")
        self.assertEqual(self.rules_calls, [Path("r.json")])

    def test_does_not_sign_in(self):
        self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(self.session_class.connected_with, [])


class UndoTests(CliTestCase):
    def make_log(self, kind):
        log = UndoLog(kind, self.root / "logs")
        log.add({"from": "a", "to": "b"} if kind == "desktop" else {"action": "trash", "uid": 1, "folder": "INBOX"})
        return log.save()

    def test_desktop_log_restores_files_without_signing_in(self):
        path = self.make_log("desktop")
        with mock.patch("cleanup.cli.undo_run", return_value=ApplyResult(done=1)) as undo_run:
            code, out, _ = self.run_cli("undo", str(path))
        self.assertEqual(code, 0)
        undo_run.assert_called_once()
        self.assertEqual(undo_run.call_args[0][0].kind, "desktop")
        self.assertEqual(undo_run.call_args[0][0].path, path)
        self.assertIn("Restored: 1", out)
        self.assertEqual(self.session_class.connected_with, [])

    def test_mail_log_signs_in_and_undoes_through_the_session(self):
        path = self.make_log("mail")
        with mock.patch("cleanup.cli.undo_run") as undo_run:
            code, out, _ = self.run_cli("undo", str(path), *self.sign_in_args())
        self.assertEqual(code, 0)
        undo_run.assert_not_called()
        session = self.session_class.instances[0]
        self.assertEqual([log.kind for log in session.undone], ["mail"])
        self.assertTrue(session.closed)
        self.assertIn("Restored: 1", out)

    def test_mail_undo_without_credentials_fails_cleanly(self):
        path = self.make_log("mail")
        code, _, err = self.run_cli("undo", str(path))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)

    def test_missing_undo_file_exits_1(self):
        code, _, err = self.run_cli("undo", str(self.root / "missing.json"))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)

    def test_damaged_undo_file_exits_1(self):
        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        code, _, err = self.run_cli("undo", str(bad))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)

    def test_undo_failures_exit_1(self):
        path = self.make_log("desktop")
        with mock.patch("cleanup.cli.undo_run", return_value=ApplyResult(done=0, failed=[("b", "gone")])):
            code, _, err = self.run_cli("undo", str(path))
        self.assertEqual(code, 1)
        self.assertIn("gone", err)


class UndoNoticeTests(CliTestCase):
    """The undo path must be shown before the first change, and again when the apply stops half way."""

    def setUp(self):
        super().setUp()
        self.target = self.root / "Desktop"
        self.target.mkdir()
        self.moves = [Move(self.target / "a.pdf", self.target / "Sorted" / "Documents" / "a.pdf", "Documents")]
        self.start(mock.patch("cleanup.cli.plan_desktop", side_effect=lambda folder, rules: self.moves))
        self.seen_at_apply = []

    def watch_apply(self, outcome):
        def fake_apply(moves, log, **kwargs):
            self.seen_at_apply.append((log.path.is_file(), sys.stdout.getvalue()))
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return self.start(mock.patch("cleanup.cli.apply_moves", side_effect=fake_apply))

    def test_desktop_undo_path_is_printed_and_the_file_exists_before_the_first_change(self):
        self.watch_apply(ApplyResult(done=1))
        code, out, _ = self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(code, 0)
        exists, printed = self.seen_at_apply[0]
        self.assertTrue(exists)
        self.assertRegex(printed, r"Undo file: .+desktop-.+\.json")

    def test_mail_undo_path_is_printed_before_the_first_change(self):
        observed = []

        class Session(make_session_class()):
            def apply_trash(self, actions, log):
                observed.append((log.path.is_file(), sys.stdout.getvalue()))
                return super().apply_trash(actions, log)

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        code, _, _ = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(code, 0)
        self.assertTrue(observed[0][0])
        self.assertIn("Undo file: ", observed[0][1])

    def test_mail_log_records_the_account_fingerprint(self):
        self.run_cli("label", "--apply", *self.sign_in_args())
        saved = next((self.home / "undo").glob("mail-*.json"))
        meta = UndoLog.load(saved).meta
        self.assertEqual(meta["account"], account_fingerprint("imap.example.org", "file@example.org"))
        self.assertNotIn("example.org", json.dumps(meta))

    def test_interrupt_during_desktop_apply_names_the_undo_file_in_one_line(self):
        self.watch_apply(KeyboardInterrupt())
        code, out, err = self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.assertIn("Interrupted", err)
        path = re.search(r"Undo file: (\S+)", err).group(1)
        self.assertTrue(Path(path).is_file())
        self.assertIn("Undo file: %s" % path, out)
        self.assertIn("cleanup undo", err)

    def test_interrupt_during_mail_apply_says_the_last_message_may_have_moved(self):
        class Session(make_session_class()):
            def apply_trash(self, actions, log):
                raise KeyboardInterrupt()

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        code, out, err = self.run_cli("trash", "--apply", *self.sign_in_args())
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.assertIn("Interrupted", err)
        self.assertIn("may or may not", err)
        self.assertIn("Undo file: ", err)
        self.assertIn("--user %s" % shell_quoted("file@example.org"), err)

    def test_lost_connection_during_mail_apply_prints_undo_path_and_exits_3(self):
        class Session(make_session_class()):
            def apply_labels(self, actions, log):
                raise MailError("The connection to the server was lost.")

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        code, out, err = self.run_cli("label", "--apply", *self.sign_in_args())
        self.assertEqual(code, 3)
        self.assertIn("The connection to the server was lost.", err)
        self.assertIn("may or may not", err)
        match = re.search(r"Undo file: (\S+)", err)
        self.assertTrue(Path(match.group(1)).is_file())
        self.assertIn("Undo file: %s" % match.group(1), out)

    def test_any_other_error_during_apply_also_prints_the_undo_path(self):
        self.watch_apply(RuntimeError("disk exploded"))
        code, out, err = self.run_cli("desktop", "--path", str(self.target), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("Undo file: ", err)
        self.assertIn("cleanup: error: RuntimeError: disk exploded", err)
        self.assertNotIn("may or may not", err)

    def test_mail_undo_hint_includes_the_address(self):
        _, out, _ = self.run_cli("label", "--apply", *self.sign_in_args())
        undo_file = re.search(r"^Undo file: (.+)$", out, re.M).group(1)
        self.assertIn("To undo, run: cleanup undo %s --user %s"
                      % (shell_quoted(undo_file), shell_quoted("file@example.org")), out)

    def test_undo_hint_quotes_paths_with_spaces(self):
        with mock.patch.dict(os.environ, {"CLEANUP_HOME": str(self.root / "with space")}):
            _, out, _ = self.run_cli("label", "--apply", *self.sign_in_args())
        undo_file = re.search(r"^Undo file: (.+)$", out, re.M).group(1)
        self.assertIn("with space", undo_file)
        quoted = shell_quoted(undo_file)
        self.assertIn(quoted[0], "'\"")  # a path with a space must be wrapped in quotes
        self.assertIn("To undo, run: cleanup undo %s --user %s" % (quoted, shell_quoted("file@example.org")), out)


class RobustnessTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.target = self.root / "Desktop"
        self.target.mkdir()
        self.moves = []
        self.start(mock.patch("cleanup.cli.plan_desktop", side_effect=lambda folder, rules: self.moves))

    def test_bidi_and_control_characters_are_replaced_in_names(self):
        evil = "invoice\u202egpj.exe"
        self.moves = [Move(self.target / evil, self.target / "Sorted" / "Other" / evil, "Other"),
                      Move(self.target / "x\x1b[31m\u2066y\u2069.txt", self.target / "Sorted" / "Other" / "z", "Other")]
        _, out, _ = self.run_cli("desktop", "--path", str(self.target))
        for char in "\u202e\u2066\u2069\x1b":
            self.assertNotIn(char, out)
        self.assertIn("invoice gpj.exe", out)

    def test_bidi_characters_are_replaced_in_mail_subjects_too(self):
        self.label_plan = [LabelAction(1, "INBOX", "Bot/Receipts", "shop@example.com", "evil\u202etxt.exe")]
        _, out, _ = self.run_cli("label", *self.sign_in_args())
        self.assertNotIn("\u202e", out)

    @unittest.skipIf(sys.platform.startswith("win"), "Windows cannot create a folder name with control characters")
    def test_nothing_to_sort_message_is_sanitised_too(self):
        weird = self.root / "Desk\x1b[2Jtop\u202e"
        weird.mkdir()
        _, out, _ = self.run_cli("desktop", "--path", str(weird))
        self.assertIn("Nothing to sort in", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\u202e", out)

    def test_dry_run_says_which_folder_is_used(self):
        _, out, _ = self.run_cli("desktop", "--path", str(self.target))
        self.assertIn("Folder: %s\n" % self.target, out)

    def test_ascii_only_stdout_does_not_crash_on_unicode_names(self):
        self.moves = [Move(self.target / "caf\u00e9 \u2603.txt", self.target / "Sorted" / "Documents" / "x", "Documents")]
        raw = io.BytesIO()
        ascii_out = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
        with contextlib.redirect_stdout(ascii_out), mock.patch("cleanup.cli._is_tty", return_value=False):
            code = cli.main(["desktop", "--path", str(self.target)])
            ascii_out.flush()
        self.assertEqual(code, 0)
        self.assertIn(b"caf? ?.txt", raw.getvalue())

    def test_unexpected_exceptions_become_one_line_without_traceback(self):
        self.start(mock.patch("cleanup.cli.plan_desktop", side_effect=ValueError("odd thing")))
        code, _, err = self.run_cli("desktop", "--path", str(self.target))
        self.assertEqual(code, 1)
        self.assert_one_line_error(err)
        self.assertIn("ValueError: odd thing", err)

    def test_the_catch_all_removes_the_password(self):
        class Session(make_session_class()):
            def scan(self, rules):
                raise RuntimeError("server said no to %s" % FAKE_PASSWORD)

        self.start(mock.patch("cleanup.cli.MailSession", Session))
        code, _, err = self.run_cli("report", *self.sign_in_args())
        self.assertEqual(code, 1)
        self.assertIn("RuntimeError: server said no to ***", err)
        self.assert_one_line_error(err)


TYPED = "hunter2-not-real"


class PasswordOptionTests(CliTestCase):
    # Not FAKE_PASSWORD: that value contains the word "password", which would trigger the help text by itself.
    HELP = ("Passwords can't be passed as options; use CLEANUP_IMAP_PASSWORD, a mode-600 credentials file, "
            "or the prompt.")

    def test_reproduction_password_value_is_never_echoed(self):
        for argv in (["report", "--password", TYPED],
                     ["report", "--password=" + TYPED],
                     ["label", "--apply", "--passw", TYPED],
                     ["trash", "--pass=" + TYPED],
                     ["desktop", "--PASSWORD", TYPED],
                     ["undo", "x.json", "--password", TYPED],
                     ["--password", TYPED, "report"],
                     ["report", "-p", TYPED],
                     ["report", "-p" + TYPED]):
            with self.subTest(argv=argv[:2]):
                code, out, err = self.run_cli(*argv)
                self.assertNotIn(TYPED, out + err)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err)
                if not any(a.startswith("-p") and not a.startswith("--") for a in argv):
                    self.assertIn(self.HELP, err)
        self.assertEqual(self.session_class.connected_with, [])

    def test_the_message_explains_what_to_do_instead(self):
        _, _, err = self.run_cli("report", "--password", TYPED)
        self.assertIn(self.HELP, err)
        self.assertNotIn(TYPED, err)

    def test_other_unknown_options_do_not_echo_their_values(self):
        _, _, err = self.run_cli("report", "--bogus", "some-private-value")
        self.assertIn("--bogus", err)
        self.assertNotIn("some-private-value", err)

    def test_a_mistyped_command_is_not_echoed(self):
        _, _, err = self.run_cli("some-private-value")
        self.assertNotIn("some-private-value", err)

    def test_abbreviated_options_are_not_accepted(self):
        self.moves = [Move(Path("a"), Path("b"), "Other")]
        for argv in (["desktop", "--ap"], ["desktop", "--pat", "x"], ["trash", "--older", "5"], ["report", "--cred", "x"]):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertNotIn("ambiguous", err)

    def test_the_parsers_all_disable_abbreviations(self):
        parser = cli.build_parser()
        self.assertFalse(parser.allow_abbrev)
        for sub in parser._subparsers._group_actions[0].choices.values():
            self.assertFalse(sub.allow_abbrev)


class TildeTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.start(mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}))
        (self.root / "Desk").mkdir()

    def test_path_is_expanded(self):
        plan = self.start(mock.patch("cleanup.cli.plan_desktop", return_value=[]))
        self.run_cli("desktop", "--path", "~/Desk")
        self.assertEqual(plan.call_args[0][0], self.root / "Desk")

    def test_rules_and_credentials_are_expanded(self):
        self.write_credentials(name="cred")
        self.run_cli("report", "--credentials", "~/cred", "--rules", "~/my-rules.json")
        self.assertEqual(self.rules_calls, [self.root / "my-rules.json"])
        self.assertEqual(self.session_class.connected_with[0].host, "imap.example.org")

    def test_undo_file_is_expanded(self):
        log = UndoLog("desktop", self.root / "logs")
        log.save()
        with mock.patch("cleanup.cli.undo_run", return_value=ApplyResult()) as undo_run:
            code, _, _ = self.run_cli("undo", "~/logs/" + log.path.name)
        self.assertEqual(code, 0)
        self.assertEqual(undo_run.call_args[0][0].path, log.path)


class CredentialsFileThroughCliTests(CliTestCase):
    def test_unknown_key_is_reported_with_its_name_only(self):
        path = self.root / "creds"
        path.write_text("CLEANUP_IMAP_USER=me@example.org\nCLEANUP_PASSWORD=%s\n" % FAKE_PASSWORD, encoding="utf-8")
        os.chmod(path, 0o600)
        code, _, err = self.run_cli("report", "--credentials", str(path))
        self.assertEqual(code, 1)
        self.assertIn("CLEANUP_PASSWORD", err)
        self.assert_one_line_error(err)

    def test_byte_order_mark_and_export_are_accepted(self):
        path = self.root / "creds"
        path.write_bytes(("\ufeffexport CLEANUP_IMAP_USER=me@example.org\nexport CLEANUP_IMAP_HOST=h.example.org\n"
                          "export CLEANUP_IMAP_PASSWORD=%s\n" % FAKE_PASSWORD).encode("utf-8"))
        os.chmod(path, 0o600)
        code, _, _ = self.run_cli("report", "--credentials", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(self.session_class.connected_with[0].username, "me@example.org")


class UndoLogReplayTests(CliTestCase):
    def test_an_undo_file_that_was_already_used_is_refused_for_both_kinds(self):
        for kind in ("desktop", "mail"):
            with self.subTest(kind=kind):
                log = UndoLog(kind, self.root / "logs")
                log.save()
                log.mark_undone()
                code, _, err = self.run_cli("undo", str(log.path), *self.sign_in_args())
                self.assertEqual(code, 1)
                self.assertIn("already used", err)
        self.assertEqual(self.session_class.connected_with, [])


class EndToEndTests(unittest.TestCase):
    """The real program in a subprocess, on a real temp folder: nothing is faked."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.desk = self.root / "desk"
        self.desk.mkdir()
        self.rules = self.root / "rules.json"
        self.rules.write_text('{"recent_minutes": 0}', encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("CLEANUP_")}
        self.env.update(PYTHONPATH=str(REPO_ROOT / "src"), PYTHONIOENCODING="ascii", HOME=str(self.home),
                        USERPROFILE=str(self.home), CLEANUP_HOME=str(self.home / ".cleanup"))

    def run_main(self, *argv):
        return subprocess.run([sys.executable, "-m", "cleanup"] + list(argv), capture_output=True, env=self.env,
                              cwd=str(self.root), timeout=120)

    def tree(self):
        return sorted(str(p.relative_to(self.desk)) for p in self.desk.rglob("*"))

    def test_reproduction_unicode_file_names_with_ascii_output(self):
        # Before the fix this died with UnicodeEncodeError while printing the plan.
        (self.desk / "caf\u00e9 \u2603.txt").write_bytes(b"hi")
        result = self.run_main("desktop", "--path", str(self.desk), "--rules", str(self.rules))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertIn(b"caf? ?.txt", result.stdout)

    def test_apply_and_undo_round_trip_with_unicode_names(self):
        (self.desk / "caf\u00e9 \u2603.txt").write_bytes(b"hi")
        (self.desk / "photo.png").write_bytes(b"png")
        before = self.tree()
        applied = self.run_main("desktop", "--path", str(self.desk), "--rules", str(self.rules), "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertNotEqual(self.tree(), before)
        text = applied.stdout.decode("ascii")
        undo_path = re.search(r"^Undo file: (.+)$", text, re.M).group(1).strip()  # Windows ends lines with \r\n
        self.assertTrue(Path(undo_path).is_file())
        undone = self.run_main("undo", undo_path)
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertEqual(self.tree(), before)
        again = self.run_main("undo", undo_path)
        self.assertEqual(again.returncode, 1)
        self.assertIn(b"already used", again.stderr)

    def test_password_option_is_refused_by_the_real_program(self):
        result = self.run_main("report", "--password", "hunter2-not-real")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(b"hunter2-not-real", result.stderr)
        self.assertIn(b"CLEANUP_IMAP_PASSWORD", result.stderr)

    def test_home_folder_is_refused_by_the_real_program(self):
        result = self.run_main("desktop", "--path", str(self.home))
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"home folder", result.stderr)


if __name__ == "__main__":
    unittest.main()
