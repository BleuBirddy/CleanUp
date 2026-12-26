# SPDX-License-Identifier: GPL-3.0-or-later
import contextlib
import importlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup.gui_logic import (
    PASSWORD_NOTE,
    STALE_PREVIEW_TEXT,
    PreviewRow,
    confirm_text,
    error_report,
    format_result,
    rows_from_labels,
    rows_from_moves,
    rows_from_trash,
    save_report_file,
    selected_payloads,
    session_notes,
    set_all,
    stopped_text,
    toggle,
    trash_status_text,
    undo_confirm_text,
    validate_connection_fields,
    write_error_log,
)
from cleanup.models import ApplyResult, LabelAction, Move, TrashAction

SRC = str(Path(__file__).resolve().parent.parent / "src")


def _moves():
    return [
        Move(Path("/tmp/example/a.pdf"), Path("/tmp/example/Sorted/Documents/a.pdf"), "Documents"),
        Move(Path("/tmp/example/b.png"), Path("/tmp/example/Sorted/Images/b (1).png"), "Images"),
    ]


class RowConversionTests(unittest.TestCase):
    def test_moves(self):
        moves = _moves()
        rows = rows_from_moves(moves)
        self.assertEqual([r.kind for r in rows], ["move", "move"])
        self.assertTrue(all(r.checked for r in rows))
        self.assertIs(rows[0].payload, moves[0])
        self.assertEqual(rows[1].summary, "b.png -> Images/b (1).png")
        self.assertEqual(len({r.row_id for r in rows}), 2)

    def test_labels(self):
        action = LabelAction(7, "INBOX", "Bot/Receipts", "shop@example.com", "Your order")
        (row,) = rows_from_labels([action])
        self.assertEqual(row.kind, "label")
        self.assertIs(row.payload, action)
        self.assertEqual(row.summary, "shop@example.com | Your order -> Bot/Receipts")

    def test_trash(self):
        action = TrashAction(9, "INBOX", "news@example.org", "Weekly news", "newsletter", "<id@example.org>")
        (row,) = rows_from_trash([action])
        self.assertEqual(row.kind, "trash")
        self.assertIs(row.payload, action)
        self.assertEqual(row.summary, "news@example.org | Weekly news (newsletter)")

    def test_empty_inputs(self):
        self.assertEqual(rows_from_moves([]), [])
        self.assertEqual(rows_from_labels([]), [])
        self.assertEqual(rows_from_trash([]), [])

    def test_row_ids_unique_even_for_identical_actions(self):
        action = TrashAction(1, "INBOX", "a@example.com", "Hi", "promotion")
        rows = rows_from_trash([action, action])
        self.assertEqual(len({r.row_id for r in rows}), 2)

    def test_subject_is_flattened_and_shortened(self):
        action = TrashAction(1, "INBOX", "a@example.com", "Line one\r\nLine\ttwo\x00" + "x" * 500, "promotion")
        (row,) = rows_from_trash([action])
        self.assertNotIn("\n", row.summary)
        self.assertNotIn("\r", row.summary)
        self.assertNotIn("\x00", row.summary)
        self.assertNotIn("\t", row.summary)
        self.assertLessEqual(len(row.summary), 200)
        self.assertTrue(row.summary.endswith("..."))

    def test_missing_sender_and_subject_get_placeholders(self):
        (row,) = rows_from_labels([LabelAction(1, "INBOX", "Bot/Newsletters")])
        self.assertIn("(unknown sender)", row.summary)
        self.assertIn("(no subject)", row.summary)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.rows = rows_from_moves(_moves())

    def test_toggle_returns_new_list_and_leaves_original(self):
        before = list(self.rows)
        new = toggle(self.rows, self.rows[0].row_id)
        self.assertEqual(self.rows, before)
        self.assertIsNot(new, self.rows)
        self.assertFalse(new[0].checked)
        self.assertTrue(new[1].checked)
        self.assertTrue(self.rows[0].checked)

    def test_toggle_twice_restores(self):
        rid = self.rows[1].row_id
        self.assertEqual(toggle(toggle(self.rows, rid), rid), self.rows)

    def test_toggle_unknown_id_changes_nothing(self):
        self.assertEqual(toggle(self.rows, "nope"), self.rows)

    def test_rows_are_immutable(self):
        with self.assertRaises(Exception):
            self.rows[0].checked = False  # type: ignore[misc]

    def test_set_all(self):
        none = set_all(self.rows, False)
        self.assertTrue(all(r.checked for r in self.rows))   # original untouched
        self.assertFalse(any(r.checked for r in none))
        self.assertTrue(all(r.checked for r in set_all(none, True)))
        self.assertEqual(set_all([], True), [])

    def test_selected_payloads(self):
        moves = _moves()
        rows = toggle(rows_from_moves(moves), "move-0")
        self.assertEqual(selected_payloads(rows), [moves[1]])
        self.assertEqual(selected_payloads(set_all(rows, False)), [])
        self.assertEqual(selected_payloads(set_all(rows, True)), moves)


