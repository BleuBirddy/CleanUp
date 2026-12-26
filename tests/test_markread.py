# SPDX-License-Identifier: GPL-3.0-or-later
"""`cleanup markread`: mark unread mail as read, with a preview and an undo file (cleanup.mail_imap, cleanup.cli).

It changes ONE flag (`\\Seen`) and nothing else: no message is moved, copied or deleted. Covered here: the fake's
model of read/unread and `STORE ... FLAGS.SILENT`, the candidate searches (the exact lines, on Gmail and elsewhere), the
batched apply with its write-ahead log and its proof, every way the proof or a command can go wrong, undo, the
command line, and the lines the real imaplib client puts on the wire (against a scripted server).

FakeIMAP and the scripted server are models of RFC behaviour, not recordings of real servers: nothing here shows how a
real Gmail answers `X-GM-RAW "category:primary is:unread older_than:30d"`. No network, no real mailbox.
"""
from __future__ import annotations

import contextlib
import imaplib
import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli, mail_imap
from cleanup.mail_imap import ConnectionLost, FolderChanged, MailError, MailSession
from cleanup.models import ApplyResult, MarkReadSearch
from cleanup.rules import CategoryError
from cleanup.safety import account_fingerprint
from cleanup.undo import UndoError, UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP
from tests.scripted_imap import ScriptedServer, ok
from tests.test_mail_imap import INBOX_VALIDITY, MailTestCase
from tests import shell_quoted
import sys

SEEN = "\\Seen"
STORE_SEEN = "UID STORE %s +FLAGS.SILENT (\\Seen)"
STORE_UNSEEN = "UID STORE %s -FLAGS.SILENT (\\Seen)"
MARK_ENTRY_KEYS = {"action", "uid", "folder", "uidvalidity", "state"}
DRY_RUN = "Dry run: nothing was changed. Add --apply to do it."
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
_REAL_CONNECT = MailSession.connect   # (before any test patches it)


def mailbox(old: int = 1203, new: int = 50, *, gmail: bool = True, category: str = "primary", **kwargs: Any) -> FakeIMAP:
    """`old` unread messages from 100 days ago (UIDs 1..old, oldest first), then `new` from 5 days ago, all unread."""
    now = datetime.now(timezone.utc)
    fake = FakeIMAP(gmail=gmail, **kwargs)
    fake.add_many(old, first_day=now - timedelta(days=100), step=timedelta(hours=1), category=category)
    fake.add_many(new, first_day=now - timedelta(days=5), step=timedelta(hours=1), category=category)
    return fake


def unread(fake: FakeIMAP, folder: str = "INBOX") -> List[int]:
    return [m.uid for m in fake.folders[folder] if SEEN not in m.flags]


def stores(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith("UID STORE")]


def proofs(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if re.fullmatch(r"UID SEARCH UID [\d,:]+ UNSEEN", c)]


def mutations(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith(("UID STORE", "UID COPY", "UID MOVE", "UID EXPUNGE", "EXPUNGE",
                                                      "CLOSE", "CREATE ", "SELECT "))]


def snapshot(fake: FakeIMAP) -> Dict[str, List[Tuple[int, bytes, Tuple[str, ...], Tuple[str, ...]]]]:
    """Everything about every message except the \\Seen flag: nothing else may change."""
    return {name: [(m.uid, m.headers, tuple(sorted(f for f in m.flags if f != SEEN)), tuple(sorted(m.labels)))
                   for m in messages] for name, messages in fake.folders.items()}


class MarkCase(MailTestCase):
    def mark(self, fake: FakeIMAP, *, category: str = "primary", older: int = 30, limit: Optional[int] = None,
             ) -> Tuple[MailSession, UndoLog, ApplyResult, MarkReadSearch]:
        """Search like the command does, then apply (what `--apply` runs)."""
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", category, older)
        log = self.new_log()
        uids = list(search.uids[:limit]) if limit else list(search.uids)
        result = session.apply_markread(search.folder, search.uidvalidity, uids, log)
        return session, log, result, search

    def assert_log_says_what_happened(self, fake: FakeIMAP, log: UndoLog) -> None:
        """THE invariant: a `done` entry means the message is read, in memory and in the saved file."""
        for where in (log.entries, UndoLog.load(log.path).entries):
            for entry in where:
                self.assertEqual(set(entry), MARK_ENTRY_KEYS)
                if entry["state"] == "done":
                    self.assertIn(SEEN, fake.message(entry["folder"], entry["uid"]).flags)


# ---------------------------------------------------------------- the fake's model of read / unread

