# SPDX-License-Identifier: GPL-3.0-or-later
"""Trash looks for old mail in the WHOLE folder, with a server-side search, instead of reading only the
newest `scan_limit` messages.

Covers `MailSession.trash_candidate_uids`, `scan_trash_candidates` and `folder_size` against FakeIMAP
(thousands of cheap messages) and against the real imaplib client talking to a scripted server (the exact
command lines that were checked read-only on one real Gmail inbox). No network, no real mailbox.
"""
from __future__ import annotations

import contextlib
import io
import json
import locale
import os
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional, Tuple
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli
from cleanup.mail_imap import FolderChanged, MailSession
from cleanup.mail_plan import plan_trash
from cleanup.models import Rules
from cleanup.undo import UndoLog

from tests.fake_imap import FakeIMAP, PASSWORD
from tests.scripted_imap import ScriptedServer, ok

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
UNSUB = "<mailto:unsubscribe@example.com>"
ENGLISH = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]  # the RFC's names


def fetches(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith("UID FETCH")]


def searches(commands: List[str]) -> List[str]:
    return [c for c in commands if c.startswith("UID SEARCH")]


def is_change(line: str) -> bool:
    return line.startswith(("UID STORE", "UID COPY", "UID MOVE", "UID EXPUNGE", "EXPUNGE", "CLOSE", "CREATE ", "SELECT "))


def big_mailbox(*, gmail: bool = False, old: int = 2500, recent: int = 2500, old_unsubscribe: bool = True,
                old_promotion: bool = True) -> FakeIMAP:
    """`old` messages from 300 to 196 days ago, then `recent` ones from 50 to 33 days ago.
    The newest 2000 messages are all recent, so a scan of the newest 2000 can never see an old one."""
    fake = FakeIMAP(gmail=gmail)
    fake.now = NOW
    fake.add_many(old, first_day=NOW - timedelta(days=300), step=timedelta(hours=1),
                  unsubscribe=UNSUB if old_unsubscribe else None, promotion=old_promotion and gmail)
    fake.add_many(recent, first_day=NOW - timedelta(days=50), step=timedelta(minutes=10),
                  unsubscribe=UNSUB, promotion=gmail)
    return fake


class TrashSearchCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def sign_in(self, fake: FakeIMAP) -> MailSession:
        fake.login("user@example.com", PASSWORD)
        return MailSession(fake, [PASSWORD])

    def new_log(self) -> UndoLog:
        return UndoLog("mail", self.dir / "undo")


