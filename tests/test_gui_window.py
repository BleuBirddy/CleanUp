# SPDX-License-Identifier: GPL-3.0-or-later
"""Drives the real window (hidden) with stubbed dialogs against a temp folder and FakeIMAP.

Skipped where tkinter or a display is missing. Nothing here touches the real Desktop, home folder,
network or a real mailbox: CLEANUP_HOME points at a temp folder and the mail side is FakeIMAP.
"""
from __future__ import annotations

import gc
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Tuple
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import gui
from cleanup.gui_logic import PASSWORD_NOTE, STALE_PREVIEW_TEXT
from cleanup.mail_imap import MailSession
from cleanup.models import Rules
from cleanup.undo import UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:  # pragma: no cover
    tk = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]

OLD = "Mon, 01 Jan 2024 10:00:00 +0000"
UNSUB = "<mailto:unsubscribe@example.com>"


class _Dialogs:
    """Stands in for tkinter.messagebox and filedialog and records every call."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []
        self.answer = True
        self.chosen_file = ""

    def showerror(self, title: str, text: str) -> None:
        self.calls.append(("error", text))

    def showinfo(self, title: str, text: str) -> None:
        self.calls.append(("info", text))

    def askyesno(self, title: str, text: str) -> bool:
        self.calls.append(("ask", text))
        return self.answer

    def askdirectory(self, **kwargs: Any) -> str:
        return ""

    def askopenfilename(self, **kwargs: Any) -> str:
        return self.chosen_file

    def last(self, kind: str) -> str:
        return [text for k, text in self.calls if k == kind][-1]

    def kinds(self) -> List[str]:
        return [k for k, _t in self.calls]


@unittest.skipIf(tk is None, "tkinter is not available")
class WindowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / "data"
        patcher = mock.patch.dict(os.environ, {"CLEANUP_HOME": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest("no display: %s" % exc)
        self.root.withdraw()
        self.addCleanup(self.destroy)
        self.dialogs = _Dialogs()
        self.app = gui._App(tk, ttk, self.dialogs, self.dialogs, self.root)
        self.app.rules = Rules(older_than_days=30, recent_minutes=0)

    def destroy(self) -> None:
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        # Tk variables must be freed on the main thread: if a worker thread's garbage collection
        # got to them, Tk would complain that the main thread is not in its main loop.
        self.app = None
        self.root = None
        gc.collect()

    def pump(self, seconds: float = 10.0) -> None:
        """Run the event loop until the worker thread has finished."""
        end = time.time() + seconds
        self.root.update()
        while self.app._busy and time.time() < end:
            self.root.update()
            time.sleep(0.01)
        self.root.update()
        self.assertFalse(self.app._busy, "the job never finished")

    def sign_in_fake(self, fake: FakeIMAP) -> None:
        fake.login("user@example.com", PASSWORD)
        self.app.session = MailSession(fake, [PASSWORD])
        self.app._secrets = [PASSWORD, "user@example.com"]
        self.app._refresh_buttons()

    # ---- the form ----

    def labels(self, widget: Any = None) -> List[str]:
        widget = widget or self.root
        found = []
        for child in widget.winfo_children():
            if child.winfo_class() in ("TLabel", "Label"):
                found.append(str(child.cget("text")))
            found.extend(self.labels(child))
        return found

    def test_the_password_note_does_not_claim_it_is_never_stored(self) -> None:
        labels = self.labels()
        self.assertIn(PASSWORD_NOTE, labels)
        self.assertFalse([t for t in labels if "never saved" in t or "never stored" in t])

    # ---- desktop ----

    def make_desktop(self) -> Path:
        folder = self.tmp / "desk"
        folder.mkdir()
        for name in ("a.pdf", "b.png"):
            path = folder / name
            path.write_text("x")
            os.utime(path, (1_000_000_000, 1_000_000_000))
        return folder

    def test_desktop_preview_then_apply_uses_a_log_made_by_new_desktop_log(self) -> None:
        folder = self.make_desktop()
        self.app.folder_var.set(str(folder))
        self.app._preview_desktop()
        self.pump()
        self.assertEqual(len(self.app.desktop_list.rows), 2)
        self.assertEqual(self.app._previewed_folder, folder)
        self.app._apply_desktop()
        self.pump()
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Sorted"])
        text = self.dialogs.last("info")
        self.assertIn("Done: 2.", text)
        undo_files = list((self.data / "undo").glob("desktop-*.json"))
        self.assertEqual(len(undo_files), 1)
        self.assertIn(str(undo_files[0]), text)
        self.assertIn('"folder"', undo_files[0].read_text())   # the log knows which folder it belongs to

    def test_declining_the_confirmation_moves_nothing(self) -> None:
        folder = self.make_desktop()
        self.app.folder_var.set(str(folder))
        self.app._preview_desktop()
        self.pump()
        self.dialogs.answer = False
        self.app._apply_desktop()
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["a.pdf", "b.png"])
        self.assertFalse((self.data / "undo").exists())

    def test_apply_sorts_the_previewed_folder_even_if_the_box_changed(self) -> None:
        folder = self.make_desktop()
        other = self.tmp / "other"
        other.mkdir()
        (other / "c.pdf").write_text("x")
        os.utime(other / "c.pdf", (1_000_000_000, 1_000_000_000))
        self.app.folder_var.set(str(folder))
        self.app._preview_desktop()
        self.pump()
        self.app.folder_var.set(str(other))   # edited after the preview
        self.app._apply_desktop()
        self.pump()
        self.assertEqual(sorted(p.name for p in other.iterdir()), ["c.pdf"])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Sorted"])

    def test_apply_without_a_preview_asks_for_one(self) -> None:
        self.app.desktop_list.set_rows([])
        self.app._apply_desktop()
        self.assertEqual(self.dialogs.kinds(), ["info"])

    # ---- mail ----

    def trash_setup(self, **kwargs: Any) -> FakeIMAP:
        fake = FakeIMAP(**kwargs)
        # Trash looks for old mail with a server search: on Gmail that is the Promotions category.
        fake.add_message(unsubscribe=UNSUB, date=OLD, subject="Sale", promotion=bool(kwargs.get("gmail")))
        self.sign_in_fake(fake)
        self.app._preview_trash()
        self.pump()
        self.assertEqual(len(self.app.mail_list.rows), 1)
        return fake

    def test_mail_preview_and_apply_against_a_fake_server(self) -> None:
        fake = self.trash_setup()
        self.app._apply_mail()
        self.pump()
        self.assertIn("depends on your mail provider", self.dialogs.last("ask"))
        self.assertEqual((fake.uids("INBOX"), len(fake.folders["Trash"])), ([], 1))
        text = self.dialogs.last("info")
        self.assertIn("Done: 1.", text)
        self.assertIn("Undo file:", text)
        self.assertEqual(len(list((self.data / "undo").glob("mail-*.json"))), 1)

    def big_inbox(self, gmail: bool = False) -> FakeIMAP:
        """30 old messages hidden behind 2100 recent ones: the newest 2000 (scan_limit) hold nothing old."""
        now = datetime.now(timezone.utc)
        fake = FakeIMAP(gmail=gmail)
        fake.add_many(30, first_day=now - timedelta(days=400), step=timedelta(hours=1),
                      unsubscribe=UNSUB, promotion=gmail, subject="Old sale")
        fake.add_many(2100, first_day=now - timedelta(days=5), step=timedelta(minutes=1),
                      unsubscribe=UNSUB, promotion=gmail, subject="Fresh sale")
        return fake

    def test_preview_trash_finds_old_mail_beyond_the_newest_scan_limit(self) -> None:
        for gmail in (False, True):
            with self.subTest(gmail=gmail):
                fake = self.big_inbox(gmail)
                self.sign_in_fake(fake)
                self.app._preview_trash()
                self.pump()
                self.assertEqual(len(self.app.mail_list.rows), 30)
                self.assertTrue(all("Old sale" in row.summary for row in self.app.mail_list.rows))
                status = self.app.status.get()
                self.assertIn("30 messages could go to Trash.", status)
                self.assertIn("Looked at the oldest 30 of 30 candidates older than 30 days (the server's count).", status)
                self.assertEqual(len([c for c in fake.commands if c.startswith("UID FETCH")]), 1)  # not 2100 messages
                self.app._apply_mail()
                self.pump()
                self.assertIn("Done: 30.", self.dialogs.last("info"))
                self.assertEqual(len(fake.uids("INBOX")), 2100)
                self.assertEqual(len(fake.uids(fake.trash_name)), 30)

    def test_preview_trash_on_gmail_leaves_out_mail_that_is_not_in_promotions(self) -> None:
        fake = self.big_inbox(gmail=True)
        fake.add_message(subject="old but personal", unsubscribe=UNSUB, date=OLD)   # not a promotion
        self.sign_in_fake(fake)
        self.app._preview_trash()
        self.pump()
        self.assertEqual(len(self.app.mail_list.rows), 30)
        self.assertNotIn("old but personal", " ".join(r.summary for r in self.app.mail_list.rows))

    def test_preview_trash_says_when_nothing_old_matches(self) -> None:
        fake = FakeIMAP()
        fake.add_many(20, first_day=datetime.now(timezone.utc) - timedelta(days=3), step=timedelta(minutes=1),
                      unsubscribe=UNSUB)
        self.sign_in_fake(fake)
        self.app._preview_trash()
        self.pump()
        self.assertEqual(self.app.mail_list.rows, [])
        self.assertIn("0 messages could go to Trash.", self.app.status.get())
        self.assertIn("oldest 0 of 0 candidates", self.app.status.get())
        self.assertEqual([c for c in fake.commands if c.startswith("UID FETCH")], [])

    def test_the_report_window_text_covers_the_whole_folder(self) -> None:
        fake = self.big_inbox()
        self.sign_in_fake(fake)
        shown = []
        self.app._show_text = lambda title, text, saveable=False: shown.append(text)  # type: ignore[assignment]
        self.app._mail_report()
        self.pump()
        text = " ".join(shown[0].split())
        self.assertIn("Messages scanned: 2000", text)
        self.assertIn("Inbox size: 2130 messages; the lists below use the newest 2000.", text)
        self.assertIn("Among the newest 2000 scanned, eligible to move to Trash: 0", text)
        self.assertIn("On the server: 30 messages older than 30 days match the trash search", text)

    def test_a_message_starred_after_the_preview_is_left_alone_and_the_window_says_so(self) -> None:
        fake = self.trash_setup(gmail=True)
        fake.message("INBOX", 1).flags.add("\\Flagged")
        self.app._apply_mail()
        self.pump()
        text = self.dialogs.last("info")
        self.assertIn("Skipped: 1", text)
        self.assertIn("Left alone on purpose", text)
        self.assertEqual(fake.uids("INBOX"), [1])

    def test_a_renumbered_folder_asks_for_a_new_preview_and_leaves_no_empty_log(self) -> None:
        fake = self.trash_setup()
        fake.bump_uidvalidity("INBOX")
        self.app._apply_mail()
        self.pump()
        self.assertEqual(self.dialogs.last("error"), STALE_PREVIEW_TEXT)
        self.assertEqual(self.app.mail_list.rows, [])
        self.assertEqual(fake.uids("INBOX"), [1])
        self.assertEqual(list((self.data / "undo").glob("*.json")), [])

    def test_a_dropped_connection_shows_the_undo_file_and_the_uncertain_message(self) -> None:
        import imaplib
        fake = FakeIMAP()
        for _ in range(3):
            fake.add_message(unsubscribe=UNSUB, date=OLD)
        self.sign_in_fake(fake)
        self.app._preview_trash()
        self.pump()
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID MOVE ") else None
        self.app._apply_mail()
        self.pump()
        text = self.dialogs.last("error")
        undo_files = list((self.data / "undo").glob("mail-*.json"))
        self.assertEqual(len(undo_files), 1)
        self.assertIn(str(undo_files[0]), text)
        self.assertIn("may or may not have moved", text)
        self.assertIsNone(self.app.session)       # the connection is gone: connect again
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3])   # the one batch command never got an answer
        self.assertEqual([e["state"] for e in UndoLog.load(undo_files[0]).entries], ["pending"] * 3)

    def test_an_unexpected_error_shows_only_its_type_but_logs_a_scrubbed_traceback(self) -> None:
        self.sign_in_fake(FakeIMAP())

        def boom() -> None:
            raise ValueError("login failed for user@example.com using %s" % PASSWORD)

        self.app._run("x", boom, lambda _v: None)
        self.pump()
        text = self.dialogs.last("error")
        self.assertIn("ValueError", text)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn("login failed", text)
        log = self.data / "gui-error.log"
        self.assertIn(str(log), text)
        content = log.read_text(encoding="utf-8")
        self.assertIn("ValueError", content)
        self.assertIn("Traceback", content)
        self.assertNotIn(PASSWORD, content)
        self.assertNotIn("user@example.com", content)
        if os.name == "posix":
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_known_errors_still_show_their_own_scrubbed_text(self) -> None:
        from cleanup.mail_imap import MailError
        self.app._secrets = [PASSWORD]

        def fail() -> None:
            raise MailError("Sign-in failed (%s)" % PASSWORD)

        self.app._run("x", fail, lambda _v: None)
        self.pump()
        self.assertIn("Sign-in failed", self.dialogs.last("error"))
        self.assertNotIn(PASSWORD, self.dialogs.last("error"))

    # ---- report window ----

    def test_report_window_has_scrollbars_and_a_working_save_button(self) -> None:
        self.app._show_text("Mail report", "line\n" * 200, saveable=True)
        window = [w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]

        def walk(widget: Any) -> List[Any]:
            out = [widget]
            for child in widget.winfo_children():
                out.extend(walk(child))
            return out

        widgets = walk(window)
        self.assertEqual(len([w for w in widgets if w.winfo_class() == "Scrollbar"]), 2)
        save = [w for w in widgets if w.winfo_class() == "Button" and w.cget("text") == "Save..."]
        self.assertEqual(len(save), 1)
        save[0].invoke()
        saved = list((self.data / "reports").glob("report-*.txt"))
        self.assertEqual(len(saved), 1)
        self.assertIn(str(saved[0]), self.dialogs.last("info"))
        window.destroy()


if __name__ == "__main__":
    unittest.main()