class FakeReadModelTests(unittest.TestCase):
    """The fake has to be as strict as a server for the flag, or the tests below prove nothing."""

    def ready(self, count: int = 6, **kwargs: Any) -> FakeIMAP:
        fake = FakeIMAP(**kwargs)
        fake.login("user@example.com", PASSWORD)
        for _ in range(count):
            fake.add_message(category="primary")
        fake.select('"INBOX"')
        return fake

    def test_new_messages_are_unread_and_unseen_finds_them(self) -> None:
        fake = self.ready()
        self.assertEqual(fake.uid("SEARCH", "UNSEEN"), ("OK", [b"1 2 3 4 5 6"]))
        fake.message("INBOX", 4).flags.add(SEEN)
        self.assertEqual(fake.uid("SEARCH", "UNSEEN"), ("OK", [b"1 2 3 5 6"]))

    def test_store_seen_works_on_a_uid_set_and_nothing_else_changes(self) -> None:
        fake = self.ready()
        fake.message("INBOX", 2).flags.add("\\Flagged")
        status, _data = fake.uid("STORE", "1:2,5", "+FLAGS.SILENT", "(\\Seen)")
        self.assertEqual(status, "OK")
        self.assertEqual(unread(fake), [3, 4, 6])
        self.assertEqual(fake.message("INBOX", 2).flags, {SEEN, "\\Flagged"})
        fake.uid("STORE", "2,6", "-FLAGS.SILENT", "(\\Seen)")
        self.assertEqual(unread(fake), [2, 3, 4, 6])
        self.assertEqual(fake.message("INBOX", 2).flags, {"\\Flagged"})

    def test_silent_sends_no_fetch_reply_and_the_plain_form_does(self) -> None:
        fake = self.ready()
        self.assertEqual(fake.uid("STORE", "1:3", "+FLAGS.SILENT", "(\\Seen)"), ("OK", [None]))
        _status, data = fake.uid("STORE", "4:5", "+FLAGS", "(\\Seen)")
        self.assertEqual(len(data), 2)
        self.assertIn(b"FLAGS (\\Seen)", data[0])

    def test_store_needs_a_writable_folder(self) -> None:
        fake = self.ready()
        fake.select('"INBOX"', readonly=True)
        status, _data = fake.uid("STORE", "1", "+FLAGS.SILENT", "(\\Seen)")
        self.assertEqual(status, "NO")
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5, 6])

    def test_numbers_that_do_not_exist_are_ignored(self) -> None:
        fake = self.ready(3)
        self.assertEqual(fake.uid("STORE", "2,40:42", "+FLAGS.SILENT", "(\\Seen)")[0], "OK")
        self.assertEqual(unread(fake), [1, 3])

    def test_uid_set_unseen_is_limited_to_the_set(self) -> None:
        fake = self.ready()
        fake.message("INBOX", 3).flags.add(SEEN)
        self.assertEqual(fake.uid("SEARCH", "UID", "2:4", "UNSEEN"), ("OK", [b"2 4"]))
        self.assertEqual(fake.uid("SEARCH", "UID", "3", "UNSEEN"), ("OK", [b""]))

    def test_unseen_before_a_date(self) -> None:
        fake = FakeIMAP()
        fake.login("user@example.com", PASSWORD)
        fake.add_message(date="Mon, 01 Jan 2024 10:00:00 +0000")
        fake.add_message(date="Mon, 01 Jan 2024 10:00:00 +0000", flags=[SEEN])
        fake.add_message(date="Mon, 01 Jun 2024 10:00:00 +0000")
        fake.select('"INBOX"')
        self.assertEqual(fake.uid("SEARCH", "UNSEEN", "BEFORE", "01-Mar-2024"), ("OK", [b"1"]))
        self.assertEqual(fake.uid("SEARCH", "UNSEEN", "BEFORE", "01-Dec-2024"), ("OK", [b"1 3"]))
        self.assertEqual(fake.uid("SEARCH", "UNSEEN"), ("OK", [b"1 3"]))

    def test_gmail_is_unread_alone_and_with_a_category_and_an_age(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.login("user@example.com", PASSWORD)
        fake.now = NOW
        old, new = "Mon, 01 Jun 2026 10:00:00 +0000", "Mon, 21 Dec 2026 10:00:00 +0000"
        fake.add_message(date=old, category="primary")                    # 1
        fake.add_message(date=old, category="primary", flags=[SEEN])      # 2: read
        fake.add_message(date=new, category="primary")                    # 3: too new
        fake.add_message(date=old, category="promotions")                 # 4: other category
        fake.add_message(date=old)                                        # 5: no category
        fake.select('"INBOX"')

        def search(query: str) -> bytes:
            return fake.uid("SEARCH", "X-GM-RAW", '"%s"' % query)[1][0]

        self.assertEqual(search("is:unread"), b"1 3 4 5")
        self.assertEqual(search("is:unread older_than:30d"), b"1 4 5")
        self.assertEqual(search("category:primary is:unread"), b"1 3")
        self.assertEqual(search("category:primary is:unread older_than:30d"), b"1")
        self.assertEqual(search("older_than:30d is:unread category:primary"), b"1")   # order does not matter
        self.assertEqual(search("category:primary older_than:30d"), b"1 2")             # (the old forms still work)
        with self.assertRaises(imaplib.IMAP4.error):
            search("is:unread is:unread")
        with self.assertRaises(imaplib.IMAP4.error):
            search("is:read")

    def test_a_server_that_is_not_gmail_has_no_x_gm_raw(self) -> None:
        fake = self.ready()
        with self.assertRaises(imaplib.IMAP4.error):
            fake.uid("SEARCH", "X-GM-RAW", '"is:unread"')

    def test_a_plain_fetch_still_marks_read_and_peek_does_not(self) -> None:
        fake = self.ready()
        fake.select('"INBOX"')
        fake.uid("FETCH", "1", "(BODY.PEEK[HEADER.FIELDS (FROM)])")
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5, 6])
        fake.uid("FETCH", "1", "(BODY[])")
        self.assertEqual(unread(fake), [2, 3, 4, 5, 6])

    def test_a_store_that_does_nothing_can_be_made(self) -> None:
        fake = self.ready()
        fake.flag_noop_on = {1}
        fake.uid("STORE", "1:3", "+FLAGS.SILENT", "(\\Seen)")           # the first command: OK, nothing set
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5, 6])
        fake.uid("STORE", "1:3", "+FLAGS.SILENT", "(\\Seen)")           # the second: normal
        self.assertEqual(unread(fake), [4, 5, 6])
        fake.flag_noop_on, fake.flag_noop_keep = None, {5}               # every command lies, but only about 5
        fake.uid("STORE", "4:6", "+FLAGS.SILENT", "(\\Seen)")
        self.assertEqual(unread(fake), [5])
        fake.uid("STORE", "1:6", "-FLAGS.SILENT", "(\\Seen)")           # removing a flag is never affected
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5, 6])


# ---------------------------------------------------------------- the candidate searches

class CandidateSearchTests(MarkCase):
    def searches(self, fake: FakeIMAP) -> List[str]:
        return [c for c in fake.commands if c.startswith("UID SEARCH")]

    def test_gmail_with_a_category_and_an_age(self) -> None:
        fake = mailbox()
        search = self.sign_in(fake).markread_candidates("INBOX", "primary", 30)
        self.assertEqual(self.searches(fake), ['UID SEARCH X-GM-RAW "category:primary is:unread older_than:30d"'])
        self.assertEqual(list(search.uids), list(range(1, 1204)))   # the 50 recent ones stay out
        self.assertEqual((search.folder, search.uidvalidity), ("INBOX", INBOX_VALIDITY))

    def test_every_form_of_the_gmail_search(self) -> None:
        for category, age, expected in (
                ("primary", 30, 'UID SEARCH X-GM-RAW "category:primary is:unread older_than:30d"'),
                ("promotions", 7, 'UID SEARCH X-GM-RAW "category:promotions is:unread older_than:7d"'),
                ("social", 3650, 'UID SEARCH X-GM-RAW "category:social is:unread older_than:3650d"'),
                ("updates", 0, 'UID SEARCH X-GM-RAW "category:updates is:unread"'),
                ("forums", 0, 'UID SEARCH X-GM-RAW "category:forums is:unread"'),
                ("", 30, 'UID SEARCH X-GM-RAW "is:unread older_than:30d"'),
                ("", 0, "UID SEARCH UNSEEN")):
            with self.subTest(category=category, age=age):
                fake = mailbox(10, 0)
                self.sign_in(fake).markread_candidates("INBOX", category, age)
                self.assertEqual(self.searches(fake), [expected])

    def test_other_servers_use_unseen_and_before(self) -> None:
        for age, expected in ((30, "UID SEARCH UNSEEN BEFORE 22-Nov-2026"), (0, "UID SEARCH UNSEEN"),
                              (1, "UID SEARCH UNSEEN BEFORE 21-Dec-2026"), (365, "UID SEARCH UNSEEN BEFORE 22-Dec-2025")):
            with self.subTest(age=age):
                fake = mailbox(10, 0, gmail=False)
                self.sign_in(fake).markread_candidates("INBOX", "", age, now=NOW)
                self.assertEqual(self.searches(fake), [expected])

    def test_the_month_is_english_whatever_the_clock_says(self) -> None:
        for month, name in ((1, "Jan"), (2, "Feb"), (3, "Mar"), (4, "Apr"), (5, "May"), (6, "Jun"), (7, "Jul"),
                            (8, "Aug"), (9, "Sep"), (10, "Oct"), (11, "Nov"), (12, "Dec")):
            with self.subTest(month=month):
                fake = mailbox(2, 0, gmail=False)
                self.sign_in(fake).markread_candidates("INBOX", "", 1, now=datetime(2026, month, 15, 8, tzinfo=timezone.utc))
                self.assertEqual(self.searches(fake), ["UID SEARCH UNSEEN BEFORE 14-%s-2026" % name])

    def test_other_servers_find_only_unread_old_mail_oldest_first(self) -> None:
        fake = mailbox(20, 5, gmail=False)
        for uid in (3, 8):
            fake.message("INBOX", uid).flags.add(SEEN)
        search = self.sign_in(fake).markread_candidates("INBOX", "", 30)
        self.assertEqual(list(search.uids), [u for u in range(1, 21) if u not in (3, 8)])

    def test_only_the_asked_category_and_only_unread(self) -> None:
        fake = mailbox(10, 0)
        fake.add_many(5, first_day=datetime.now(timezone.utc) - timedelta(days=90), category="promotions")
        fake.message("INBOX", 2).flags.add(SEEN)
        search = self.sign_in(fake).markread_candidates("INBOX", "primary", 30)
        self.assertEqual(list(search.uids), [1, 3, 4, 5, 6, 7, 8, 9, 10])
        whole = self.sign_in(fake).markread_candidates("INBOX", "", 0)
        self.assertEqual(list(whole.uids), [1] + list(range(3, 16)))

    def test_the_answer_is_ascending_whatever_the_server_sends(self) -> None:
        fake = mailbox(5, 0)
        original = fake._uid_search
        fake._uid_search = lambda rest: ("OK", [b"5 2 2 9 1"])   # type: ignore[assignment]
        try:
            search = self.sign_in(fake).markread_candidates("INBOX", "primary", 30)
        finally:
            fake._uid_search = original   # type: ignore[assignment]
        self.assertEqual(search.uids, (1, 2, 5, 9))

    def test_it_only_looks(self) -> None:
        fake = mailbox(30, 0)
        before = snapshot(fake)
        self.sign_in(fake).markread_candidates("INBOX", "primary", 30)
        self.assertEqual([c for c in fake.commands if c.startswith(("EXAMINE", "SELECT"))], ['EXAMINE "INBOX"'])
        self.assertEqual(mutations(fake), [])
        self.assertEqual([c for c in fake.commands if c.startswith("UID FETCH")], [])   # no header is read at all
        self.assertEqual(fake.body_fetches, [])
        self.assertEqual(unread(fake), list(range(1, 31)))
        self.assertEqual(snapshot(fake), before)

    def test_a_category_on_a_server_that_is_not_gmail_is_an_error_before_any_search(self) -> None:
        for category in ("primary", "social", "updates", "forums", "promotions"):   # promotions too: unlike `trash`
            with self.subTest(category=category):
                fake = mailbox(5, 0, gmail=False)
                with self.assertRaises(CategoryError) as caught:
                    self.sign_in(fake).markread_candidates("INBOX", category, 30)
                self.assertIn("not Gmail", str(caught.exception))
                self.assertEqual(self.searches(fake), [])

    def test_an_unknown_category_never_reaches_the_server(self) -> None:
        for bad in ("Primary-ish", "all", "primary,social", "x\" older_than:1d", "inbox"):
            with self.subTest(bad=bad):
                fake = mailbox(5, 0)
                with self.assertRaises(CategoryError):
                    self.sign_in(fake).markread_candidates("INBOX", bad, 30)
                self.assertEqual(self.searches(fake), [])

    def test_a_category_is_case_insensitive(self) -> None:
        fake = mailbox(5, 0)
        self.sign_in(fake).markread_candidates("INBOX", " PRIMARY ", 30)
        self.assertEqual(self.searches(fake), ['UID SEARCH X-GM-RAW "category:primary is:unread older_than:30d"'])

    def test_a_bad_age_is_refused_before_any_search(self) -> None:
        for bad in (-1, "30", 3.5, True, None):
            with self.subTest(bad=bad):
                fake = mailbox(5, 0)
                with self.assertRaises(MailError):
                    self.sign_in(fake).markread_candidates("INBOX", "primary", bad)   # type: ignore[arg-type]
                self.assertEqual(self.searches(fake), [])

    def test_no_match_is_an_empty_answer(self) -> None:
        fake = mailbox(0, 4)
        search = self.sign_in(fake).markread_candidates("INBOX", "primary", 30)
        self.assertEqual(search.uids, ())

    def test_another_folder(self) -> None:
        fake = mailbox(3, 0)
        fake.add_message("Archive", category="primary")
        search = self.sign_in(fake).markread_candidates("Archive", "", 0)
        self.assertEqual((search.folder, search.uids), ("Archive", (1,)))


