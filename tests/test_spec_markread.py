# SPDX-License-Identifier: GPL-3.0-or-later
"""Spec-style tests for `cleanup markread`, written from the feature brief (the REQUIRED BEHAVIOUR list) and from the
README and docs/DESIGN.md, not from the implementation: they use the command line, FakeIMAP and the undo file, and
look at the exact lines the brief names.

The brief, in short: `cleanup markread [mail options] [--category NAME] [--older-than DAYS] [--max N] [--apply]`;
a dry run by default; candidates are the unread messages (Gmail: `X-GM-RAW "category:<c> is:unread older_than:<N>d"`,
other servers `UNSEEN` plus `BEFORE <date>`), oldest first, capped by --max; apply in batches of 500 with write-ahead
entries, one `UID STORE <set> +FLAGS.SILENT (\\Seen)` per batch and a proof search `UID SEARCH UID <set> UNSEEN`;
`cleanup undo` puts them back with `-FLAGS.SILENT`. No network, no real mailbox.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional, Tuple
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli
from cleanup.mail_imap import MailSession

from tests.fake_imap import PASSWORD, FakeIMAP
from tests import shell_quoted
import sys

ROOT = Path(__file__).resolve().parent.parent
DRY_RUN = "Dry run: nothing was changed. Add --apply to do it."
_REAL_CONNECT = MailSession.connect   # (before any test patches it)


class SpecCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.fake = FakeIMAP(gmail=True)
        self.now = datetime.now(timezone.utc)
        env = {"CLEANUP_HOME": str(self.home), "CLEANUP_IMAP_HOST": "imap.example.org",
               "CLEANUP_IMAP_USER": "me@example.org", "CLEANUP_IMAP_PASSWORD": PASSWORD}

        def connect(credentials: Any, **_kwargs: Any) -> MailSession:   # the real sign-in, over the fake connection
            return _REAL_CONNECT(credentials, factory=lambda host, port, timeout: self.fake)

        for patcher in (mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(cli.MailSession, "connect", side_effect=connect),
                        mock.patch("cleanup.cli._is_tty", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, count: int, days_old: int, category: str = "primary", **kwargs: Any) -> List[Any]:
        return self.fake.add_many(count, first_day=self.now - timedelta(days=days_old), step=timedelta(minutes=30),
                                  category=category, **kwargs)

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def unread(self, folder: str = "INBOX") -> List[int]:
        return [m.uid for m in self.fake.folders[folder] if "\\Seen" not in m.flags]

    def cmds(self, prefix: str) -> List[str]:
        return [c for c in self.fake.commands if c.startswith(prefix)]

    def undo_files(self) -> List[Path]:
        return sorted((self.home / "undo").glob("*.json")) if (self.home / "undo").exists() else []


class CommandLineSpecTests(SpecCase):
    def test_markread_is_a_command_with_the_documented_options(self) -> None:
        args = cli.build_parser().parse_args(["markread", "--category", "primary", "--older-than", "30", "--max", "100",
                                              "--apply", "--user", "me@example.org", "--folder", "INBOX"])
        self.assertEqual((args.category, args.older_than, args.max, args.apply), ("primary", 30, 100, True))

    def test_defaults_are_no_age_limit_and_20000(self) -> None:
        args = cli.build_parser().parse_args(["markread"])
        self.assertEqual((args.older_than, args.max, args.apply), (0, 20000, False))

    def test_ranges(self) -> None:
        for good in (["--older-than", "0"], ["--older-than", "3650"], ["--max", "1"], ["--max", "50000"]):
            cli.build_parser().parse_args(["markread"] + good)
        for bad in (["--older-than", "-1"], ["--older-than", "3651"], ["--max", "0"], ["--max", "50001"]):
            with self.subTest(bad), self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                cli.build_parser().parse_args(["markread"] + bad)
            self.assertEqual(caught.exception.code, 2)

    def test_all_five_categories_are_accepted_on_gmail(self) -> None:
        for name in ("promotions", "social", "updates", "forums", "primary"):
            with self.subTest(name):
                self.fake = FakeIMAP(gmail=True)
                self.add(2, 60, category=name)
                code, out, err = self.run_cli("markread", "--category", name)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("2", out)

    def test_a_category_is_an_error_on_a_server_that_is_not_gmail(self) -> None:
        self.fake = FakeIMAP(gmail=False)
        self.add(2, 60)
        code, _out, err = self.run_cli("markread", "--category", "primary")
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("cleanup: error: "))
        self.assertEqual(self.cmds("UID STORE"), [])
        self.assertEqual(self.unread(), [1, 2])

    def test_an_unknown_category_is_an_error(self) -> None:
        self.add(2, 60)
        code, _out, err = self.run_cli("markread", "--category", "spam")
        self.assertEqual(code, 1)
        self.assertIn("spam", err)
        self.assertEqual(self.cmds("UID"), [])


class CandidateSpecTests(SpecCase):
    def test_gmail_with_a_category_and_an_age_sends_the_exact_search(self) -> None:
        self.add(5, 100)
        self.run_cli("markread", "--category", "primary", "--older-than", "30")
        self.assertIn('UID SEARCH X-GM-RAW "category:primary is:unread older_than:30d"', self.fake.commands)

    def test_the_age_part_is_left_out_for_zero(self) -> None:
        self.add(5, 100)
        self.run_cli("markread", "--category", "primary")
        self.assertIn('UID SEARCH X-GM-RAW "category:primary is:unread"', self.fake.commands)

    def test_gmail_without_a_category(self) -> None:
        self.add(5, 100)
        self.run_cli("markread", "--older-than", "30")
        self.assertIn('UID SEARCH X-GM-RAW "is:unread older_than:30d"', self.fake.commands)
        self.run_cli("markread")
        self.assertIn("UID SEARCH UNSEEN", self.fake.commands)

    def test_other_servers_use_unseen_and_before(self) -> None:
        self.fake = FakeIMAP(gmail=False)
        self.add(5, 100)
        self.run_cli("markread", "--older-than", "30")
        searches = self.cmds("UID SEARCH")
        self.assertEqual(len(searches), 1)
        self.assertRegex(searches[0], r"^UID SEARCH UNSEEN BEFORE \d\d-(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{4}$")
        self.fake.commands.clear()
        self.run_cli("markread")
        self.assertEqual(self.cmds("UID SEARCH"), ["UID SEARCH UNSEEN"])

    def test_only_unread_mail_of_that_category_older_than_the_age_matches(self) -> None:
        self.add(10, 100)                                  # 1..10 old, primary
        self.add(4, 3)                                     # 11..14 recent, primary
        self.add(6, 100, category="promotions")            # 15..20 old, another tab
        self.fake.message("INBOX", 2).flags.add("\\Seen")  # already read
        code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30")
        self.assertEqual(code, 0)
        self.assertIn("9", out.split("match")[1].split("\n")[0])   # "... match: 9"

    def test_the_dry_run_prints_what_the_brief_lists(self) -> None:
        self.add(7, 100)
        code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--max", "5")
        self.assertEqual(code, 0)
        self.assertIn("INBOX", out)                       # the folder
        self.assertIn("primary", out)                     # the category
        self.assertIn("30", out)                          # the age
        self.assertRegex(out, r"7\b.*match|match.*\b7\b")  # how many match
        self.assertRegex(out, r"\b5 messages\b")           # how many would be marked in this run
        self.assertRegex(out, r"\b2 more\b")               # how many are left for a next run
        self.assertTrue(out.rstrip().endswith(DRY_RUN))

    def test_candidates_are_oldest_first_and_capped_by_max(self) -> None:
        self.add(30, 100)
        self.run_cli("markread", "--max", "12", "--apply")
        self.assertEqual(self.cmds("UID STORE"), ["UID STORE 1:12 +FLAGS.SILENT (\\Seen)"])
        self.assertEqual(self.unread(), list(range(13, 31)))

    def test_no_header_is_fetched(self) -> None:
        self.add(30, 100)
        self.run_cli("markread", "--apply")
        self.assertEqual(self.cmds("UID FETCH"), [])


class DryRunSpecTests(SpecCase):
    def test_a_dry_run_changes_nothing_and_writes_no_undo_file(self) -> None:
        self.add(40, 100)
        code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30")
        self.assertEqual(code, 0)
        self.assertIn(DRY_RUN, out)
        self.assertEqual(self.unread(), list(range(1, 41)))
        self.assertEqual(self.cmds("UID STORE"), [])
        self.assertEqual(self.undo_files(), [])
        self.assertFalse(self.home.exists() and any(self.home.rglob("*")))


class ApplySpecTests(SpecCase):
    def test_1203_messages_are_three_batches_of_500(self) -> None:
        self.add(1203, 100)
        code, out, err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.cmds("UID STORE"), ["UID STORE 1:500 +FLAGS.SILENT (\\Seen)",
                                                  "UID STORE 501:1000 +FLAGS.SILENT (\\Seen)",
                                                  "UID STORE 1001:1203 +FLAGS.SILENT (\\Seen)"])
        self.assertEqual([c for c in self.fake.commands if c.startswith("UID SEARCH UID")],
                         ["UID SEARCH UID 1:500 UNSEEN", "UID SEARCH UID 501:1000 UNSEEN",
                          "UID SEARCH UID 1001:1203 UNSEEN"])
        self.assertIn("Marked as read: 1203, failed: 0.", out)
        self.assertEqual(self.unread(), [])

    def test_the_summary_the_undo_file_line_and_the_undo_hint(self) -> None:
        self.add(3, 100)
        _code, out, _err = self.run_cli("markread", "--apply")
        files = self.undo_files()
        self.assertEqual(len(files), 1)
        self.assertIn("Undo file: %s" % files[0], out)
        self.assertRegex(out, r"Marked as read: 3, failed: 0\.")
        self.assertIn("cleanup undo", out)
        self.assertIn("--user %s" % shell_quoted("me@example.org"), out)

    def test_the_log_entries_have_the_documented_shape(self) -> None:
        self.add(3, 100)
        self.run_cli("markread", "--apply")
        data = json.loads(self.undo_files()[0].read_text(encoding="utf-8"))
        self.assertEqual(data["kind"], "mail")
        self.assertEqual(data["entries"], [{"action": "markread", "uid": uid, "folder": "INBOX",
                                            "uidvalidity": self.fake.uidvalidity["INBOX"], "state": "done"}
                                           for uid in (1, 2, 3)])
        self.assertIn("account", data["meta"])
        self.assertEqual(data["meta"]["uidvalidity"], {"INBOX": self.fake.uidvalidity["INBOX"]})

    def test_the_write_ahead_file_exists_before_the_first_store(self) -> None:
        self.add(600, 100)
        seen: List[Any] = []

        def hook(line: str) -> None:
            if line.startswith("UID STORE"):
                files = self.undo_files()
                seen.append((len(json.loads(files[0].read_text(encoding="utf-8"))["entries"])) if files else None)
            return None

        self.fake.fail_when = hook
        self.run_cli("markread", "--apply")
        self.assertEqual(seen, [500, 600])                # all of the batch is on disk, as pending, before its STORE

    def test_a_store_that_sets_nothing_is_retried_once_then_failed_with_exit_code_1(self) -> None:
        self.add(6, 100)
        self.fake.flag_noop_on = None
        code, out, _err = self.run_cli("markread", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("Marked as read: 0, failed: 6.", out)
        self.assertEqual(len(self.cmds("UID STORE")), 2)
        entries = json.loads(self.undo_files()[0].read_text(encoding="utf-8"))["entries"]
        self.assertEqual([e for e in entries if e["state"] == "done"], [])
        self.assertEqual(entries, [])

    def test_a_changed_uidvalidity_refuses_the_run(self) -> None:
        self.add(10, 100)
        self.fake.fail_when = lambda line: self.fake.bump_uidvalidity("INBOX") if line == 'SELECT "INBOX"' else None
        code, _out, err = self.run_cli("markread", "--apply")
        self.assertNotEqual(code, 0)
        self.assertTrue(err)
        self.assertEqual(self.cmds("UID STORE"), [])
        self.assertEqual(self.unread(), list(range(1, 11)))

    def test_nothing_is_deleted_or_moved(self) -> None:
        self.add(20, 100)
        self.fake.message("INBOX", 3).flags.add("\\Flagged")
        self.fake.message("INBOX", 4).labels.add("Taxes")
        self.run_cli("markread", "--apply")
        for line in self.fake.commands:
            self.assertFalse(line.startswith(("UID COPY", "UID MOVE", "EXPUNGE", "UID EXPUNGE", "CLOSE")), line)
        self.assertEqual(len(self.fake.folders["INBOX"]), 20)
        self.assertEqual(self.fake.folders[self.fake.trash_name], [])
        self.assertEqual(self.fake.message("INBOX", 3).flags, {"\\Seen", "\\Flagged"})
        self.assertEqual(self.fake.message("INBOX", 4).labels, {"Taxes"})

    def test_2000_messages_need_few_commands(self) -> None:
        self.add(2000, 100)
        self.run_cli("markread", "--apply")
        commands = [c for c in self.fake.commands if not c.startswith(("LOGIN", "LOGOUT"))]
        self.assertLessEqual(len(commands), 12)

    def test_the_existing_commands_still_behave(self) -> None:
        self.add(3, 100, category="promotions", unsubscribe="<mailto:u@example.org>")
        self.run_cli("markread", "--apply")
        code, out, _err = self.run_cli("trash")                 # the window of the other commands is unchanged
        self.assertEqual(code, 0)
        self.assertIn("Dry run", out)
        self.assertEqual(len(self.fake.folders["INBOX"]), 3)


class UndoSpecTests(SpecCase):
    def test_a_round_trip_restores_exactly_the_marked_messages(self) -> None:
        self.add(30, 100)                                   # 1..30 old
        self.add(5, 2)                                      # 31..35 recent
        for uid in (3, 4):
            self.fake.message("INBOX", uid).flags.add("\\Seen")   # read before the run
        self.run_cli("markread", "--category", "primary", "--older-than", "30", "--apply")
        self.assertEqual(self.unread(), [31, 32, 33, 34, 35])
        code, out, err = self.run_cli("undo", str(self.undo_files()[0]))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Restored: 28", out)
        self.assertEqual(self.unread(), [u for u in range(1, 36) if u not in (3, 4)])   # 3 and 4 stay read
        self.assertIn("UID STORE 1:2,5:30 -FLAGS.SILENT (\\Seen)", self.fake.commands)

    def test_undo_uses_batches_of_500(self) -> None:
        self.add(1203, 100)
        self.run_cli("markread", "--apply")
        before = len(self.fake.commands)
        self.run_cli("undo", str(self.undo_files()[0]))
        stores = [c for c in self.fake.commands[before:] if c.startswith("UID STORE")]
        self.assertEqual(stores, ["UID STORE 1:500 -FLAGS.SILENT (\\Seen)", "UID STORE 501:1000 -FLAGS.SILENT (\\Seen)",
                                  "UID STORE 1001:1203 -FLAGS.SILENT (\\Seen)"])

    def test_undo_refuses_a_log_from_another_account(self) -> None:
        self.add(5, 100)
        self.run_cli("markread", "--apply")
        path = self.undo_files()[0]
        data = json.loads(path.read_text(encoding="utf-8"))
        data["meta"]["account"] = "0123456789abcdef"
        path.write_text(json.dumps(data), encoding="utf-8")
        before = len(self.fake.commands)
        code, _out, err = self.run_cli("undo", str(path))
        self.assertNotEqual(code, 0)
        self.assertIn("different", err)
        self.assertEqual([c for c in self.fake.commands[before:] if c.startswith("UID STORE")], [])
        self.assertEqual(self.unread(), [])

    def test_undo_skips_entries_of_a_renumbered_folder(self) -> None:
        self.add(5, 100)
        self.run_cli("markread", "--apply")
        self.fake.bump_uidvalidity("INBOX")
        before = len(self.fake.commands)
        code, out, _err = self.run_cli("undo", str(self.undo_files()[0]))
        self.assertEqual(code, 0)
        self.assertIn("skipped: 5", out)
        self.assertEqual([c for c in self.fake.commands[before:] if c.startswith("UID STORE")], [])


class DocumentationSpecTests(unittest.TestCase):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    design = (ROOT / "docs" / "DESIGN.md").read_text(encoding="utf-8")

    def section(self) -> str:
        self.assertIn("### Marking mail as read", self.readme)
        return self.readme.split("### Marking mail as read", 1)[1].split("\n### ", 1)[0]

    def test_the_readme_has_the_section_with_the_users_commands(self) -> None:
        text = self.section()
        self.assertIn("cleanup markread --category primary --older-than 30", text)
        self.assertIn("cleanup markread --category primary --older-than 30 --apply", text)
        self.assertIn("cleanup undo", text)

    def test_the_readme_says_what_it_does_not_do(self) -> None:
        text = self.section().lower()
        for phrase in ("moves nothing", "deleted"):
            self.assertIn(phrase, text)

    def test_the_undo_caveat_is_stated_honestly(self) -> None:
        text = " ".join(self.section().split())
        self.assertRegex(text, r"undo marks them all unread again, even ones you have read since")

    def test_the_options_and_their_ranges_are_documented(self) -> None:
        text = self.section()
        for needle in ("--category", "--older-than", "--max", "3650", "50000", "20000", "oldest first", "Gmail only"):
            self.assertIn(needle, text)

    def test_the_safety_summary_and_the_status_section_mention_it(self) -> None:
        summary = self.readme.split("## Safety summary", 1)[1].split("\n## ", 1)[0]
        self.assertIn("markread", summary)
        status = self.readme.split("## Status and limits", 1)[1].split("\n## ", 1)[0]
        self.assertIn("markread", status)
        self.assertIn("fake", status.lower())

    def test_the_design_notes_cover_the_command_the_entry_and_the_tests(self) -> None:
        for needle in ("markread", "_MARK_BATCH", "+FLAGS.SILENT", "-FLAGS.SILENT", "UNSEEN", "test_markread.py"):
            self.assertIn(needle, self.design)
        entry = re.search(r'\{"action": "markread"[^}]*\}', self.design)
        self.assertIsNotNone(entry)
        for key in ("uid", "folder", "uidvalidity", "state"):
            self.assertIn('"%s"' % key, entry.group(0))


if __name__ == "__main__":
    unittest.main()