class ConfirmTextTests(unittest.TestCase):
    def test_trash(self):
        self.assertEqual(
            confirm_text("trash", 12),
            "Move 12 messages to Trash? You can get them back from Trash (how long Trash keeps them depends "
            "on your mail provider), or with Undo.",
        )

    def test_label(self):
        self.assertEqual(
            confirm_text("label", 3),
            "Label 3 messages? On providers without labels they are moved into folders instead. "
            "Nothing is deleted, and Undo puts everything back.",
        )

    def test_move(self):
        self.assertEqual(
            confirm_text("move", 5),
            "Move 5 files into Sorted folders? Nothing is deleted, and Undo puts them back.",
        )

    def test_singular(self):
        self.assertEqual(
            confirm_text("trash", 1),
            "Move 1 message to Trash? You can get it back from Trash (how long Trash keeps them depends "
            "on your mail provider), or with Undo.",
        )
        self.assertEqual(
            confirm_text("move", 1),
            "Move 1 file into Sorted folders? Nothing is deleted, and Undo puts it back.",
        )

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            confirm_text("delete", 2)
        with self.assertRaises(ValueError):
            confirm_text("trash", 0)

    def test_undo_confirm(self):
        self.assertEqual(undo_confirm_text(1), "Undo this run? 1 change will be reversed.")
        self.assertEqual(undo_confirm_text(4), "Undo this run? 4 changes will be reversed.")


class FormatResultTests(unittest.TestCase):
    def test_summary_with_undo_file(self):
        result = ApplyResult(done=2, skipped=1, failed=[("a.pdf", "disk full")])
        text = format_result(result, Path("/tmp/example/undo/desktop-1.json"))
        self.assertIn("Done: 2. Skipped: 1. Failed: 1.", text)
        self.assertIn("  - a.pdf: disk full", text)
        self.assertIn("Undo file: %s" % Path("/tmp/example/undo/desktop-1.json"), text)

    def test_many_failures_are_cut(self):
        result = ApplyResult(failed=[("f%d" % i, "no") for i in range(8)])
        text = format_result(result, None)
        self.assertIn("...and 3 more.", text)
        self.assertNotIn("Undo file", text)
        self.assertNotIn("f7", text)


class TrashWordingTests(unittest.TestCase):
    def test_no_promise_about_how_long_trash_keeps_mail(self):
        for count in (1, 2, 50):
            text = confirm_text("trash", count)
            self.assertNotIn("30", text)
            self.assertNotIn("days", text)
            self.assertIn("depends on your mail provider", text)

    def test_password_note_does_not_say_never_stored(self):
        self.assertIn("kept only in memory while connected", PASSWORD_NOTE)
        self.assertNotIn("never", PASSWORD_NOTE.lower())


class StoppedTextTests(unittest.TestCase):
    def test_a_dropped_connection_names_the_undo_file_and_the_uncertain_message(self):
        text = stopped_text("Moving failed: connection reset", Path("/tmp/example/undo/mail-1.json"), True)
        self.assertIn("Undo file: %s" % Path("/tmp/example/undo/mail-1.json"), text)
        self.assertIn("may or may not have moved", text)
        self.assertIn("Undo...", text)

    def test_another_error_still_names_the_undo_file(self):
        text = stopped_text("disk full", Path("/tmp/example/undo/mail-1.json"), False)
        self.assertIn("Undo file: %s" % Path("/tmp/example/undo/mail-1.json"), text)
        self.assertNotIn("may or may not have moved", text)
        self.assertIn("already have been changed", text)

    def test_stale_preview_message_asks_for_a_new_preview(self):
        self.assertIn("preview again", STALE_PREVIEW_TEXT)
        self.assertIn("Nothing was changed", STALE_PREVIEW_TEXT)


class NotesTests(unittest.TestCase):
    def test_skipped_reasons_and_created_folders(self):
        notes = session_notes([("INBOX UID 4", "the message is protected now")], ["Bot/Receipts", "Bot/News"])
        text = format_result(ApplyResult(done=1, skipped=1), None, notes)
        self.assertIn("Left alone on purpose:", text)
        self.assertIn("  - INBOX UID 4: the message is protected now", text)
        self.assertIn("Created folders: Bot/Receipts, Bot/News", text)

    def test_nothing_to_say_gives_no_notes(self):
        self.assertEqual(session_notes([], []), [])

    def test_long_lists_are_cut(self):
        notes = session_notes([("m%d" % i, "why") for i in range(9)], [])
        self.assertIn("  ...and 4 more.", notes)


class ErrorLogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def raise_with(self, message):
        try:
            raise ValueError(message)
        except ValueError as exc:
            return exc

    def test_report_has_the_type_and_a_traceback_without_the_secrets(self):
        exc = self.raise_with("login for me@example.com with pw-Zq7Xk failed")
        text = error_report(exc, ["pw-Zq7Xk", "me@example.com", ""])
        self.assertTrue(text.startswith("ValueError\n"))
        self.assertIn("Traceback", text)
        self.assertNotIn("pw-Zq7Xk", text)
        self.assertNotIn("me@example.com", text)
        self.assertIn("***", text)

    def test_secrets_in_a_chained_exception_are_scrubbed_too(self):
        try:
            try:
                raise OSError("server said pw-Zq7Xk")
            except OSError as inner:
                raise RuntimeError("wrapped") from inner
        except RuntimeError as exc:
            text = error_report(exc, ["pw-Zq7Xk"])
        self.assertIn("OSError", text)
        self.assertNotIn("pw-Zq7Xk", text)

    @unittest.skipUnless(os.name == "posix", "file modes are a POSIX idea")
    def test_error_log_is_private_and_appended(self):
        first = write_error_log(self.dir / "data", "one", datetime(2025, 1, 2, 3, 4, 5))
        second = write_error_log(self.dir / "data", "two")
        self.assertEqual(first, second)
        self.assertEqual(first.name, "gui-error.log")
        self.assertEqual(first.stat().st_mode & 0o777, 0o600)
        text = first.read_text(encoding="utf-8")
        self.assertIn("=== 2025-01-02 03:04:05 ===\none", text)
        self.assertIn("two", text)

    @unittest.skipUnless(os.name == "posix", "file modes are a POSIX idea")
    def test_an_existing_loose_file_is_tightened(self):
        path = self.dir / "gui-error.log"
        path.write_text("old\n")
        path.chmod(0o644)
        write_error_log(self.dir, "new")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_huge_log_is_restarted(self):
        path = self.dir / "gui-error.log"
        path.write_text("x" * 300_000)
        write_error_log(self.dir, "fresh")
        self.assertLess(path.stat().st_size, 1000)


class SaveReportTests(unittest.TestCase):
    def test_saved_under_the_given_folder_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            when = datetime(2025, 1, 2, 3, 4, 5)
            one = save_report_file(Path(tmp) / "reports", "first", when)
            two = save_report_file(Path(tmp) / "reports", "second\n", when)
            self.assertEqual(one.name, "report-20250102-030405.txt")
            self.assertEqual(two.name, "report-20250102-030405-2.txt")
            self.assertEqual(one.read_text(encoding="utf-8"), "first\n")
            self.assertEqual(two.read_text(encoding="utf-8"), "second\n")
            if os.name == "posix":
                self.assertEqual(one.stat().st_mode & 0o777, 0o600)


class ValidateTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(validate_connection_fields("imap.example.com", "me@example.com", "secret-value"), [])

    def test_all_missing(self):
        problems = validate_connection_fields("", "  ", "")
        self.assertEqual(len(problems), 3)
        self.assertIn("mail server", problems[0])
        self.assertIn("email address", problems[1])
        self.assertIn("app password", problems[2])

    def test_host_must_be_a_plain_name(self):
        for bad in ("https://imap.example.com", "imap example.com", "me@imap.example.com", "imap.example.com/x"):
            self.assertEqual(len(validate_connection_fields(bad, "me@example.com", "pw")), 1, bad)

    def test_host_whitespace_around_is_tolerated(self):
        self.assertEqual(validate_connection_fields("  imap.example.com ", "me@example.com", "pw"), [])

    def test_password_never_in_messages(self):
        secret = "hunter2-example-only"
        problems = validate_connection_fields("", "", secret)
        self.assertFalse(any(secret in p for p in problems))