# ---------------------------------------------------------------- applying

class ApplyTests(MarkCase):
    def test_1203_messages_are_three_batches_with_the_exact_lines(self) -> None:
        fake = mailbox(1203, 50)
        _session, log, result, search = self.mark(fake)
        self.assertEqual((result.done, result.skipped, result.failed), (1203, 0, []))
        self.assertEqual(stores(fake), [STORE_SEEN % "1:500", STORE_SEEN % "501:1000", STORE_SEEN % "1001:1203"])
        self.assertEqual(proofs(fake), ["UID SEARCH UID 1:500 UNSEEN", "UID SEARCH UID 501:1000 UNSEEN",
                                        "UID SEARCH UID 1001:1203 UNSEEN"])
        # the order: change, proof, change, proof...
        commands = [c for c in fake.commands if c.startswith("UID STORE") or c in proofs(fake)]
        self.assertEqual(commands, [x for pair in zip(stores(fake), proofs(fake)) for x in pair])
        self.assertEqual(unread(fake), list(range(1204, 1254)))   # exactly the old ones are read; the 50 new are not
        self.assertEqual(len(log.entries), 1203)
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        self.assert_log_says_what_happened(fake, log)
        self.assertEqual(mail_imap._MARK_BATCH, 500)
        self.assertEqual(search.uidvalidity, INBOX_VALIDITY)

    def test_the_entries_and_the_meta(self) -> None:
        fake = mailbox(3, 0)
        _session, log, result, _search = self.mark(fake)
        self.assertEqual(log.entries, [{"action": "markread", "uid": uid, "folder": "INBOX",
                                        "uidvalidity": INBOX_VALIDITY, "state": "done"} for uid in (1, 2, 3)])
        self.assertEqual(log.meta["uidvalidity"], {"INBOX": INBOX_VALIDITY})
        saved = UndoLog.load(log.path)
        self.assertEqual((saved.kind, saved.entries, saved.meta), ("mail", log.entries, log.meta))

    def test_the_account_fingerprint_is_in_the_meta_like_the_trash_path(self) -> None:
        fake = mailbox(3, 0)
        _session, log, _result, _search = self.mark(fake)
        self.assertEqual(log.meta["account"], account_fingerprint("imap.example.com", "user@example.com"))

    def test_the_write_ahead_file_is_on_disk_before_the_first_store(self) -> None:
        fake = mailbox(1203, 0)
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "primary", 30)
        log = self.new_log()
        seen: List[Tuple[str, Dict[str, Any]]] = []

        def hook(line: str) -> None:
            if line.startswith("UID STORE"):
                seen.append((line, json.loads(log.path.read_text(encoding="utf-8"))))
            return None

        fake.fail_when = hook
        session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        self.assertEqual([line for line, _data in seen], [STORE_SEEN % "1:500", STORE_SEEN % "501:1000",
                                                          STORE_SEEN % "1001:1203"])
        first, second, third = (data for _line, data in seen)
        self.assertEqual([e["uid"] for e in first["entries"]], list(range(1, 501)))      # the whole batch, in advance
        self.assertEqual({e["state"] for e in first["entries"]}, {"pending"})
        self.assertEqual(first["meta"]["uidvalidity"], {"INBOX": INBOX_VALIDITY})
        self.assertEqual(len(second["entries"]), 1000)                                   # one save per batch
        self.assertEqual([e["state"] for e in second["entries"]], ["done"] * 500 + ["pending"] * 500)
        self.assertEqual(len(third["entries"]), 1203)
        self.assertEqual([e["state"] for e in third["entries"]], ["done"] * 1000 + ["pending"] * 203)
        self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"done"})   # and the end is saved too

    def test_the_log_is_saved_once_per_batch_plus_the_ends(self) -> None:
        fake = mailbox(1203, 0)
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "primary", 30)
        log = self.new_log()
        with mock.patch.object(log, "save", wraps=log.save) as save:
            session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        self.assertEqual(save.call_count, 1 + 3 + 1)   # the meta, one per batch (not one per message), the end

    def test_a_store_that_sets_nothing_is_retried_once_and_then_failed(self) -> None:
        fake = mailbox(5, 0)
        fake.flag_noop_on = None   # every STORE answers OK and does nothing
        _session, log, result, _search = self.mark(fake)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (0, 0, 5))
        self.assertEqual(result.failed, [("INBOX UID %d" % u, "the server answered OK but the message is still unread")
                                         for u in range(1, 6)])
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5])
        self.assertEqual(stores(fake), [STORE_SEEN % "1:5"] * 2)   # once, then ONE retry
        self.assertEqual(proofs(fake), ["UID SEARCH UID 1:5 UNSEEN"] * 2)
        self.assertEqual(log.entries, [])                          # no done entry, and no pending one either
        self.assertEqual(UndoLog.load(log.path).entries, [])

    def test_a_store_that_fails_once_is_retried_and_counted_when_it_works(self) -> None:
        fake = mailbox(5, 0)
        fake.flag_noop_on = {1}
        _session, log, result, _search = self.mark(fake)
        self.assertEqual((result.done, result.failed), (5, []))
        self.assertEqual(unread(fake), [])
        self.assertEqual(stores(fake), [STORE_SEEN % "1:5"] * 2)
        self.assert_log_says_what_happened(fake, log)
        self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"done"})

    def test_only_the_stragglers_are_retried_and_failed_ones_have_no_entry(self) -> None:
        fake = mailbox(10, 0)
        fake.flag_noop_on, fake.flag_noop_keep = None, {3, 7}   # these two never get marked
        _session, log, result, _search = self.mark(fake)
        self.assertEqual(result.done, 8)
        self.assertEqual(result.failed, [("INBOX UID 3", "the server answered OK but the message is still unread"),
                                         ("INBOX UID 7", "the server answered OK but the message is still unread")])
        self.assertEqual(stores(fake), [STORE_SEEN % "1:10", STORE_SEEN % "3,7"])
        self.assertEqual(proofs(fake), ["UID SEARCH UID 1:10 UNSEEN", "UID SEARCH UID 3,7 UNSEEN"])
        self.assertEqual(sorted(e["uid"] for e in log.entries), [1, 2, 4, 5, 6, 8, 9, 10])
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        self.assert_log_says_what_happened(fake, log)

    def test_stragglers_that_take_the_retry_are_counted_once(self) -> None:
        fake = mailbox(10, 0)
        fake.flag_noop_on, fake.flag_noop_keep = {1}, {3, 7}
        _session, log, result, _search = self.mark(fake)
        self.assertEqual((result.done, result.failed), (10, []))
        self.assertEqual(sorted(e["uid"] for e in log.entries), list(range(1, 11)))   # each message once

    def test_a_refused_store_fails_that_batch_and_removes_its_entries(self) -> None:
        fake = mailbox(1203, 0)
        count = {"stores": 0}

        def hook(line: str) -> Optional[Tuple[str, List[bytes]]]:
            if line.startswith("UID STORE"):
                count["stores"] += 1
                if count["stores"] == 2:
                    return "NO", [b"[SERVERBUG] try later"]
            return None

        fake.fail_when = hook
        _session, log, result, _search = self.mark(fake)
        self.assertEqual(result.done, 703)                          # batches 1 and 3
        self.assertEqual(len(result.failed), 500)
        self.assertEqual([what for what, _why in result.failed], ["INBOX UID %d" % u for u in range(501, 1001)])
        self.assertIn("try later", result.failed[0][1])
        self.assertEqual(sorted(e["uid"] for e in log.entries), list(range(1, 501)) + list(range(1001, 1204)))
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        self.assertEqual(unread(fake), list(range(501, 1001)))
        self.assert_log_says_what_happened(fake, log)

    def test_a_refused_check_proves_nothing(self) -> None:
        fake = mailbox(4, 0)
        fake.fail_when = lambda line: ("NO", [b"search is down"]) if re.match(r"UID SEARCH UID", line) else None
        _session, log, result, _search = self.mark(fake)
        self.assertEqual((result.done, len(result.failed)), (0, 4))
        self.assertIn("could not confirm", result.failed[0][1])
        # the flag may well be set: the entries stay pending (Undo knows what to do with those), never `done`
        self.assertEqual([(e["uid"], e["state"]) for e in log.entries], [(u, "pending") for u in range(1, 5)])
        self.assertEqual([(e["uid"], e["state"]) for e in UndoLog.load(log.path).entries],
                         [(u, "pending") for u in range(1, 5)])

    def test_a_lost_connection_leaves_the_batch_pending_and_is_raised(self) -> None:
        fake = mailbox(1203, 0)
        count = {"stores": 0}

        def hook(line: str) -> Optional[BaseException]:
            if line.startswith("UID STORE"):
                count["stores"] += 1
                if count["stores"] == 2:
                    return imaplib.IMAP4.abort("socket error")
            return None

        fake.fail_when = hook
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "primary", 30)
        log = self.new_log()
        with self.assertRaises(ConnectionLost):
            session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        states = [e["state"] for e in UndoLog.load(log.path).entries]
        self.assertEqual(states, ["done"] * 500 + ["pending"] * 500)   # saved on the way out; the third batch never began
        self.assertEqual(len(stores(fake)), 2)

    def test_ctrl_c_saves_the_log_and_is_raised(self) -> None:
        fake = mailbox(700, 0)
        fake.fail_when = lambda line: KeyboardInterrupt() if line == STORE_SEEN % "501:700" else None
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "primary", 30)
        log = self.new_log()
        with self.assertRaises(KeyboardInterrupt):
            session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        self.assertEqual([e["state"] for e in UndoLog.load(log.path).entries], ["done"] * 500 + ["pending"] * 200)

    def test_a_renumbered_folder_refuses_the_whole_run(self) -> None:
        fake = mailbox(30, 0)
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "primary", 30)
        fake.bump_uidvalidity("INBOX")
        log = self.new_log()
        with self.assertRaises(FolderChanged) as caught:
            session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        self.assertIn("Nothing was changed", str(caught.exception))
        self.assertEqual(stores(fake), [])
        self.assertEqual(unread(fake), list(range(1, 31)))
        self.assertEqual(log.entries, [])

    def test_only_the_numbers_given_are_touched_and_nothing_else_changes(self) -> None:
        fake = mailbox(40, 10)
        fake.message("INBOX", 5).flags.update({"\\Flagged"})
        fake.message("INBOX", 6).flags.add(SEEN)           # read already, before the run
        fake.message("INBOX", 7).labels.add("Taxes")
        before = snapshot(fake)
        session = self.sign_in(fake)
        log = self.new_log()
        result = session.apply_markread("INBOX", INBOX_VALIDITY, [3, 5, 6, 7, 9], log)
        self.assertEqual(result.done, 5)
        self.assertEqual(unread(fake), [u for u in range(1, 51) if u not in (3, 5, 6, 7, 9)])
        self.assertEqual(fake.message("INBOX", 5).flags, {SEEN, "\\Flagged"})
        self.assertEqual(snapshot(fake), before)           # flags other than \Seen, labels, headers, folders: unchanged
        self.assertEqual(len(fake.folders["INBOX"]), 50)
        self.assertEqual(fake.folders[fake.trash_name], [])
        self.assertEqual(stores(fake), [STORE_SEEN % "3,5:7,9"])

    def test_nothing_that_could_delete_or_move_is_ever_sent(self) -> None:
        fake = mailbox(1203, 0)
        self.mark(fake)
        self.assert_nothing_destructive(fake)
        for line in fake.commands:
            self.assertFalse(line.startswith(("UID COPY", "UID MOVE", "UID EXPUNGE", "CREATE ", "UID FETCH")), line)
            if line.startswith("UID STORE"):
                self.assertIn("FLAGS.SILENT (\\Seen)", line)
                self.assertNotIn("Deleted", line)
                self.assertNotIn("X-GM-LABELS", line)
        self.assertEqual(fake.body_fetches, [])

    def test_duplicates_and_bad_numbers(self) -> None:
        fake = mailbox(10, 0)
        session = self.sign_in(fake)
        log = self.new_log()
        result = session.apply_markread("INBOX", INBOX_VALIDITY, [4, 2, 4, 0, -3, True, "7"], log)   # type: ignore[list-item]
        self.assertEqual(result.done, 2)
        self.assertEqual(len(result.failed), 4)
        self.assertEqual(stores(fake), [STORE_SEEN % "2,4"])
        self.assertEqual(sorted(e["uid"] for e in log.entries), [2, 4])

    def test_an_empty_run_sends_nothing_and_writes_nothing(self) -> None:
        fake = mailbox(3, 0)
        session = self.sign_in(fake)
        log = self.new_log()
        result = session.apply_markread("INBOX", INBOX_VALIDITY, [], log)
        self.assertEqual((result.done, result.skipped, result.failed), (0, 0, []))
        self.assertEqual([c for c in fake.commands if not c.startswith("LOGIN")], [])
        self.assertFalse(log.path.exists())

    def test_the_command_count_is_small(self) -> None:
        fake = mailbox(2000, 0)
        self.mark(fake)
        commands = [c for c in fake.commands if not c.startswith(("LOGIN", "LOGOUT"))]
        # CAPABILITY, EXAMINE, SEARCH, SELECT, then a STORE and a proof for each of the 4 batches
        self.assertEqual(len(commands), 4 + 4 * 2)
        self.assertLessEqual(len(commands), 12)

    def test_a_server_that_is_not_gmail_marks_the_same_way(self) -> None:
        fake = mailbox(30, 5, gmail=False)
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "", 30)
        log = self.new_log()
        result = session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        self.assertEqual((result.done, result.failed), (30, []))
        self.assertEqual(stores(fake), [STORE_SEEN % "1:30"])
        self.assertEqual(unread(fake), list(range(31, 36)))

    def test_the_folder_is_selected_writable_for_the_change_only(self) -> None:
        fake = mailbox(10, 0)
        self.mark(fake)
        selects = [c for c in fake.commands if c.startswith(("SELECT", "EXAMINE"))]
        self.assertEqual(selects, ['EXAMINE "INBOX"', 'SELECT "INBOX"'])
        self.assertLess(fake.commands.index('SELECT "INBOX"'), fake.commands.index(STORE_SEEN % "1:10"))