class FakeSearchTests(TrashSearchCase):
    """The new search forms of the fake itself (so the tests below stand on something checked)."""

    def search(self, fake: FakeIMAP, *args: str) -> List[int]:
        fake.login("user@example.com", PASSWORD)
        fake.select("INBOX", readonly=True)
        typ, data = fake.uid("SEARCH", *args)
        self.assertEqual(typ, "OK")
        return [int(n) for n in data[0].split()]

    def test_before_uses_the_calendar_day_of_the_arrival_time(self) -> None:
        fake = FakeIMAP()
        for day in (21, 22, 23):
            fake.add_message(internal_date="%02d-Sep-2026 23:59:59 +0000" % day)
        self.assertEqual(self.search(fake, "BEFORE", "22-Sep-2026"), [1])
        self.assertEqual(self.search(fake, "BEFORE", "1-Jan-2020"), [])
        self.assertEqual(self.search(fake, "BEFORE", "01-Jan-2030"), [1, 2, 3])

    def test_before_refuses_a_date_that_is_not_dd_mon_yyyy(self) -> None:
        import imaplib
        fake = FakeIMAP()
        fake.add_message()
        for bad in ("2026-09-22", "22-9-2026", "22-Sept-2026", "22-Sep-26"):
            with self.subTest(bad):
                with self.assertRaises(imaplib.IMAP4.error):
                    self.search(fake, "BEFORE", bad)

    def test_gmail_older_than_and_promotions(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.now = NOW
        fake.add_message(promotion=True, internal_date="01-Jan-2026 10:00:00 +0000")   # old promotion
        fake.add_message(promotion=False, internal_date="01-Jan-2026 10:00:00 +0000")  # old, not a promotion
        fake.add_message(promotion=True, internal_date="01-Dec-2026 10:00:00 +0000")   # recent promotion
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:promotions older_than:90d"'), [1])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:promotions older_than:30d"'), [1])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:promotions older_than:10d"'), [1, 3])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:promotions"'), [1, 3])  # the form scan() uses
        self.assertEqual(self.search(fake, "X-GM-RAW", '"older_than:90d"'), [1, 2])

    def test_unknown_gmail_queries_are_refused(self) -> None:
        import imaplib
        fake = FakeIMAP(gmail=True)
        # "category:social" used to be on this list; the fake models the four Gmail categories now (see
        # CategoryFakeTests), so another category name stands in for "a query the fake does not know".
        for query in ('"category:purchases"', '"from:bob"', '""'):
            with self.subTest(query):
                with self.assertRaises(imaplib.IMAP4.error):
                    self.search(fake, "X-GM-RAW", query)

    def test_a_big_mailbox_is_cheap(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.now = NOW
        fake.add_many(20000, first_day=NOW - timedelta(days=300), step=timedelta(minutes=10), promotion=True)
        fake.add_many(20000, first_day=NOW - timedelta(days=20), step=timedelta(minutes=1), promotion=True)
        started = datetime.now()
        found = self.search(fake, "X-GM-RAW", '"category:promotions older_than:90d"')
        self.assertEqual(len(found), 20000)
        self.assertEqual(len(self.search(fake, "BEFORE", "22-Sep-2026")), 20000)
        self.assertLess((datetime.now() - started).total_seconds(), 5)


class CandidateSearchTests(TrashSearchCase):
    def test_gmail_asks_for_promotions_older_than_n_days(self) -> None:
        fake = big_mailbox(gmail=True, old=10, recent=10)
        uids = self.sign_in(fake).trash_candidate_uids(Rules(older_than_days=90), NOW)
        self.assertEqual(uids, list(range(1, 11)))
        self.assertEqual(searches(fake.commands), ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"'])
        fake = big_mailbox(gmail=True, old=10, recent=10)
        self.sign_in(fake).trash_candidate_uids(Rules(older_than_days=30), NOW)
        self.assertEqual(searches(fake.commands), ['UID SEARCH X-GM-RAW "category:promotions older_than:30d"'])

    def test_other_servers_search_by_date_before_the_cutoff(self) -> None:
        fake = big_mailbox(old=10, recent=10)
        uids = self.sign_in(fake).trash_candidate_uids(Rules(older_than_days=90), NOW)
        self.assertEqual(uids, list(range(1, 11)))
        self.assertEqual(searches(fake.commands), ["UID SEARCH BEFORE 22-Sep-2026"])

    def test_cutoff_day_itself_is_not_a_candidate_and_a_naive_time_is_utc(self) -> None:
        fake = FakeIMAP()
        for day in (21, 22, 23):
            fake.add_message(internal_date="%02d-Sep-2026 10:00:00 +0000" % day)
        session = self.sign_in(fake)
        self.assertEqual(session.trash_candidate_uids(Rules(older_than_days=90), NOW), [1])
        self.assertEqual(session.trash_candidate_uids(Rules(older_than_days=90), NOW.replace(tzinfo=None)), [1])
        # a time just before midnight UTC on the 21st is still the 21st in UTC
        late = datetime(2026, 12, 21, 23, 30, tzinfo=timezone(timedelta(hours=-5)))   # 22 Dec 04:30 UTC
        self.assertEqual(session.trash_candidate_uids(Rules(older_than_days=90), late), [1, 2])

    def test_uids_come_back_ascending_and_without_duplicates(self) -> None:
        import imaplib
        fake = big_mailbox(old=5, recent=0)
        original = fake.uid

        def shuffled(command: str, *args: Any) -> Any:
            typ, data = original(command, *args)
            if command.upper() == "SEARCH":
                data = [b"4 2 5 1 3 3"]
            return typ, data

        fake.uid = shuffled  # type: ignore[assignment]
        self.assertEqual(self.sign_in(fake).trash_candidate_uids(Rules(), NOW), [1, 2, 3, 4, 5])
        self.assertTrue(imaplib)

    def test_the_search_opens_the_folder_read_only_and_changes_nothing(self) -> None:
        fake = big_mailbox(old=5, recent=5)
        before = {m.uid: set(m.flags) for m in fake.folders["INBOX"]}
        self.sign_in(fake).trash_candidate_uids(Rules(scan_folder="INBOX"), NOW)
        self.assertIn('EXAMINE "INBOX"', fake.commands)
        self.assertFalse([c for c in fake.commands if is_change(c)])
        self.assertEqual(fetches(fake), [])
        self.assertEqual({m.uid: set(m.flags) for m in fake.folders["INBOX"]}, before)

    def test_another_folder_can_be_searched(self) -> None:
        fake = FakeIMAP()
        fake.add_message("Archive", internal_date="01-Jan-2020 10:00:00 +0000")
        fake.add_message(internal_date="01-Jan-2020 10:00:00 +0000")
        fake.add_message(internal_date="01-Jan-2020 10:00:00 +0000")
        session = self.sign_in(fake)
        self.assertEqual(session.trash_candidate_uids(Rules(scan_folder="Archive"), NOW), [1])
        self.assertEqual(session.trash_candidate_uids(Rules(scan_folder="INBOX"), NOW), [1, 2])

    def test_month_names_are_english_in_every_month(self) -> None:
        for month in range(1, 13):
            cutoff = datetime(2026, month, 15, 12, 0, tzinfo=UTC)
            with self.subTest(month=month):
                fake = FakeIMAP()
                fake.add_message()
                self.sign_in(fake).trash_candidate_uids(Rules(older_than_days=90), cutoff + timedelta(days=90))
                self.assertEqual(searches(fake.commands), ["UID SEARCH BEFORE 15-%s-2026" % ENGLISH[month - 1]])

    def test_month_names_do_not_follow_the_locale(self) -> None:
        original = locale.setlocale(locale.LC_TIME)
        self.addCleanup(locale.setlocale, locale.LC_TIME, original)
        tried = 0
        for name in ("de_DE.UTF-8", "fr_FR.UTF-8", "nl_NL.UTF-8", "fi_FI.UTF-8", "es_MX.UTF-8", "pt_BR.UTF-8",
                     "de_DE", "fr_FR", "nl_NL", "fi_FI"):
            try:
                locale.setlocale(locale.LC_TIME, name)
            except locale.Error:
                continue
            tried += 1
            for month in (3, 5, 10, 12):   # months whose names differ in German, French and Dutch
                with self.subTest(locale=name, month=month):
                    fake = FakeIMAP()
                    fake.add_message()
                    cutoff = datetime(2026, month, 9, 12, 0, tzinfo=UTC)
                    self.sign_in(fake).trash_candidate_uids(Rules(older_than_days=90), cutoff + timedelta(days=90))
                    self.assertEqual(searches(fake.commands),
                                     ["UID SEARCH BEFORE 09-%s-2026" % ENGLISH[month - 1]])
        if not tried:
            self.skipTest("no non-English locale is installed here; the month-table test above still applies")


class ScanTrashCandidatesTests(TrashSearchCase):
    RULES = Rules(older_than_days=90, scan_limit=2000, max_per_run=200)

    def test_the_flaw_the_newest_2000_never_reach_old_mail(self) -> None:
        fake = big_mailbox()                      # 5000 messages, the old 2500 are the oldest
        session = self.sign_in(fake)
        newest = session.scan(self.RULES)
        self.assertEqual(len(newest), 2000)
        self.assertEqual(plan_trash(newest, self.RULES, NOW), ([], 0))   # what trash used to see
        messages, total = session.scan_trash_candidates(self.RULES, NOW)
        actions, eligible = plan_trash(messages, self.RULES, NOW)
        self.assertEqual(total, 2500)
        self.assertEqual(len(actions), 200)
        self.assertGreaterEqual(eligible, 200)

    def test_old_messages_are_found_and_oldest_come_first(self) -> None:
        fake = big_mailbox()
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual(total, 2500)
        self.assertEqual([m.uid for m in messages], list(range(1, 201)))     # the oldest 200, in UID order
        self.assertTrue(all(m.internal_date is not None and m.internal_date < NOW - timedelta(days=195)
                            for m in messages))
        actions, _eligible = plan_trash(messages, self.RULES, NOW)
        self.assertEqual([a.uid for a in actions], list(range(1, 201)))      # and planned oldest first

    def test_headers_are_read_like_scan_does(self) -> None:
        fake = big_mailbox(old=30, recent=0)
        fake.message("INBOX", 3).flags.update({"\\Seen", "\\Flagged"})
        session = self.sign_in(fake)
        messages, _total = session.scan_trash_candidates(self.RULES, NOW)
        scanned = {m.uid: m for m in session.scan(self.RULES)}
        self.assertEqual({m.uid: m for m in messages}, scanned)
        self.assertEqual(scanned[3].flags, frozenset({"\\Seen", "\\Flagged"}))
        self.assertEqual(scanned[3].uidvalidity, fake.uidvalidity["INBOX"])
        self.assertEqual(scanned[3].list_unsubscribe, UNSUB)
        self.assertIsNotNone(scanned[3].internal_date)
        line = [c for c in fake.commands if c.startswith("UID FETCH")][0]
        self.assertIn("(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS "
                      "(FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)])", line)
        self.assertEqual(fake.body_fetches, [])

    def test_fetching_stops_as_soon_as_max_per_run_messages_are_eligible(self) -> None:
        for cap, expected_fetches, expected_examined in ((200, 1, 200), (201, 2, 400), (50, 1, 200),
                                                         (400, 2, 400), (401, 3, 600)):
            with self.subTest(max_per_run=cap):
                fake = big_mailbox()
                rules = replace(self.RULES, max_per_run=cap)
                messages, total = self.sign_in(fake).scan_trash_candidates(rules, NOW)
                self.assertEqual(total, 2500)
                self.assertEqual(len(fetches(fake)), expected_fetches)
                self.assertEqual(len(messages), expected_examined)
                self.assertGreaterEqual(plan_trash(messages, rules, NOW)[1], cap)

    def test_it_does_not_fetch_everything_when_the_cap_is_reached(self) -> None:
        fake = big_mailbox()
        self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertLess(len(fetches(fake)), 2500 // 200)
        self.assertEqual(len(fetches(fake)), 1)

    def test_the_cap_counts_eligible_messages_not_candidates(self) -> None:
        # Half of the old messages are not newsletters, so they are candidates but never eligible:
        # 200 eligible messages need about 400 candidates, i.e. two chunks.
        fake = FakeIMAP()
        fake.now = NOW
        fake.add_many(2500, first_day=NOW - timedelta(days=300), step=timedelta(hours=1),
                      unsubscribe=lambda i: UNSUB if i % 2 == 0 else None)
        rules = replace(self.RULES, max_per_run=100)
        messages, total = self.sign_in(fake).scan_trash_candidates(rules, NOW)
        self.assertEqual(total, 2500)
        self.assertEqual(len(fetches(fake)), 1)             # 100 of the first 200 qualify
        self.assertEqual(plan_trash(messages, rules, NOW)[1], 100)
        fake = FakeIMAP()
        fake.add_many(2500, first_day=NOW - timedelta(days=300), step=timedelta(hours=1),
                      unsubscribe=lambda i: UNSUB if i % 2 == 0 else None)
        rules = replace(self.RULES, max_per_run=101)
        messages, _total = self.sign_in(fake).scan_trash_candidates(rules, NOW)
        self.assertEqual(len(fetches(fake)), 2)
        self.assertEqual(len(messages), 400)

    def test_scan_limit_bounds_how_many_candidates_are_examined(self) -> None:
        for limit, expected_fetches in ((250, 2), (200, 1), (1, 1), (600, 3)):
            with self.subTest(scan_limit=limit):
                fake = big_mailbox(old_unsubscribe=False)    # nothing eligible, so only scan_limit stops it
                rules = replace(self.RULES, scan_limit=limit)
                messages, total = self.sign_in(fake).scan_trash_candidates(rules, NOW)
                self.assertEqual(total, 2500)                  # the server's count is not cut by scan_limit
                self.assertEqual(len(messages), limit)
                self.assertEqual([m.uid for m in messages], list(range(1, limit + 1)))
                self.assertEqual(len(fetches(fake)), expected_fetches)

    def test_all_candidates_are_read_when_there_are_few(self) -> None:
        fake = big_mailbox(old=150, recent=3000)
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual((len(messages), total, len(fetches(fake))), (150, 150, 1))

    def test_no_candidates_means_no_fetch(self) -> None:
        for gmail in (False, True):
            with self.subTest(gmail=gmail):
                fake = big_mailbox(gmail=gmail, old=0, recent=50)
                self.assertEqual(self.sign_in(fake).scan_trash_candidates(self.RULES, NOW), ([], 0))
                self.assertEqual(fetches(fake), [])
                fake = FakeIMAP(gmail=gmail)
                self.assertEqual(self.sign_in(fake).scan_trash_candidates(self.RULES, NOW), ([], 0))
                self.assertEqual(fetches(fake), [])

    def test_a_scan_limit_of_zero_sends_nothing(self) -> None:
        fake = big_mailbox(old=5, recent=5)
        session = self.sign_in(fake)
        for limit in (0, -1):
            self.assertEqual(session.scan_trash_candidates(replace(self.RULES, scan_limit=limit), NOW), ([], 0))
        self.assertEqual(fake.commands, ["LOGIN user@example.com ***"])

    def test_it_only_reads_never_changes_and_never_reads_a_body(self) -> None:
        fake = big_mailbox(old=300, recent=10)
        before = {m.uid: set(m.flags) for m in fake.folders["INBOX"]}
        self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        for line in fake.commands:
            self.assertTrue(line.startswith(("LOGIN", "CAPABILITY", "EXAMINE", "UID SEARCH", "UID FETCH")), line)
        self.assertEqual(fake.body_fetches, [])
        self.assertEqual({m.uid: set(m.flags) for m in fake.folders["INBOX"]}, before)

    def test_a_chunk_that_loses_a_message_is_still_fine(self) -> None:
        fake = big_mailbox(old=5, recent=0)
        original = fake.uid

        def hook(command: str, *args: Any) -> Any:
            if command.upper() == "SEARCH":
                fake.folders["INBOX"] = fake.folders["INBOX"][:3]   # two candidates vanish after the search
                typ, data = original(command, *args)
                return typ, [b"1 2 3 4 5"]
            return original(command, *args)

        fake.uid = hook  # type: ignore[assignment]
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual(([m.uid for m in messages], total), ([1, 2, 3], 5))


class GmailTrashSearchTests(TrashSearchCase):
    RULES = ScanTrashCandidatesTests.RULES

    def test_only_promotions_are_candidates_on_gmail(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.now = NOW
        old = NOW - timedelta(days=200)
        fake.add_message(subject="promo", promotion=True, unsubscribe=UNSUB, internal_date="05-Jun-2026 10:00:00 +0000",
                         date="Fri, 05 Jun 2026 10:00:00 +0000")
        fake.add_message(subject="newsletter, not Promotions", unsubscribe=UNSUB, internal_date="05-Jun-2026 10:00:00 +0000",
                         date="Fri, 05 Jun 2026 10:00:00 +0000")
        fake.add_message(subject="plain mail", internal_date="05-Jun-2026 10:00:00 +0000",
                         date="Fri, 05 Jun 2026 10:00:00 +0000")
        fake.add_message(subject="new promo", promotion=True, unsubscribe=UNSUB, internal_date="10-Dec-2026 10:00:00 +0000",
                         date="Thu, 10 Dec 2026 10:00:00 +0000")
        self.assertLess(old, NOW)
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual((total, [m.subject for m in messages]), (1, ["promo"]))
        self.assertTrue(messages[0].is_promotion)
        actions, eligible = plan_trash(messages, self.RULES, NOW)
        self.assertEqual((eligible, [a.reason for a in actions]), (1, ["promotion"]))

    def test_gmail_labels_are_requested_and_a_promotion_needs_no_unsubscribe_header(self) -> None:
        fake = big_mailbox(gmail=True, old=20, recent=0, old_unsubscribe=False)
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual(total, 20)
        self.assertIn("X-GM-LABELS", fetches(fake)[0])
        self.assertTrue(all(m.is_promotion for m in messages))
        self.assertEqual(plan_trash(messages, self.RULES, NOW)[1], 20)

    def test_the_gmail_search_is_not_cut_off_at_the_newest_2000(self) -> None:
        fake = big_mailbox(gmail=True)
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual((total, len(messages)), (2500, 200))
        self.assertEqual(len(searches(fake.commands)), 1)   # no SEARCH ALL, no second search for promotions


class OtherServerTrashSearchTests(TrashSearchCase):
    RULES = ScanTrashCandidatesTests.RULES

    def test_every_old_message_is_a_candidate_but_only_newsletters_are_planned(self) -> None:
        fake = FakeIMAP()
        fake.add_many(6, first_day=NOW - timedelta(days=300), step=timedelta(days=1),
                      unsubscribe=lambda i: UNSUB if i % 3 == 0 else None, from_="x@example.com")
        fake.add_many(2, first_day=NOW - timedelta(days=5), step=timedelta(days=1), unsubscribe=UNSUB)
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual((total, len(messages)), (6, 6))
        actions, eligible = plan_trash(messages, self.RULES, NOW)
        self.assertEqual((eligible, [a.uid for a in actions], {a.reason for a in actions}), (2, [1, 4], {"newsletter"}))
        self.assertFalse(any(m.is_promotion for m in messages))

    def test_no_gmail_extras_are_requested(self) -> None:
        fake = big_mailbox(old=5, recent=0)
        self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertNotIn("X-GM-LABELS", fetches(fake)[0])
        self.assertEqual(len([c for c in fake.commands if "X-GM-RAW" in c]), 0)


class ProtectionTests(TrashSearchCase):
    """Whatever the search finds, protected mail is never planned."""
    RULES = Rules(older_than_days=90, scan_limit=2000, max_per_run=200, protected_labels=["Keep"],
                  allow_senders=["boss@example.com"])

    def fill(self, gmail: bool) -> FakeIMAP:
        fake = FakeIMAP(gmail=gmail)
        fake.now = NOW
        when = {"internal_date": "05-Jun-2026 10:00:00 +0000", "date": "Fri, 05 Jun 2026 10:00:00 +0000",
                "unsubscribe": UNSUB, "promotion": gmail}
        fake.add_message(subject="ok to move", **when)                                      # 1
        fake.add_message(subject="starred", flags=["\\Flagged"], **when)                    # 2
        fake.add_message(subject="draft", flags=["\\Draft"], **when)                        # 3
        fake.add_message(subject="already deleted", flags=["\\Deleted"], **when)            # 4
        fake.add_message(subject="boss", from_="Boss <boss@example.com>", **when)           # 5
        fake.add_message(subject="Your receipt", **when)                                    # 6
        fake.add_message(subject="keyword", flags=["Important"], **when)                    # 7
        if gmail:
            fake.add_message(subject="important", labels=["\\Important"], **when)           # 8
            fake.add_message(subject="user label", labels=["Taxes"], **when)                # 9
            fake.add_message(subject="protected label", labels=["Keep"], **when)            # 10
            fake.add_message(subject="own label is fine", labels=["Bot/Newsletters"], **when)  # 11
        return fake

    def check(self, gmail: bool, expected: List[int]) -> None:
        fake = self.fill(gmail)
        messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
        self.assertEqual(total, len(fake.folders["INBOX"]))     # all of them are candidates on the server
        actions, eligible = plan_trash(messages, self.RULES, NOW)
        self.assertEqual(sorted(a.uid for a in actions), expected)
        self.assertEqual(eligible, len(expected))

    def test_generic_server(self) -> None:
        self.check(False, [1])

    def test_gmail(self) -> None:
        self.check(True, [1, 11])

    def test_unreadable_flags_or_labels_count_as_protected(self) -> None:
        for gmail, attribute in ((False, "omit_flags"), (True, "omit_flags"), (True, "omit_labels")):
            with self.subTest(gmail=gmail, attribute=attribute):
                fake = self.fill(gmail)
                setattr(fake, attribute, True)
                messages, total = self.sign_in(fake).scan_trash_candidates(self.RULES, NOW)
                self.assertGreater(total, 0)
                self.assertTrue(all(m.protected_unknown for m in messages))
                self.assertEqual(plan_trash(messages, self.RULES, NOW), ([], 0))


class ApplyAfterCandidateScanTests(TrashSearchCase):
    RULES = Rules(older_than_days=90, scan_limit=2000, max_per_run=5)

    def plan(self, session: MailSession, rules: Optional[Rules] = None) -> Any:
        rules = rules or self.RULES
        messages, _total = session.scan_trash_candidates(rules, NOW)
        return plan_trash(messages, rules, NOW)[0]

    def test_apply_moves_only_the_planned_messages_and_writes_the_log_first(self) -> None:
        for gmail in (False, True):
            with self.subTest(gmail=gmail):
                fake = big_mailbox(gmail=gmail, old=300, recent=300)
                session = self.sign_in(fake)
                actions = self.plan(session)
                self.assertEqual([a.uid for a in actions], [1, 2, 3, 4, 5])
                log = self.new_log()
                seen = {}

                def hook(line: str) -> Any:
                    if line.startswith(("UID MOVE", "UID COPY")) and "first" not in seen:
                        seen["first"] = line
                        seen["exists"] = log.path.exists()
                        if log.path.exists():
                            seen["entries"] = json.loads(log.path.read_text(encoding="utf-8"))["entries"]
                    return None

                fake.fail_when = hook
                result = session.apply_trash(actions, log, self.RULES)
                self.assertEqual((result.done, result.skipped, len(result.failed)), (5, 0, 0))
                self.assertTrue(seen["exists"], "the undo log must exist before the first message moves")
                # one batch: all five entries are on disk, pending, before the single move command
                self.assertEqual([(e["uid"], e["state"]) for e in seen["entries"]], [(u, "pending") for u in range(1, 6)])
                trash_uids = fake.uids(fake.trash_name)
                self.assertEqual(len(trash_uids), 5)
                remaining = fake.uids("INBOX")
                self.assertEqual(remaining, list(range(6, 601)))   # only the five planned messages left INBOX
                saved = UndoLog.load(log.path)
                self.assertEqual([(e["uid"], e["action"], e["state"]) for e in saved.entries],
                                 [(u, "trash", "done") for u in range(1, 6)])
                self.assertEqual(saved.meta["uidvalidity"], {"INBOX": fake.uidvalidity["INBOX"]})
                for line in fake.commands:     # trash only: nothing was flagged or expunged on Gmail
                    if gmail:
                        self.assertFalse(line.startswith(("EXPUNGE", "UID EXPUNGE", "CLOSE")), line)
                        self.assertNotIn("Deleted", line)

    def test_a_message_starred_after_the_scan_is_skipped_at_apply_time(self) -> None:
        fake = big_mailbox(old=50, recent=0)
        session = self.sign_in(fake)
        actions = self.plan(session)
        fake.message("INBOX", 2).flags.add("\\Flagged")
        result = session.apply_trash(actions, self.new_log(), self.RULES)
        self.assertEqual((result.done, result.skipped), (4, 1))
        self.assertIn(2, fake.uids("INBOX"))
        self.assertEqual(len(session.skip_reasons), 1)

    def test_the_scan_remembers_message_ids_for_the_apply_time_check(self) -> None:
        fake = big_mailbox(old=50, recent=0)
        session = self.sign_in(fake)
        actions = [replace(a, message_id="") for a in self.plan(session)]   # only the session's own memory is left
        fake.message("INBOX", 1).headers = fake.message("INBOX", 1).headers.replace(b"Message-ID: <INBOX-1@", b"Message-ID: <other-1@")
        result = session.apply_trash(actions, self.new_log(), self.RULES)
        self.assertEqual((result.done, result.skipped), (4, 1))
        self.assertIn("different message", session.skip_reasons[0][1])
        self.assertIn(1, fake.uids("INBOX"))

    def test_a_renumbered_folder_changes_nothing(self) -> None:
        fake = big_mailbox(old=50, recent=0)
        session = self.sign_in(fake)
        actions = self.plan(session)
        self.assertTrue(all(a.uidvalidity == fake.uidvalidity["INBOX"] for a in actions))
        fake.bump_uidvalidity("INBOX")
        with self.assertRaises(FolderChanged):
            session.apply_trash(actions, self.new_log(), self.RULES)
        self.assertEqual(len(fake.uids("INBOX")), 50)
        self.assertEqual(fake.uids(fake.trash_name), [])

    def test_undo_brings_the_messages_back(self) -> None:
        fake = big_mailbox(old=50, recent=0)
        session = self.sign_in(fake)
        log = self.new_log()
        session.apply_trash(self.plan(session), log, self.RULES)
        self.assertEqual(len(fake.uids("INBOX")), 45)
        result = session.undo(UndoLog.load(log.path))
        self.assertEqual((result.done, len(result.failed)), (5, 0))
        self.assertEqual(len(fake.uids("INBOX")), 50)


class FolderSizeTests(TrashSearchCase):
    def test_folder_size_is_the_number_of_messages(self) -> None:
        fake = big_mailbox(old=30, recent=12)
        self.assertEqual(self.sign_in(fake).folder_size(Rules()), 42)
        fake = FakeIMAP()
        self.assertEqual(self.sign_in(fake).folder_size(Rules()), 0)

    def test_no_extra_command_once_the_folder_has_been_read(self) -> None:
        fake = big_mailbox(old=30, recent=12)
        session = self.sign_in(fake)
        session.scan(Rules())
        before = list(fake.commands)
        self.assertEqual(session.folder_size(Rules()), 42)
        self.assertEqual(fake.commands, before)

    def test_it_reads_the_folder_of_the_rules(self) -> None:
        fake = FakeIMAP()
        fake.add_message("Archive")
        fake.add_message("Archive")
        fake.add_message()
        session = self.sign_in(fake)
        self.assertEqual(session.folder_size(Rules(scan_folder="Archive")), 2)
        self.assertEqual(session.folder_size(Rules(scan_folder="INBOX")), 1)
        self.assertEqual([c for c in fake.commands if c.startswith(("SELECT", "EXAMINE"))],
                         ['EXAMINE "Archive"', 'EXAMINE "INBOX"'])


# ------------------------------------------------------------------ the real imaplib client

HDR = (b"From: Shop <deals@example.com>\r\nSubject: Sale\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
       b"List-Unsubscribe: <mailto:u@example.com>\r\nMessage-ID: <m1@example.com>\r\n\r\n")


def scripted(gmail: bool, hits: bytes = b"SEARCH 5 9 12", exists: Optional[bytes] = b"* 82530 EXISTS\r\n") -> Any:
    """A server that answers like the exchanges checked on one real Gmail inbox (shapes only)."""

    def handle(tag: str, command: str) -> Optional[bytes]:
        if command.startswith("CAPABILITY"):
            return ok(tag, b"CAPABILITY IMAP4rev1 MOVE UIDPLUS" + (b" X-GM-EXT-1" if gmail else b""))
        if command.startswith(("SELECT", "EXAMINE")):
            return (exists or b"") + b"* OK [UIDVALIDITY 7] x\r\n" + tag.encode() + b" OK [READ-ONLY] done\r\n"
        if command.startswith("UID SEARCH"):
            return ok(tag, hits)
        if command.startswith("UID FETCH"):
            wanted = command.split()[2].split(",")
            out = b""
            for number, uid in enumerate(wanted, 1):
                labels = b" X-GM-LABELS (\\Inbox)" if gmail else b""
                out += (b'* %d FETCH (UID %s FLAGS (\\Seen)%s INTERNALDATE "01-Jan-2024 00:00:00 +0000" RFC822.SIZE 99'
                        b" BODY[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)] {%d}\r\n"
                        % (number, uid.encode(), labels, len(HDR))) + HDR + b")\r\n"
            return out + tag.encode() + b" OK done\r\n"
        return None

    return handle


class ExactCommandTests(unittest.TestCase):
    """The command lines the real imaplib puts on the wire, pinned to the syntax that was checked
    read-only on one real Gmail inbox (counts only, nothing was changed)."""

    def server(self, gmail: bool, **kwargs: Any) -> ScriptedServer:
        server = ScriptedServer(scripted(gmail, **kwargs))
        self.addCleanup(server.shutdown)
        return server

    def test_gmail_promotions_search_line(self) -> None:
        server = self.server(True)
        uids = server.session().trash_candidate_uids(Rules(older_than_days=90), NOW)
        self.assertEqual(uids, [5, 9, 12])
        self.assertIn('UID SEARCH X-GM-RAW "category:promotions older_than:90d"', server.commands)
        self.assertEqual(searches(server.commands), ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"'])
        self.assertIn('EXAMINE "INBOX"', server.commands)   # read-only
        self.assertFalse([c for c in server.commands if c.startswith("SELECT")])

    def test_gmail_search_line_follows_the_number_of_days(self) -> None:
        server = self.server(True)
        server.session().trash_candidate_uids(Rules(older_than_days=30), NOW)
        self.assertEqual(searches(server.commands), ['UID SEARCH X-GM-RAW "category:promotions older_than:30d"'])

    def test_other_servers_search_before_a_date(self) -> None:
        server = self.server(False)
        uids = server.session().trash_candidate_uids(Rules(older_than_days=90), NOW)
        self.assertEqual(uids, [5, 9, 12])
        self.assertEqual(searches(server.commands), ["UID SEARCH BEFORE 22-Sep-2026"])
        self.assertIn('EXAMINE "INBOX"', server.commands)

    def test_the_date_has_an_english_month_and_two_digit_day(self) -> None:
        for month in range(1, 13):
            with self.subTest(month=month):
                server = self.server(False)
                cutoff = datetime(2026, month, 3, 12, 0, tzinfo=UTC)
                server.session().trash_candidate_uids(Rules(older_than_days=90), cutoff + timedelta(days=90))
                self.assertEqual(searches(server.commands), ["UID SEARCH BEFORE 03-%s-2026" % ENGLISH[month - 1]])

    def test_a_full_trash_scan_through_real_imaplib(self) -> None:
        for gmail in (True, False):
            with self.subTest(gmail=gmail):
                server = self.server(gmail)
                messages, total = server.session().scan_trash_candidates(Rules(), NOW)
                self.assertEqual((total, [m.uid for m in messages]), (3, [5, 9, 12]))
                self.assertTrue(all(m.uidvalidity == 7 for m in messages))
                self.assertEqual([m.is_promotion for m in messages], [gmail] * 3)
                self.assertEqual(len([c for c in server.commands if c.startswith("UID FETCH")]), 1)
                fetch = [c for c in server.commands if c.startswith("UID FETCH")][0]
                self.assertTrue(fetch.startswith("UID FETCH 5,9,12 (UID FLAGS INTERNALDATE RFC822.SIZE"), fetch)
                self.assertIn("BODY.PEEK[HEADER.FIELDS", fetch)
                self.assertEqual(("X-GM-LABELS" in fetch), gmail)

    def test_no_hits_means_no_fetch_through_real_imaplib(self) -> None:
        server = self.server(True, hits=b"SEARCH")
        self.assertEqual(server.session().scan_trash_candidates(Rules(), NOW), ([], 0))
        self.assertEqual([c for c in server.commands if c.startswith("UID FETCH")], [])

    def test_folder_size_comes_from_exists_with_no_extra_command(self) -> None:
        server = self.server(True)
        session = server.session()
        session.trash_candidate_uids(Rules(), NOW)
        count = len(server.commands)
        self.assertEqual(session.folder_size(Rules()), 82530)
        self.assertEqual(len(server.commands), count)

    def test_folder_size_counts_when_the_server_gave_no_exists(self) -> None:
        server = self.server(False, hits=b"SEARCH 1 2 3 4", exists=None)
        self.assertEqual(server.session().folder_size(Rules()), 4)
        self.assertEqual(searches(server.commands), ["UID SEARCH ALL"])


class CommandLineEndToEndTests(TrashSearchCase):
    """`cleanup trash` and `cleanup report` with the real planner and the real MailSession on FakeIMAP
    (only the connection is replaced), on a mailbox whose old mail is hidden behind 2100 newer messages."""

    def setUp(self) -> None:
        super().setUp()
        env = {"CLEANUP_HOME": str(self.dir / "home"), "CLEANUP_IMAP_HOST": "imap.example.org",
               "CLEANUP_IMAP_USER": "me@example.org", "CLEANUP_IMAP_PASSWORD": PASSWORD}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake: Optional[FakeIMAP] = None
        patcher = mock.patch.object(cli.MailSession, "connect", side_effect=self.connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("cleanup.cli._is_tty", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self, creds: Any, **_kwargs: Any) -> MailSession:
        assert self.fake is not None
        self.fake.login(creds.username, creds.password)
        return MailSession(self.fake, [creds.password])

    def mailbox(self, *, gmail: bool = False, old: int = 300, old_unsubscribe: bool = True) -> FakeIMAP:
        now = datetime.now(timezone.utc)
        fake = FakeIMAP(gmail=gmail)
        fake.add_many(old, first_day=now - timedelta(days=400), step=timedelta(hours=1),
                      unsubscribe=UNSUB if old_unsubscribe else None, promotion=gmail, subject="Old sale")
        fake.add_many(2100, first_day=now - timedelta(days=5), step=timedelta(minutes=1),
                      unsubscribe=UNSUB, promotion=gmail, subject="Fresh sale")
        self.fake = fake
        return fake

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_trash_dry_run_finds_the_old_mail_and_changes_nothing(self) -> None:
        for gmail in (False, True):
            with self.subTest(gmail=gmail):
                fake = self.mailbox(gmail=gmail)
                code, out, err = self.run_cli("trash")
                self.assertEqual((code, err), (0, ""))
                self.assertIn("Looked at the oldest 200 of 300 candidates older than 90 days (the server's count).", out)
                self.assertIn("200 messages older than 90 days to move to Trash:", out)
                self.assertIn("Old sale", out)
                self.assertNotIn("Fresh sale", out)
                self.assertIn("100 more candidates not looked at yet; run 'cleanup trash' again", out)
                self.assertIn("Dry run: nothing was changed.", out)
                self.assertEqual(len(fake.uids("INBOX")), 2400)
                self.assertFalse([c for c in fake.commands if c.startswith(("UID MOVE", "UID COPY", "UID STORE"))])
                self.assertEqual(len([c for c in fake.commands if c.startswith("UID FETCH")]), 1)

    def test_trash_apply_moves_at_most_max_per_run_oldest_first(self) -> None:
        fake = self.mailbox()
        code, out, err = self.run_cli("trash", "--apply", "--max", "50")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Moved: 50, skipped: 0, failed: 0.", out)
        self.assertEqual(fake.uids("INBOX")[0], 51)                       # 1..50 were the oldest
        self.assertEqual(sorted(fake.uids(fake.trash_name)), list(range(1, 51)))
        undo = list((self.dir / "home" / "undo").glob("mail-*.json"))
        self.assertEqual(len(undo), 1)
        self.assertEqual(len(UndoLog.load(undo[0]).entries), 50)

    def test_running_trash_again_reaches_the_next_batch(self) -> None:
        fake = self.mailbox()
        self.run_cli("trash", "--apply", "--max", "200")
        code, out, _err = self.run_cli("trash", "--apply", "--max", "200")
        self.assertEqual(code, 0)
        self.assertIn("Looked at the oldest 100 of 100 candidates", out)
        self.assertEqual(len(fake.uids(fake.trash_name)), 300)
        self.assertEqual(len(fake.uids("INBOX")), 2100)
        code, out, _err = self.run_cli("trash", "--apply")
        self.assertIn("Looked at the oldest 0 of 0 candidates", out)
        self.assertIn("Nothing to move to Trash.", out)

    def test_trash_explains_when_every_candidate_is_protected(self) -> None:
        fake = self.mailbox(old=40)
        for message in fake.folders["INBOX"][:40]:
            message.flags.add("\\Flagged")
        code, out, _err = self.run_cli("trash")
        self.assertEqual(code, 0)
        self.assertIn("Looked at the oldest 40 of 40 candidates", out)
        self.assertIn("Nothing to move to Trash.", out)
        self.assertIn("None of the oldest 40 candidates can be moved", out)

    def test_trash_explains_when_old_mail_is_not_newsletters(self) -> None:
        self.mailbox(old=40, old_unsubscribe=False)
        _code, out, _err = self.run_cli("trash")
        self.assertIn("None of the oldest 40 candidates can be moved", out)
        self.assertIn("not a newsletter", out)

    def test_trash_scan_limit_from_a_rules_file(self) -> None:
        self.mailbox(old=500, old_unsubscribe=False)
        rules = self.dir / "rules.json"
        rules.write_text(json.dumps({"scan_limit": 300}), encoding="utf-8")
        _code, out, _err = self.run_cli("trash", "--rules", str(rules))
        self.assertIn("Looked at the oldest 300 of 500 candidates", out)   # scan_limit cuts the last chunk short
        self.assertIn("Raise scan_limit (now 300) in a rules file", out)

    def test_report_shows_the_whole_folder_and_the_server_count(self) -> None:
        self.mailbox(old=300)
        code, out, err = self.run_cli("report")
        self.assertEqual((code, err), (0, ""))
        flat = " ".join(out.split())
        self.assertIn("Messages scanned: 2000", flat)
        self.assertIn("Inbox size: 2400 messages; the lists below use the newest 2000.", flat)
        self.assertIn("Among the newest 2000 scanned, eligible to move to Trash: 0", flat)
        self.assertIn("On the server: 300 messages older than 90 days match the trash search", flat)
        self.assertNotIn("Would move to Trash", out)

    def test_label_says_it_looked_at_the_newest_messages_only(self) -> None:
        self.mailbox(old=300)
        _code, out, _err = self.run_cli("label")
        self.assertIn("Looked at the newest 2000 of 2400 messages.", out)


if __name__ == "__main__":
    unittest.main()