class NoTkinterTests(unittest.TestCase):
    def test_module_imports_without_importing_tkinter(self):
        code = (
            "import sys; sys.path.insert(0, %r); import cleanup.gui, cleanup.gui_logic; "
            "sys.exit(1 if 'tkinter' in sys.modules else 0)" % SRC
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_main_reports_missing_tkinter(self):
        gui = importlib.import_module("cleanup.gui")
        err = io.StringIO()
        out = io.StringIO()
        # A None entry in sys.modules makes `import tkinter` raise ImportError; patch.dict restores it.
        with mock.patch.dict(sys.modules, {"tkinter": None}):
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = gui.main()
        self.assertEqual(code, 1)
        self.assertEqual(
            err.getvalue(),
            "tkinter is not available here; use the command line instead (cleanup --help).\n",
        )
        self.assertEqual(out.getvalue(), "")


class OldTkGuardTests(unittest.TestCase):
    """Apple's Tk 8.5 drew a blank window on a real Mac: the window must not open with it on macOS."""

    @staticmethod
    def fake_tkinter(version):
        import types
        fake = types.ModuleType("tkinter")
        fake.TkVersion = version

        class TclError(Exception):
            pass

        def refuse_to_open():
            raise TclError("no display in this test")

        fake.TclError = TclError
        fake.Tk = refuse_to_open
        fake.filedialog = types.ModuleType("tkinter.filedialog")
        fake.messagebox = types.ModuleType("tkinter.messagebox")
        fake.ttk = types.ModuleType("tkinter.ttk")
        modules = {"tkinter": fake, "tkinter.filedialog": fake.filedialog,
                   "tkinter.messagebox": fake.messagebox, "tkinter.ttk": fake.ttk}
        return modules

    def run_main(self, version, platform, env):
        gui = importlib.import_module("cleanup.gui")
        err = io.StringIO()
        with mock.patch.dict(sys.modules, self.fake_tkinter(version)), \
                mock.patch.object(sys, "platform", platform), \
                mock.patch.dict(os.environ, env, clear=False), \
                contextlib.redirect_stderr(err):
            os.environ.pop("CLEANUP_ALLOW_OLD_TK", None) if "CLEANUP_ALLOW_OLD_TK" not in env else None
            code = gui.main()
        return code, err.getvalue()

    def test_old_tk_on_macos_is_refused_with_a_clear_message(self):
        code, err = self.run_main(8.5, "darwin", {})
        self.assertEqual(code, 1)
        self.assertIn("Tk is version 8.5", err)
        self.assertIn("CLEANUP_ALLOW_OLD_TK=1", err)
        self.assertNotIn("Could not open a window", err)  # it never tried to open one

    def test_the_override_lets_old_tk_through_to_opening_the_window(self):
        code, err = self.run_main(8.5, "darwin", {"CLEANUP_ALLOW_OLD_TK": "1"})
        self.assertEqual(code, 1)
        self.assertIn("Could not open a window (no display in this test)", err)

    def test_new_tk_on_macos_and_old_tk_elsewhere_are_not_refused(self):
        for version, platform in ((8.6, "darwin"), (9.0, "darwin"), (8.5, "linux"), (8.5, "win32")):
            with self.subTest(version=version, platform=platform):
                code, err = self.run_main(version, platform, {})
                self.assertIn("Could not open a window", err)


class TrashStatusTextTests(unittest.TestCase):
    def test_found_messages_and_how_much_of_the_servers_list_was_read(self):
        text = trash_status_text(200, 200, 200, 49397, 90)
        self.assertEqual(text, "200 messages could go to Trash. "
                               "Looked at the oldest 200 of 49397 candidates older than 90 days (the server's count). "
                               "Nothing has been changed yet.")

    def test_eligible_over_the_cap_are_left_for_a_later_run(self):
        text = trash_status_text(200, 350, 400, 2500, 30)
        self.assertIn("150 more are left for a later run.", text)
        self.assertIn("oldest 400 of 2500 candidates older than 30 days", text)

    def test_singular_forms(self):
        text = trash_status_text(1, 1, 1, 1, 90)
        self.assertTrue(text.startswith("1 message could go to Trash."))
        self.assertIn("oldest 1 of 1 candidate older than 90 days", text)

    def test_nothing_eligible_says_why_and_points_at_scan_limit_only_when_more_exist(self):
        text = trash_status_text(0, 0, 2000, 5000, 90)
        self.assertIn("0 messages could go to Trash.", text)
        self.assertIn("None of them can be moved (they are protected, or are not newsletters).", text)
        self.assertIn("Raise scan_limit in a rules file to look further.", text)
        self.assertNotIn("scan_limit", trash_status_text(0, 0, 40, 40, 90))
        self.assertIn("None of them", trash_status_text(0, 0, 40, 40, 90))

    def test_no_candidates_at_all_has_no_none_of_them_sentence(self):
        text = trash_status_text(0, 0, 0, 0, 90)
        self.assertNotIn("None of them", text)
        self.assertIn("oldest 0 of 0 candidates", text)
        self.assertTrue(text.endswith("Nothing has been changed yet."))


if __name__ == "__main__":
    unittest.main()