# ---------------------------------------------------------------- undo

class UndoTests(MarkCase):
    def test_a_round_trip_restores_exactly_the_marked_messages(self) -> None:
        fake = mailbox(1203, 50)
        for uid in (1210, 1211):
            fake.message("INBOX", uid).flags.add(SEEN)                 # read by the user before
        _session, log, result, _search = self.mark(fake)
        self.assertEqual(result.done, 1203)
        self.assertEqual(unread(fake), [u for u in range(1204, 1254) if u not in (1210, 1211)])
        mark = len(fake.commands)
        session = self.sign_in(fake)
        undone = session.undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (1203, 0, []))
        self.assertEqual(unread(fake), [u for u in range(1, 1254) if u not in (1210, 1211)])   # others left alone
        self.assertEqual([c for c in fake.commands[mark:] if c.startswith("UID STORE")],
                         [STORE_UNSEEN % "1:500", STORE_UNSEEN % "501:1000", STORE_UNSEEN % "1001:1203"])
        self.assertTrue(UndoLog.load(log.path).undone)                 # used: refused afterwards
        self.assertEqual(session.skip_reasons, [])
        self.assert_nothing_destructive(fake)

    def test_undo_changes_only_the_flag(self) -> None:
        fake = mailbox(20, 0)
        fake.message("INBOX", 4).flags.add("\\Flagged")
        _session, log, _result, _search = self.mark(fake)
        before = snapshot(fake)
        self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual(snapshot(fake), before)
        self.assertEqual(fake.message("INBOX", 4).flags, {"\\Flagged"})

    def test_a_message_opened_since_is_marked_unread_again(self) -> None:
        # The documented caveat: undo does not remember who read what. It is in the README.
        fake = mailbox(10, 0)
        _session, log, _result, _search = self.mark(fake)
        fake.uid("FETCH", "4", "(BODY[])")                             # the user opens message 4 later (already read)
        self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual(unread(fake), list(range(1, 11)))

    def test_pending_entries_are_undone_too(self) -> None:
        fake = mailbox(6, 0)
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID SEARCH UID") else None
        session = self.sign_in(fake)
        search = session.markread_candidates("INBOX", "primary", 30)
        log = self.new_log()
        with self.assertRaises(ConnectionLost):
            session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        fake.fail_when = None
        self.assertEqual(unread(fake), [])                             # the change was made, the proof never arrived
        self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"pending"})
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (6, []))
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5, 6])

    def test_a_renumbered_folder_is_refused_with_a_reason(self) -> None:
        fake = mailbox(10, 0)
        _session, log, _result, _search = self.mark(fake)
        fake.bump_uidvalidity("INBOX")
        mark = len(fake.commands)
        session = self.sign_in(fake)
        undone = session.undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (0, 10, []))
        self.assertEqual([c for c in fake.commands[mark:] if c.startswith("UID STORE")], [])   # nothing was touched
        self.assertEqual(unread(fake), [])
        self.assertEqual(len(session.skip_reasons), 10)
        self.assertEqual(session.skip_reasons[0][0], "INBOX UID 1")
        self.assertIn("renumbered", session.skip_reasons[0][1])

    def test_entries_of_two_folder_versions_are_not_mixed(self) -> None:
        fake = mailbox(4, 0)
        log = self.new_log()
        log.meta["account"] = account_fingerprint("imap.example.com", "user@example.com")
        for uid, validity in ((1, INBOX_VALIDITY), (2, INBOX_VALIDITY), (3, 999), (4, 999)):
            log.add({"action": "markread", "uid": uid, "folder": "INBOX", "uidvalidity": validity, "state": "done"})
        log.save()
        for message in fake.folders["INBOX"]:
            message.flags.add(SEEN)
        session = self.sign_in(fake)
        undone = session.undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (2, 2, []))
        self.assertEqual(unread(fake), [1, 2])

    def test_a_log_from_another_account_is_refused(self) -> None:
        fake = mailbox(5, 0)
        _session, log, _result, _search = self.mark(fake)
        saved = UndoLog.load(log.path)
        saved.meta["account"] = account_fingerprint("imap.example.com", "someone-else@example.com")
        saved.save()
        mark = len(fake.commands)
        with self.assertRaises(MailError) as caught:
            self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertIn("different mail account", str(caught.exception))
        self.assertEqual([c for c in fake.commands[mark:] if c.startswith("UID STORE")], [])
        self.assertEqual(unread(fake), [])
        self.assertFalse(UndoLog.load(log.path).undone)

    def test_a_used_log_is_refused(self) -> None:
        fake = mailbox(3, 0)
        _session, log, _result, _search = self.mark(fake)
        self.sign_in(fake).undo(UndoLog.load(log.path))
        with self.assertRaises(UndoError):
            self.sign_in(fake).undo(UndoLog.load(log.path))

    def test_a_refused_store_fails_and_the_log_stays_usable(self) -> None:
        fake = mailbox(8, 0)
        _session, log, _result, _search = self.mark(fake)
        fake.fail_when = lambda line: ("NO", [b"quota"]) if line.startswith("UID STORE") else None
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, len(undone.failed)), (0, 8))
        self.assertFalse(UndoLog.load(log.path).undone)               # nothing failed -> marked; something failed -> not
        fake.fail_when = None
        again = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((again.done, again.failed), (8, []))

    def test_a_damaged_entry_fails_and_the_log_is_not_marked(self) -> None:
        fake = mailbox(3, 0)
        _session, log, _result, _search = self.mark(fake)
        saved = UndoLog.load(log.path)
        saved.entries.append({"action": "markread", "uid": "x", "folder": "INBOX", "uidvalidity": 1, "state": "done"})
        saved.entries.append({"action": "markread", "uid": 2, "folder": "INBOX", "uidvalidity": 1, "state": "weird"})
        saved.save()
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, len(undone.failed)), (3, 2))
        self.assertFalse(UndoLog.load(log.path).undone)

    def test_an_interrupted_run_that_marked_nothing_does_no_harm_on_undo_of_unread_mail(self) -> None:
        # removing \Seen from a message that is not read is a no-op on the server
        fake = mailbox(5, 0)
        log = self.new_log()
        log.meta["account"] = account_fingerprint("imap.example.com", "user@example.com")
        for uid in range(1, 6):
            log.add({"action": "markread", "uid": uid, "folder": "INBOX", "uidvalidity": INBOX_VALIDITY, "state": "pending"})
        log.save()
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (5, []))
        self.assertEqual(unread(fake), [1, 2, 3, 4, 5])

    def test_the_command_count_of_an_undo_is_small(self) -> None:
        fake = mailbox(2000, 0)
        _session, log, _result, _search = self.mark(fake)
        mark = len(fake.commands)
        self.sign_in(fake).undo(UndoLog.load(log.path))
        commands = [c for c in fake.commands[mark:] if not c.startswith(("LOGIN", "LOGOUT"))]
        self.assertLessEqual(len(commands), 12)
        self.assertEqual(len([c for c in commands if c.startswith("UID STORE")]), 4)

    def test_a_log_with_other_actions_still_undoes_them_the_old_way(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(3):
            fake.add_message(category="primary")
        log = self.new_log()
        log.meta["account"] = account_fingerprint("imap.example.com", "user@example.com")
        log.add({"action": "markread", "uid": 1, "folder": "INBOX", "uidvalidity": INBOX_VALIDITY, "state": "done"})
        log.add({"action": "label", "uid": 2, "folder": "INBOX", "label": "Bot/X", "message_id": "<INBOX-2@example.com>",
                 "state": "done", "uidvalidity": INBOX_VALIDITY})
        log.save()
        fake.message("INBOX", 1).flags.add(SEEN)
        fake.message("INBOX", 2).labels.add("Bot/X")
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (2, []))
        self.assertEqual(unread(fake), [1, 2, 3])
        self.assertNotIn("Bot/X", fake.message("INBOX", 2).labels)


# ---------------------------------------------------------------- the command line

class CliCase(MailTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connects = 0
        self.fake = mailbox()

    def start(self, fake: Optional[FakeIMAP] = None) -> FakeIMAP:
        fake = fake or self.fake
        self.fake = fake
        env = {"CLEANUP_HOME": str(self.dir / "home"), "CLEANUP_IMAP_HOST": "imap.example.org",
               "CLEANUP_IMAP_USER": "me@example.org", "CLEANUP_IMAP_PASSWORD": PASSWORD}

        def connect(credentials: Any, **_kwargs: Any) -> MailSession:   # the real sign-in, over the fake connection
            self.connects += 1
            return _REAL_CONNECT(credentials, factory=lambda host, port, timeout: fake)

        for patcher in (mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(cli.MailSession, "connect", side_effect=connect),
                        mock.patch("cleanup.cli._is_tty", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return fake

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn(PASSWORD, out.getvalue() + err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    @property
    def undo_files(self) -> List[Path]:
        return sorted((self.dir / "home" / "undo").glob("mail-*.json"))


class DryRunTests(CliCase):
    def test_the_dry_run_says_what_it_would_do_and_changes_nothing(self) -> None:
        fake = self.start()
        before = snapshot(fake)
        code, out, err = self.run_cli("markread", "--category", "primary", "--older-than", "30")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), [
            "Mark as read: unread mail in INBOX (Gmail category primary), older than 30 days.",
            "Unread messages that match: 1203.",
            "1203 messages would be marked as read in this run, oldest first.",
            DRY_RUN])
        self.assertEqual(unread(fake), list(range(1, 1254)))
        self.assertEqual(snapshot(fake), before)
        self.assertEqual(mutations(fake), [])                  # not even a writable SELECT
        self.assertEqual([c for c in fake.commands if c.startswith(("SELECT", "EXAMINE"))], ['EXAMINE "INBOX"'])
        self.assertEqual(fake.commands[-3:-1], ['EXAMINE "INBOX"',
                                                'UID SEARCH X-GM-RAW "category:primary is:unread older_than:30d"'])
        self.assertFalse((self.dir / "home" / "undo").exists())   # no undo file, not even the folder
        self.assertEqual(list((self.dir / "home").glob("**/*.json")), [])

    def test_no_options_means_the_whole_folder_and_any_age(self) -> None:
        fake = self.start()
        code, out, _err = self.run_cli("markread")
        self.assertEqual(code, 0)
        self.assertIn("Mark as read: unread mail in INBOX, of any age.", out)
        self.assertIn("Unread messages that match: 1253.", out)
        self.assertIn("1253 messages would be marked as read in this run, oldest first.", out)
        self.assertIn("UID SEARCH UNSEEN", fake.commands)

    def test_the_folder_option(self) -> None:
        fake = self.start()
        fake.add_message("Archive")
        code, out, _err = self.run_cli("markread", "--folder", "Archive")
        self.assertEqual(code, 0)
        self.assertIn("unread mail in Archive, of any age", out)
        self.assertIn("Unread messages that match: 1.", out)

    def test_max_caps_one_run_and_the_rest_is_reported(self) -> None:
        fake = self.start()
        code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--max", "500")
        self.assertEqual(code, 0)
        self.assertIn("Unread messages that match: 1203.", out)
        self.assertIn("500 messages would be marked as read in this run, oldest first.", out)
        self.assertIn("703 more matching messages left for a next run (at most 500 per run)", out)
        self.assertEqual(unread(fake), list(range(1, 1254)))

    def test_max_that_covers_everything_has_no_leftover_line(self) -> None:
        self.start()
        _code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--max", "1203")
        self.assertNotIn("left for a next run", out)
        self.assertIn("1203 messages would be marked", out)

    def test_one_message_is_not_plural(self) -> None:
        self.start(mailbox(1, 0))
        _code, out, _err = self.run_cli("markread")
        self.assertIn("1 message would be marked as read in this run", out)

    def test_nothing_to_do(self) -> None:
        fake = self.start(mailbox(0, 4))
        code, out, err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Unread messages that match: 0.", out)
        self.assertIn("Nothing to mark as read.", out)
        self.assertNotIn("Undo file", out)
        self.assertEqual(mutations(fake), [])
        self.assertEqual(self.undo_files, [])

    def test_every_category_is_accepted_on_gmail(self) -> None:
        for name in ("promotions", "social", "updates", "forums", "primary", "Primary"):
            with self.subTest(name):
                fake = mailbox(3, 0, category=name.lower())
                self.start(fake)
                code, out, err = self.run_cli("markread", "--category", name)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("Unread messages that match: 3.", out)

    def test_the_ranges(self) -> None:
        self.start(mailbox(3, 0))
        for argv in (["--older-than", "0"], ["--older-than", "3650"], ["--max", "1"], ["--max", "50000"]):
            with self.subTest(argv):
                self.assertEqual(self.run_cli("markread", *argv)[0], 0)
        for argv in (["--older-than", "-1"], ["--older-than", "3651"], ["--older-than", "x"], ["--older-than", "1.5"],
                     ["--max", "0"], ["--max", "50001"], ["--max", "-5"], ["--max", "many"]):
            with self.subTest(argv):
                code, _out, err = self.run_cli("markread", *argv)
                self.assertEqual(code, 2)
                self.assertIn("error", err)
        before = self.connects
        self.run_cli("markread", "--older-than", "3651")
        self.assertEqual(self.connects, before)                 # a usage error never connects

    def test_the_defaults(self) -> None:
        args = cli.build_parser().parse_args(["markread"])
        self.assertEqual((args.older_than, args.max, args.category, args.apply), (0, 20000, None, False))

    def test_unknown_categories_are_refused_before_connecting(self) -> None:
        self.start()
        for bad in ("everything", "primary,social", "", "prim", "x\" older_than:1d"):
            with self.subTest(bad=bad):
                code, out, err = self.run_cli("markread", "--category", bad)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith("cleanup: error: "), err)
                self.assertEqual(err.count("\n"), 1)
        self.assertEqual(self.connects, 0)

    def test_a_category_on_another_server_is_an_error_like_for_trash(self) -> None:
        for category in ("primary", "promotions"):
            with self.subTest(category):
                fake = self.start(mailbox(3, 0, gmail=False))
                code, out, err = self.run_cli("markread", "--category", category)
                self.assertEqual(code, 1)
                self.assertIn("not Gmail", err)
                self.assertEqual(err.count("\n"), 1)
                self.assertEqual([c for c in fake.commands if c.startswith("UID SEARCH")], [])
                self.assertNotIn("would be marked", out)

    def test_another_server_without_a_category_works(self) -> None:
        fake = self.start(mailbox(30, 5, gmail=False))
        code, out, err = self.run_cli("markread", "--older-than", "30", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Marked as read: 30, failed: 0.", out)
        self.assertEqual(unread(fake), list(range(31, 36)))
        self.assertTrue([c for c in fake.commands if re.fullmatch(r"UID SEARCH UNSEEN BEFORE \d\d-[A-Z][a-z]{2}-\d{4}", c)])

    def test_help_lists_the_command_and_its_options(self) -> None:
        code, out, _err = self.run_cli("markread", "--help")
        self.assertEqual(code, 0)
        for text in ("--category", "--older-than", "--max", "--apply", "--user", "--folder", "20000"):
            self.assertIn(text, out)
        _code, top, _err = self.run_cli("--help")
        self.assertIn("markread", top)


class ApplyCliTests(CliCase):
    def test_the_users_case_preview_then_apply(self) -> None:
        fake = self.start()
        code, out, err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--apply")
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[:3], ["Mark as read: unread mail in INBOX (Gmail category primary), older than 30 days.",
                                     "Unread messages that match: 1203.",
                                     "1203 messages to be marked as read in this run, oldest first."])
        self.assertEqual(len(self.undo_files), 1)
        path = self.undo_files[0]
        self.assertEqual(lines[3], "Undo file: %s" % path)
        self.assertEqual(lines[4], "Marked as read: 1203, failed: 0.")
        self.assertEqual(lines[-1], "To undo, run: cleanup undo %s --user %s"
                         % (shell_quoted(path), shell_quoted("me@example.org")))
        self.assertIn("unread again", out)                     # the caveat is said too
        self.assertNotIn(DRY_RUN, out)
        self.assertEqual(unread(fake), list(range(1204, 1254)))
        saved = UndoLog.load(path)
        self.assertEqual(len(saved.entries), 1203)
        self.assertEqual({e["state"] for e in saved.entries}, {"done"})
        self.assertEqual(saved.meta["account"], account_fingerprint("imap.example.org", "me@example.org"))
        self.assertEqual(stores(fake), [STORE_SEEN % "1:500", STORE_SEEN % "501:1000", STORE_SEEN % "1001:1203"])

    def test_the_undo_file_exists_before_the_first_store(self) -> None:
        fake = self.start(mailbox(10, 0))
        seen: List[bool] = []
        fake.fail_when = lambda line: seen.append(bool(self.undo_files)) if line.startswith("UID STORE") else None
        self.run_cli("markread", "--apply")
        self.assertEqual(seen, [True])

    def test_max_marks_the_oldest_first_and_a_second_run_reaches_the_rest(self) -> None:
        fake = self.start()
        code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--max", "500", "--apply")
        self.assertEqual(code, 0)
        self.assertIn("Marked as read: 500, failed: 0.", out)
        self.assertIn("703 more matching messages left for a next run", out)
        self.assertEqual(unread(fake)[:3], [501, 502, 503])    # 1..500 were the oldest
        code, out, _err = self.run_cli("markread", "--category", "primary", "--older-than", "30", "--max", "500", "--apply")
        self.assertIn("Unread messages that match: 703.", out)
        self.assertIn("Marked as read: 500, failed: 0.", out)
        self.assertEqual(unread(fake)[0], 1001)
        self.assertEqual(len(self.undo_files), 2)

    def test_the_whole_run_then_undo_through_the_command_line(self) -> None:
        fake = self.start()
        self.run_cli("markread", "--category", "primary", "--older-than", "30", "--apply")
        code, out, err = self.run_cli("undo", str(self.undo_files[0]))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Restored: 1203, skipped: 0, failed: 0.", out)
        self.assertEqual(unread(fake), list(range(1, 1254)))
        code, _out, err = self.run_cli("undo", str(self.undo_files[0]))        # a used file is refused
        self.assertEqual(code, 1)
        self.assertIn("already used", err)

    def test_a_proof_failure_is_exit_code_1_with_no_done_entries(self) -> None:
        fake = self.start(mailbox(20, 0))
        fake.flag_noop_on = None
        code, out, err = self.run_cli("markread", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("Marked as read: 0, failed: 20.", out)
        self.assertIn("could not do INBOX UID 1: the server answered OK but the message is still unread", err)
        self.assertIn("... and 15 more failures", err)
        self.assertEqual(unread(fake), list(range(1, 21)))
        self.assertEqual(UndoLog.load(self.undo_files[0]).entries, [])
        self.assertEqual(len(stores(fake)), 2)                  # one try and ONE retry

    def test_part_of_a_run_failing_still_counts_the_rest(self) -> None:
        fake = self.start(mailbox(20, 0))
        fake.flag_noop_on, fake.flag_noop_keep = None, {4}
        code, out, err = self.run_cli("markread", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("Marked as read: 19, failed: 1.", out)
        self.assertIn("INBOX UID 4", err)
        self.assertEqual(unread(fake), [4])
        self.assertNotIn(4, [e["uid"] for e in UndoLog.load(self.undo_files[0]).entries])

    def test_a_renumbered_folder_between_search_and_change_refuses_the_run(self) -> None:
        fake = self.start(mailbox(20, 0))
        fake.fail_when = lambda line: fake.bump_uidvalidity("INBOX") if line == 'SELECT "INBOX"' else None
        code, out, err = self.run_cli("markread", "--apply")
        self.assertEqual(code, 3)                               # a mail-server problem, like the other apply paths
        self.assertIn("renumbered", err)
        self.assertIn("Nothing was changed", err)
        self.assertIn("Undo file:", err + out)
        self.assertEqual(stores(fake), [])
        self.assertEqual(unread(fake), list(range(1, 21)))
        self.assertEqual(UndoLog.load(self.undo_files[0]).entries, [])

    def test_ctrl_c_says_where_the_undo_file_is(self) -> None:
        fake = self.start(mailbox(700, 0))
        fake.fail_when = lambda line: KeyboardInterrupt() if line == STORE_SEEN % "501:700" else None
        code, _out, err = self.run_cli("markread", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("Interrupted.", err)
        self.assertIn("The last batch may or may not have been marked as read.", err)
        self.assertIn(str(self.undo_files[0]), err)
        self.assertIn("cleanup undo", err)
        self.assertEqual([e["state"] for e in UndoLog.load(self.undo_files[0]).entries], ["done"] * 500 + ["pending"] * 200)

    def test_a_lost_connection_exits_3_and_keeps_the_log(self) -> None:
        fake = self.start(mailbox(20, 0))
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID STORE") else None
        code, _out, err = self.run_cli("markread", "--apply")
        self.assertEqual(code, 3)
        self.assertIn("Stopped by an error.", err)
        self.assertEqual({e["state"] for e in UndoLog.load(self.undo_files[0]).entries}, {"pending"})

    def test_the_trash_command_is_unchanged(self) -> None:
        fake = self.start(mailbox(0, 0))
        fake.add_many(5, first_day=datetime.now(timezone.utc) - timedelta(days=200), promotion=True,
                      unsubscribe="<mailto:u@example.com>")
        code, out, _err = self.run_cli("trash")
        self.assertEqual(code, 0)
        self.assertIn("5 messages older than 90 days to move to Trash:", out)
        self.assertEqual([c for c in fake.commands if c.startswith("UID STORE")], [])


# ---------------------------------------------------------------- the wire: the real imaplib client, a scripted server

def scripted_gmail(unread_uids: List[int], select_validity: int = 7, examine_validity: int = 7,
                   still_unread: Callable[[List[int]], List[int]] = lambda uids: []) -> Any:
    """A scripted Gmail. EXAMINE and SELECT report the UIDVALIDITY given; `UID SEARCH X-GM-RAW`/`UNSEEN` answers the
    unread numbers; the proof `UID SEARCH UID <set> UNSEEN` lists what `still_unread` says (default: nothing);
    every STORE is answered with a plain tagged OK."""

    def expand(text: str) -> List[int]:
        out: List[int] = []
        for part in text.split(","):
            low, _c, high = part.partition(":")
            out.extend(range(int(low), int(high or low) + 1))
        return out

    def handle(tag: str, command: str) -> Optional[bytes]:
        if command.startswith("CAPABILITY"):
            return ok(tag, b"CAPABILITY IMAP4rev1 UIDPLUS X-GM-EXT-1")
        if command.startswith("SELECT"):
            return ok(tag, b"%d EXISTS" % len(unread_uids), b"OK [UIDVALIDITY %d] ok" % select_validity, code="[READ-WRITE]")
        if command.startswith("EXAMINE"):
            return ok(tag, b"%d EXISTS" % len(unread_uids), b"OK [UIDVALIDITY %d] ok" % examine_validity, code="[READ-ONLY]")
        proof = re.fullmatch(r"UID SEARCH UID (\S+) UNSEEN", command)
        if proof:
            listed = still_unread(expand(proof.group(1)))
            return ok(tag, b"SEARCH" + b"".join(b" %d" % u for u in listed))
        if command.startswith("UID SEARCH"):
            return ok(tag, b"SEARCH" + b"".join(b" %d" % u for u in unread_uids))
        return None

    return handle


class WireTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_markread(self, handler: Any, count: int, *, category: str = "primary", age: int = 30,
                     ) -> Tuple[ScriptedServer, UndoLog, ApplyResult]:
        server = ScriptedServer(handler)
        self.addCleanup(server.shutdown)
        session = server.session()
        search = session.markread_candidates("INBOX", category, age)
        log = UndoLog("mail", self.dir)
        result = session.apply_markread(search.folder, search.uidvalidity, list(search.uids), log)
        return server, log, result

    def test_1203_messages_through_the_real_client(self) -> None:
        server, log, result = self.run_markread(scripted_gmail(list(range(1, 1204))), 1203)
        self.assertEqual((result.done, result.skipped, result.failed), (1203, 0, []))
        self.assertEqual([c for c in server.commands if c.startswith(("UID", "SELECT", "EXAMINE"))], [
            'EXAMINE "INBOX"',
            'UID SEARCH X-GM-RAW "category:primary is:unread older_than:30d"',
            'SELECT "INBOX"',
            "UID STORE 1:500 +FLAGS.SILENT (\\Seen)", "UID SEARCH UID 1:500 UNSEEN",
            "UID STORE 501:1000 +FLAGS.SILENT (\\Seen)", "UID SEARCH UID 501:1000 UNSEEN",
            "UID STORE 1001:1203 +FLAGS.SILENT (\\Seen)", "UID SEARCH UID 1001:1203 UNSEEN"])
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        self.assertEqual(log.meta["uidvalidity"], {"INBOX": 7})
        for line in server.commands:
            self.assertFalse(line.startswith(("EXPUNGE", "UID EXPUNGE", "CLOSE", "UID COPY", "UID MOVE", "UID FETCH")), line)

    def test_sets_with_gaps_are_ranges_on_the_wire(self) -> None:
        server, _log, result = self.run_markread(scripted_gmail([5, 9, 10, 11, 12]), 5)
        self.assertEqual(result.done, 5)
        self.assertIn("UID STORE 5,9:12 +FLAGS.SILENT (\\Seen)", server.commands)
        self.assertIn("UID SEARCH UID 5,9:12 UNSEEN", server.commands)

    def test_the_other_search_lines_through_the_real_client(self) -> None:
        for category, age, expected in (("", 0, "UID SEARCH UNSEEN"), ("", 30, 'UID SEARCH X-GM-RAW "is:unread older_than:30d"'),
                                        ("social", 0, 'UID SEARCH X-GM-RAW "category:social is:unread"')):
            with self.subTest(category=category, age=age):
                server = ScriptedServer(scripted_gmail([1, 2]))
                self.addCleanup(server.shutdown)
                search = server.session().markread_candidates("INBOX", category, age)
                self.assertEqual(search.uids, (1, 2))
                self.assertEqual([c for c in server.commands if c.startswith("UID SEARCH")], [expected])

    def test_another_server_uses_unseen_before_with_an_english_date(self) -> None:
        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith("EXAMINE"):
                return ok(tag, b"1 EXISTS", b"OK [UIDVALIDITY 7] ok", code="[READ-ONLY]")
            if command.startswith("UID SEARCH"):
                return ok(tag, b"SEARCH 4 8")
            return None

        server = ScriptedServer(handle)
        self.addCleanup(server.shutdown)
        search = server.session().markread_candidates("INBOX", "", 30, now=NOW)
        self.assertEqual(search.uids, (4, 8))
        self.assertEqual([c for c in server.commands if c.startswith("UID SEARCH")], ["UID SEARCH UNSEEN BEFORE 22-Nov-2026"])

    def test_a_server_that_leaves_messages_unread_is_retried_once_then_failed(self) -> None:
        server, log, result = self.run_markread(scripted_gmail([5, 9, 10], still_unread=lambda uids: [u for u in uids if u != 5]), 3)
        self.assertEqual(result.done, 1)
        self.assertEqual([what for what, _why in result.failed], ["INBOX UID 9", "INBOX UID 10"])
        self.assertEqual([c for c in server.commands if c.startswith("UID STORE")],
                         ["UID STORE 5,9:10 +FLAGS.SILENT (\\Seen)", "UID STORE 9:10 +FLAGS.SILENT (\\Seen)"])
        self.assertEqual([c for c in server.commands if c.startswith("UID SEARCH UID")],
                         ["UID SEARCH UID 5,9:10 UNSEEN", "UID SEARCH UID 9:10 UNSEEN"])
        self.assertEqual([(e["uid"], e["state"]) for e in log.entries], [(5, "done")])

    def test_a_renumbered_folder_on_the_wire_refuses_before_any_store(self) -> None:
        server = ScriptedServer(scripted_gmail([1, 2, 3], select_validity=8, examine_validity=7))
        self.addCleanup(server.shutdown)
        session = server.session()
        search = session.markread_candidates("INBOX", "primary", 30)
        with self.assertRaises(FolderChanged):
            session.apply_markread(search.folder, search.uidvalidity, list(search.uids), UndoLog("mail", self.dir))
        self.assertEqual([c for c in server.commands if c.startswith("UID STORE")], [])

    def test_undo_on_the_wire(self) -> None:
        server = ScriptedServer(scripted_gmail([]))
        self.addCleanup(server.shutdown)
        log = UndoLog("mail", self.dir)
        for uid in range(1, 1204):
            log.add({"action": "markread", "uid": uid, "folder": "INBOX", "uidvalidity": 7, "state": "done"})
        log.save()
        result = server.session().undo(log)
        self.assertEqual((result.done, result.skipped, result.failed), (1203, 0, []))
        self.assertEqual([c for c in server.commands if c.startswith("UID")],
                         ["UID STORE 1:500 -FLAGS.SILENT (\\Seen)", "UID STORE 501:1000 -FLAGS.SILENT (\\Seen)",
                          "UID STORE 1001:1203 -FLAGS.SILENT (\\Seen)"])
        self.assertTrue(UndoLog.load(log.path).undone)

    def test_undo_refuses_a_renumbered_folder_on_the_wire(self) -> None:
        server = ScriptedServer(scripted_gmail([], select_validity=9))
        self.addCleanup(server.shutdown)
        log = UndoLog("mail", self.dir)
        log.add({"action": "markread", "uid": 1, "folder": "INBOX", "uidvalidity": 7, "state": "done"})
        log.save()
        session = server.session()
        result = session.undo(log)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertEqual([c for c in server.commands if c.startswith("UID")], [])


if __name__ == "__main__":
    unittest.main()
