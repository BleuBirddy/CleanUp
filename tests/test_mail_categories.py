# SPDX-License-Identifier: GPL-3.0-or-later
"""Cleaning Gmail categories other than Promotions with `trash` (social, updates, forums).

Covers the fake's category model, the planner (per-category ages, the Updates subject filter, protection in every
category), the candidate search (one `X-GM-RAW "category:<c> older_than:<N>d"` per category, through the real
imaplib client too), the apply-time re-check, the report counts and `cleanup trash --category`. FakeIMAP and a
scripted server only: no network, no real mailbox. Nothing here shows how a real Gmail answers for social,
updates or forums; only the Promotions search was checked on a real inbox.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli
from cleanup.mail_imap import MailSession, add_server_counts
from cleanup.mail_plan import (UPDATES_PROTECTED_WORDS, build_report, category_age_days, format_report,
                               plan_trash)
from cleanup.models import MessageInfo, Report, Rules, TrashAction
from cleanup.rules import CategoryError
from cleanup.undo import UndoLog

from tests.fake_imap import FakeIMAP, PASSWORD
from tests.scripted_imap import ScriptedServer, ok

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
UNSUB = "<mailto:unsubscribe@example.com>"
CATEGORIES = ("promotions", "social", "updates", "forums")


def days_ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def info(uid: int = 1, *, category: str = "social", age: int = 400, subject: str = "Hello",
         is_promotion: bool = False, **kwargs: Any) -> MessageInfo:
    base: Dict[str, Any] = dict(uid=uid, folder="INBOX", from_addr="news@example.com", from_domain="example.com",
                                subject=subject, date=days_ago(age), list_unsubscribe=None, size=1000,
                                flags=frozenset(), labels=frozenset(), message_id="<m%d@example.com>" % uid,
                                is_promotion=is_promotion, uidvalidity=1000, internal_date=days_ago(age),
                                category=category)
    base.update(kwargs)
    return MessageInfo(**base)


def rules(*categories: str, **kwargs: Any) -> Rules:
    return Rules(trash_categories=list(categories) or ["promotions"], older_than_days=90, **kwargs)


def planned(msgs: List[MessageInfo], r: Rules) -> List[Tuple[int, str]]:
    return [(a.uid, a.reason) for a in plan_trash(msgs, r, NOW)[0]]


# ---------------------------------------------------------------------------- the fake

class FakeCategoryTests(unittest.TestCase):
    """The fake models the four Gmail categories (so the tests below stand on something checked)."""

    def search(self, fake: FakeIMAP, *args: str) -> List[int]:
        fake.login("user@example.com", PASSWORD)
        fake.select("INBOX", readonly=True)
        typ, data = fake.uid("SEARCH", *args)
        self.assertEqual(typ, "OK")
        return [int(n) for n in data[0].split()]

    def mailbox(self) -> FakeIMAP:
        fake = FakeIMAP(gmail=True)
        fake.now = NOW
        old = "05-Jun-2026 10:00:00 +0000"
        fake.add_message(promotion=True, internal_date=old)            # 1: promotions, the old way
        fake.add_message(category="social", internal_date=old)         # 2
        fake.add_message(category="updates", internal_date=old)        # 3
        fake.add_message(category="forums", internal_date=old)         # 4
        fake.add_message(category="primary", internal_date=old)        # 5
        fake.add_message(internal_date=old)                            # 6: no category
        fake.add_message(category="social", internal_date="10-Dec-2026 10:00:00 +0000")   # 7: recent
        fake.add_message(category="promotions", internal_date=old)     # 8: promotions, named
        return fake

    def test_each_category_matches_only_its_messages(self) -> None:
        fake = self.mailbox()
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:promotions older_than:90d"'), [1, 8])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:social older_than:90d"'), [2])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:updates older_than:90d"'), [3])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:forums older_than:90d"'), [4])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:social"'), [2, 7])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:social older_than:5d"'), [2, 7])

    def test_a_message_can_carry_two_categories(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message(category="social", also_in=["updates"])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:social"'), [1])
        self.assertEqual(self.search(fake, "X-GM-RAW", '"category:updates"'), [1])

    def test_a_uid_set_limits_the_answer(self) -> None:
        fake = self.mailbox()
        self.assertEqual(self.search(fake, "UID", "2,7:8", "X-GM-RAW", '"category:social"'), [2, 7])
        self.assertEqual(self.search(fake, "UID", "3:4", "X-GM-RAW", '"category:social"'), [])

    def test_unknown_categories_are_a_bad_command(self) -> None:
        import imaplib
        for query in ('"category:purchases"', '"category:social category:updates"'):
            with self.subTest(query):
                with self.assertRaises(imaplib.IMAP4.error):
                    self.search(self.mailbox(), "X-GM-RAW", query)

    def test_copies_keep_the_category(self) -> None:
        fake = self.mailbox()
        fake.login("user@example.com", PASSWORD)
        fake.select("INBOX")
        fake.uid("COPY", "2", '"[Gmail]/Trash"')
        self.assertEqual(fake.folders["[Gmail]/Trash"][0].gm_category, "social")


# ---------------------------------------------------------------------------- the planner

class AgeTests(unittest.TestCase):
    def test_default_ages(self) -> None:
        r = Rules()
        self.assertEqual([(c, category_age_days(r, c)) for c in CATEGORIES],
                         [("promotions", 90), ("social", 90), ("updates", 365), ("forums", 90)])

    def test_updates_follow_a_longer_older_than_days(self) -> None:
        r = Rules(older_than_days=500)
        self.assertEqual((category_age_days(r, "updates"), category_age_days(r, "social")), (500, 500))
        self.assertEqual(category_age_days(Rules(older_than_days=30), "updates"), 365)

    def test_an_explicit_entry_wins_and_may_be_below_a_year(self) -> None:
        r = Rules(older_than_days=90, category_age_days={"updates": 30, "social": 400})
        self.assertEqual([category_age_days(r, c) for c in CATEGORIES], [90, 400, 30, 90])

    def test_plan_uses_the_age_of_each_messages_own_category(self) -> None:
        msgs = [info(1, category="social", age=100), info(2, category="updates", age=100),
                info(3, category="updates", age=400), info(4, category="forums", age=100)]
        self.assertEqual(sorted(planned(msgs, rules("social", "updates", "forums"))),
                         [(1, "social"), (3, "updates"), (4, "forums")])

    def test_an_explicit_age_for_updates_below_a_year_applies(self) -> None:
        msgs = [info(1, category="updates", age=100)]
        self.assertEqual(planned(msgs, rules("updates")), [])
        self.assertEqual(planned(msgs, rules("updates", category_age_days={"updates": 30})), [(1, "updates")])

    def test_age_is_strict_for_every_category(self) -> None:
        for category, days in (("social", 90), ("updates", 365), ("forums", 90)):
            with self.subTest(category):
                r = rules(category)
                self.assertEqual(planned([info(1, category=category, age=days)], r), [])
                self.assertEqual(planned([info(1, category=category, age=days + 1)], r), [(1, category)])


class SelectionTests(unittest.TestCase):
    def test_only_selected_categories_are_planned(self) -> None:
        msgs = [info(i + 1, category=c) for i, c in enumerate(CATEGORIES)]
        for chosen in (("promotions",), ("social",), ("updates", "forums"), CATEGORIES):
            with self.subTest(chosen):
                got = {uid for uid, _reason in planned(msgs, rules(*chosen))}
                self.assertEqual(got, {i + 1 for i, c in enumerate(CATEGORIES) if c in chosen})

    def test_reasons_are_the_category_name_and_promotion_for_promotions(self) -> None:
        msgs = [info(1, category="promotions"), info(2, category="social"), info(3, category="updates"),
                info(4, category="forums")]
        self.assertEqual(dict(planned(msgs, rules(*CATEGORIES))),
                         {1: "promotion", 2: "social", 3: "updates", 4: "forums"})

    def test_actions_carry_their_category(self) -> None:
        actions = plan_trash([info(1, category="social")], rules("social"), NOW)[0]
        self.assertEqual((actions[0].reason, actions[0].category), ("social", "social"))

    def test_old_style_promotion_flag_still_means_promotions(self) -> None:
        legacy = info(1, category="", is_promotion=True)
        self.assertEqual(planned([legacy], rules("promotions")), [(1, "promotion")])
        self.assertEqual(plan_trash([legacy], rules("promotions"), NOW)[0][0].category, "promotions")
        # not selected: it is neither a promotion for this run nor a "newsletter" by the back door
        self.assertEqual(planned([replace(legacy, list_unsubscribe=UNSUB)], rules("social")), [])

    def test_primary_and_unknown_categories_are_never_planned_even_if_code_selects_them(self) -> None:
        for name in ("primary", "purchases", "spam", ""):
            with self.subTest(name):
                msg = info(1, category=name or "primary")
                self.assertEqual(planned([msg], Rules(trash_categories=[name or "primary"], older_than_days=1)), [])

    def test_a_message_without_a_category_is_still_a_newsletter_by_its_header(self) -> None:
        news = info(1, category="", list_unsubscribe=UNSUB, age=100)
        self.assertEqual(planned([news], rules("social")), [(1, "newsletter")])
        self.assertEqual(planned([replace(news, list_unsubscribe=None)], rules("social")), [])

    def test_oldest_first_across_categories(self) -> None:
        msgs = [info(1, category="social", age=200), info(2, category="updates", age=900),
                info(3, category="forums", age=500), info(4, category="social", age=300)]
        self.assertEqual([uid for uid, _r in planned(msgs, rules("social", "updates", "forums"))], [2, 3, 4, 1])

    def test_the_cap_applies_to_the_union(self) -> None:
        msgs = [info(i, category=("social", "updates")[i % 2], age=400 + i) for i in range(1, 11)]
        actions, eligible = plan_trash(msgs, rules("social", "updates", max_per_run=4), NOW)
        self.assertEqual((len(actions), eligible), (4, 10))


class ProtectionInEveryCategoryTests(unittest.TestCase):
    def test_protected_mail_is_never_planned_in_any_category(self) -> None:
        r = rules(*CATEGORIES, protected_labels=["Keep"], allow_senders=["boss@example.com", "vip.example"])
        cases = {
            "starred": dict(flags=frozenset({"\\Flagged"})),
            "draft": dict(flags=frozenset({"\\Draft"})),
            "deleted": dict(flags=frozenset({"\\Deleted"})),
            "important keyword": dict(flags=frozenset({"Important"})),
            "thunderbird tag": dict(flags=frozenset({"$label1"})),
            "Important label": dict(labels=frozenset({"\\Important"})),
            "user label": dict(labels=frozenset({"Taxes"})),
            "protected label": dict(labels=frozenset({"Keep"})),
            "allowed address": dict(from_addr="boss@example.com", from_domain="example.com"),
            "allowed domain": dict(from_addr="x@mail.vip.example", from_domain="mail.vip.example"),
            "unreadable sender": dict(from_addr="", from_domain="", protected_unknown=True),
            "unreadable flags": dict(protected_unknown=True),
        }
        for category in CATEGORIES:
            for name, extra in cases.items():
                with self.subTest(category=category, case=name):
                    msg = info(1, category=category, age=2000, **extra)
                    self.assertEqual(plan_trash([msg], r, NOW), ([], 0))

    def test_the_tool_own_label_does_not_protect(self) -> None:
        msg = info(1, category="social", labels=frozenset({"Bot/Newsletters", "\\Inbox"}))
        self.assertEqual(planned([msg], rules("social")), [(1, "social")])

    def test_no_date_means_not_eligible(self) -> None:
        for category in CATEGORIES:
            self.assertEqual(plan_trash([info(1, category=category, date=None, internal_date=None)],
                                        rules(category), NOW), ([], 0))

    def test_an_old_date_header_on_fresh_mail_does_not_make_it_old(self) -> None:
        msg = info(1, category="social", date=days_ago(900), internal_date=days_ago(2))
        self.assertEqual(planned([msg], rules("social")), [])

    def test_receipt_subjects_are_kept_in_every_category(self) -> None:
        for category in CATEGORIES:
            for subject in ("Your receipt", "INVOICE 42", "Your order is here", "Order confirmation"):
                with self.subTest(category=category, subject=subject):
                    self.assertEqual(planned([info(1, category=category, subject=subject)], rules(category)), [])


class UpdatesSubjectFilterTests(unittest.TestCase):
    WORDS = ["receipt", "invoice", "order", "statement", "bill", "payment", "paid", "confirmation", "confirm",
             "booking", "reservation", "ticket", "itinerary", "shipped", "shipping", "delivery", "delivered",
             "tracking", "security", "password", "verification", "verify", "sign-in", "sign in", "login", "code",
             "tax", "1099", "w-2", "policy", "renewal", "subscription", "appointment", "refund", "return", "account"]

    def test_the_word_list_is_exactly_the_specified_one(self) -> None:
        self.assertEqual(list(UPDATES_PROTECTED_WORDS), self.WORDS)

    def test_every_word_protects_an_updates_message_in_any_case(self) -> None:
        r = rules("updates")
        for word in self.WORDS:
            for subject in ("About your %s today" % word, ("About your %s today" % word).upper(),
                            "%s" % word.title(), "pre%sfix" % word):
                with self.subTest(word=word, subject=subject):
                    self.assertEqual(planned([info(1, category="updates", subject=subject)], r), [])

    def test_a_harmless_updates_subject_is_still_eligible(self) -> None:
        r = rules("updates")
        for subject in ("Weekly digest", "Your photo memories", "New features in the app", "", "Hello"):
            with self.subTest(subject):
                self.assertEqual(planned([info(1, category="updates", subject=subject)], r), [(1, "updates")])

    def test_the_filter_holds_with_an_explicit_short_age(self) -> None:
        r = rules("updates", category_age_days={"updates": 1})
        self.assertEqual(planned([info(1, category="updates", age=5, subject="Your tax form")], r), [])
        self.assertEqual(planned([info(1, category="updates", age=5, subject="Photo memories")], r), [(1, "updates")])

    def test_the_broad_list_does_not_apply_to_other_categories(self) -> None:
        for category in ("social", "forums", "promotions"):
            for word in self.WORDS:
                if word in ("receipt", "invoice"):
                    continue   # the narrow receipt rule below applies everywhere
                subject = "Something about %s" % word
                with self.subTest(category=category, word=word):
                    self.assertEqual(len(planned([info(1, category=category, subject=subject)], rules(category))), 1)

    def test_social_with_the_word_order_is_eligible_but_your_order_is_not(self) -> None:
        r = rules("social")
        self.assertEqual(planned([info(1, category="social", subject="Order of the day in your group")], r),
                         [(1, "social")])
        self.assertEqual(planned([info(1, category="social", subject="Your order has shipped")], r), [])

    def test_the_filter_only_looks_at_updates(self) -> None:
        # same subject, same age: kept as an update, moved as forums
        msgs = [info(1, category="updates", subject="Your password"), info(2, category="forums", subject="Your password")]
        self.assertEqual(planned(msgs, rules("updates", "forums", category_age_days={"updates": 30})), [(2, "forums")])


# ---------------------------------------------------------------------------- the candidate search

def old_fake(**kwargs: Any) -> FakeIMAP:
    fake = FakeIMAP(gmail=True, **kwargs)
    fake.now = NOW
    return fake


def add(fake: FakeIMAP, category: str, days: int, subject: str = "Newsletter", **kwargs: Any) -> Any:
    when = days_ago(days)
    return fake.add_message(category=category, subject=subject, date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                            internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"), **kwargs)


class CandidateSearchTests(unittest.TestCase):
    def sign_in(self, fake: FakeIMAP) -> MailSession:
        fake.login("user@example.com", PASSWORD)
        return MailSession(fake, [PASSWORD])

    def searches(self, fake: FakeIMAP) -> List[str]:
        return [c for c in fake.commands if c.startswith("UID SEARCH")]

    def test_one_search_per_category_each_with_its_own_age(self) -> None:
        fake = old_fake()
        add(fake, "social", 100)
        session = self.sign_in(fake)
        session.trash_candidate_uids(Rules(trash_categories=["social", "updates", "forums"], older_than_days=90), NOW)
        self.assertEqual(self.searches(fake), ['UID SEARCH X-GM-RAW "category:social older_than:90d"',
                                               'UID SEARCH X-GM-RAW "category:updates older_than:365d"',
                                               'UID SEARCH X-GM-RAW "category:forums older_than:90d"'])

    def test_explicit_ages_are_used_on_the_wire(self) -> None:
        fake = old_fake()
        self.sign_in(fake).trash_candidate_uids(
            Rules(trash_categories=["updates", "social"], older_than_days=90,
                  category_age_days={"updates": 30, "social": 700}), NOW)
        self.assertEqual(self.searches(fake), ['UID SEARCH X-GM-RAW "category:updates older_than:30d"',
                                               'UID SEARCH X-GM-RAW "category:social older_than:700d"'])

    def test_the_default_is_still_one_promotions_search(self) -> None:
        fake = old_fake()
        self.sign_in(fake).trash_candidate_uids(Rules(), NOW)
        self.assertEqual(self.searches(fake), ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"'])

    def test_the_union_is_oldest_first_and_counts_each_message_once(self) -> None:
        fake = old_fake()
        add(fake, "social", 150)                      # 1
        add(fake, "updates", 500)                     # 2
        add(fake, "social", 400, also_in=["updates"])  # 3: in both categories
        add(fake, "forums", 200)                      # 4: not selected
        add(fake, "social", 10)                       # 5: too new
        session = self.sign_in(fake)
        r = Rules(trash_categories=["social", "updates"], older_than_days=90)
        self.assertEqual(session.trash_candidate_uids(r, NOW), [1, 2, 3])
        messages, total = session.scan_trash_candidates(r, NOW)
        self.assertEqual((total, [m.uid for m in messages]), (3, [1, 2, 3]))

    def test_a_message_found_by_two_searches_is_planned_under_the_stricter_one(self) -> None:
        fake = old_fake()
        add(fake, "social", 500, also_in=["updates"])
        session = self.sign_in(fake)
        r = Rules(trash_categories=["social", "updates"], older_than_days=90)    # updates needs 365, social 90
        self.assertEqual([m.category for m in session.scan_trash_candidates(r, NOW)[0]], ["updates"])
        # equal ages: updates still wins (it also has the subject filter)
        r = Rules(trash_categories=["social", "updates"], older_than_days=30, category_age_days={"updates": 30})
        self.assertEqual([m.category for m in session.scan_trash_candidates(r, NOW)[0]], ["updates"])
        # a longer age on social makes social the strict one
        r = Rules(trash_categories=["social", "updates"], older_than_days=30, category_age_days={"social": 450})
        self.assertEqual([m.category for m in session.scan_trash_candidates(r, NOW)[0]], ["social"])

    def test_the_updates_filter_still_holds_for_a_message_that_is_also_social(self) -> None:
        fake = old_fake()
        add(fake, "social", 400, subject="Your statement", also_in=["updates"])
        session = self.sign_in(fake)
        r = Rules(trash_categories=["social", "updates"], older_than_days=90)
        messages, _total = session.scan_trash_candidates(r, NOW)
        self.assertEqual(plan_trash(messages, r, NOW), ([], 0))

    def test_fetched_messages_are_tagged_with_their_category(self) -> None:
        fake = old_fake()
        add(fake, "social", 200)
        add(fake, "forums", 200)
        fake.add_message(promotion=True, internal_date="01-Jan-2026 10:00:00 +0000")
        messages, total = self.sign_in(fake).scan_trash_candidates(
            Rules(trash_categories=["promotions", "social", "forums"]), NOW)
        self.assertEqual(total, 3)
        self.assertEqual([(m.category, m.is_promotion) for m in messages],
                         [("social", False), ("forums", False), ("promotions", True)])

    def test_scan_limit_and_early_stop_apply_to_the_union(self) -> None:
        fake = old_fake()
        for _ in range(300):
            add(fake, "social", 200)
        for _ in range(300):
            add(fake, "forums", 200)
        session = self.sign_in(fake)
        r = Rules(trash_categories=["social", "forums"], max_per_run=10)
        messages, total = session.scan_trash_candidates(r, NOW)
        self.assertEqual((total, len(messages)), (600, 200))     # one chunk of 200, then enough eligible
        r = Rules(trash_categories=["social", "forums"], max_per_run=1000, scan_limit=250)
        messages, total = session.scan_trash_candidates(r, NOW)
        self.assertEqual((total, len(messages)), (600, 250))

    def test_it_only_reads(self) -> None:
        fake = old_fake()
        add(fake, "social", 200)
        self.sign_in(fake).scan_trash_candidates(Rules(trash_categories=["social", "updates"]), NOW)
        for line in fake.commands:
            self.assertTrue(line.startswith(("LOGIN", "CAPABILITY", "EXAMINE", "UID SEARCH", "UID FETCH")), line)
        self.assertEqual(fake.body_fetches, [])

    def test_unknown_categories_never_reach_the_server_even_from_code(self) -> None:
        # Changed: "primary"/"Primary" used to be in this list; primary is allowed now (tests/test_primary_bulk.py).
        for name in ("purchases", "spam", ""):
            with self.subTest(name):
                fake = old_fake()
                add(fake, "primary", 500)
                session = self.sign_in(fake)
                with self.assertRaises(CategoryError):
                    session.trash_candidate_uids(Rules(trash_categories=["social", name]), NOW)
                with self.assertRaises(CategoryError):
                    session.scan_trash_candidates(Rules(trash_categories=[name]), NOW)
                self.assertEqual(self.searches(fake), [])

    def test_other_servers_refuse_every_category_but_promotions(self) -> None:
        for chosen in (["social"], ["promotions", "updates"], ["forums"]):
            with self.subTest(chosen):
                fake = FakeIMAP(gmail=False)
                fake.add_message()
                session = self.sign_in(fake)
                with self.assertRaises(CategoryError) as caught:
                    session.scan_trash_candidates(Rules(trash_categories=chosen), NOW)
                self.assertIn("Gmail feature", str(caught.exception))
                self.assertEqual(self.searches(fake), [])
        fake = FakeIMAP(gmail=False)
        fake.add_message(internal_date="01-Jan-2026 10:00:00 +0000", unsubscribe=UNSUB)
        self.assertEqual(self.sign_in(fake).trash_candidate_uids(Rules(trash_categories=["promotions"]), NOW), [1])

    def test_scan_tags_the_selected_categories_for_the_report(self) -> None:
        fake = old_fake()
        add(fake, "social", 5)
        add(fake, "updates", 5)
        fake.add_message(promotion=True)
        session = self.sign_in(fake)
        got = {m.uid: m.category for m in session.scan(Rules(trash_categories=["social"]))}
        self.assertEqual(got, {1: "social", 2: "", 3: "promotions"})
        self.assertEqual(self.searches(fake), ['UID SEARCH ALL', 'UID SEARCH X-GM-RAW "category:promotions"',
                                               'UID SEARCH X-GM-RAW "category:social"'])

    def test_scan_of_a_default_run_sends_what_it_always_did(self) -> None:
        fake = old_fake()
        add(fake, "social", 5)
        self.sign_in(fake).scan(Rules())
        self.assertEqual(self.searches(fake), ['UID SEARCH ALL', 'UID SEARCH X-GM-RAW "category:promotions"'])


# ---------------------------------------------------------------------------- the real imaplib client

HDR = (b"From: Forum <list@example.com>\r\nSubject: Weekly digest\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
       b"Message-ID: <m1@example.com>\r\n\r\n")


def per_category_server(hits: Dict[str, bytes]) -> Any:
    """Answers each `X-GM-RAW "category:<c> ..."` search with its own list of numbers (shapes only)."""

    def handle(tag: str, command: str) -> Optional[bytes]:
        if command.startswith("CAPABILITY"):
            return ok(tag, b"CAPABILITY IMAP4rev1 MOVE UIDPLUS X-GM-EXT-1")
        if command.startswith(("SELECT", "EXAMINE")):
            return b"* 1000 EXISTS\r\n* OK [UIDVALIDITY 7] x\r\n" + tag.encode() + b" OK [READ-ONLY] done\r\n"
        if command.startswith("UID SEARCH"):
            match = re.search(r'category:(\w+)', command)
            return ok(tag, hits.get(match.group(1) if match else "", b"SEARCH"))
        if command.startswith("UID FETCH"):
            out = b""
            for number, uid in enumerate(command.split()[2].split(","), 1):
                out += (b'* %d FETCH (UID %s FLAGS (\\Seen) X-GM-LABELS (\\Inbox) INTERNALDATE "01-Jan-2024 00:00:00 +0000"'
                        b" RFC822.SIZE 99 BODY[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)] {%d}\r\n"
                        % (number, uid.encode(), len(HDR))) + HDR + b")\r\n"
            return out + tag.encode() + b" OK done\r\n"
        return None

    return handle


class ExactCommandTests(unittest.TestCase):
    def server(self, hits: Optional[Dict[str, bytes]] = None) -> ScriptedServer:
        server = ScriptedServer(per_category_server(hits or {}))
        self.addCleanup(server.shutdown)
        return server

    def searches(self, server: ScriptedServer) -> List[str]:
        return [c for c in server.commands if c.startswith("UID SEARCH")]

    def test_social_search_line_through_real_imaplib(self) -> None:
        server = self.server({"social": b"SEARCH 5 9 12"})
        uids = server.session().trash_candidate_uids(Rules(trash_categories=["social"], older_than_days=90), NOW)
        self.assertEqual(uids, [5, 9, 12])
        self.assertEqual(self.searches(server), ['UID SEARCH X-GM-RAW "category:social older_than:90d"'])
        self.assertIn('EXAMINE "INBOX"', server.commands)
        self.assertFalse([c for c in server.commands if c.startswith("SELECT")])

    def test_each_category_has_its_own_line_and_age(self) -> None:
        server = self.server()
        server.session().trash_candidate_uids(
            Rules(trash_categories=["social", "updates", "forums"], older_than_days=90,
                  category_age_days={"forums": 45}), NOW)
        self.assertEqual(self.searches(server), ['UID SEARCH X-GM-RAW "category:social older_than:90d"',
                                                 'UID SEARCH X-GM-RAW "category:updates older_than:365d"',
                                                 'UID SEARCH X-GM-RAW "category:forums older_than:45d"'])

    def test_an_explicit_age_for_updates_goes_on_the_wire(self) -> None:
        server = self.server()
        server.session().trash_candidate_uids(
            Rules(trash_categories=["updates"], older_than_days=180, category_age_days={"updates": 180}), NOW)
        self.assertEqual(self.searches(server), ['UID SEARCH X-GM-RAW "category:updates older_than:180d"'])

    def test_a_union_through_real_imaplib(self) -> None:
        server = self.server({"social": b"SEARCH 5 9", "updates": b"SEARCH 9 12"})
        messages, total = server.session().scan_trash_candidates(
            Rules(trash_categories=["updates", "social"]), NOW)
        self.assertEqual((total, [m.uid for m in messages]), (3, [5, 9, 12]))
        self.assertEqual({m.uid: m.category for m in messages}, {5: "social", 9: "updates", 12: "updates"})
        fetches = [c for c in server.commands if c.startswith("UID FETCH")]
        self.assertEqual(len(fetches), 1)
        self.assertTrue(fetches[0].startswith("UID FETCH 5,9,12 (UID FLAGS INTERNALDATE RFC822.SIZE"), fetches[0])

    def test_nothing_is_sent_for_an_unknown_category(self) -> None:
        # Changed from "...for_primary": primary is searched when selected (tests/test_primary_bulk.py).
        server = self.server()
        with self.assertRaises(CategoryError):
            server.session().trash_candidate_uids(Rules(trash_categories=["purchases"]), NOW)
        self.assertEqual(self.searches(server), [])

    def test_the_count_for_the_report_uses_the_same_line(self) -> None:
        server = self.server({"updates": b"SEARCH 1 2 3"})
        self.assertEqual(server.session().category_count(Rules(older_than_days=90), "updates"), 3)
        self.assertEqual(self.searches(server), ['UID SEARCH X-GM-RAW "category:updates older_than:365d"'])
        with self.assertRaises(CategoryError):
            server.session().category_count(Rules(), "purchases")   # was "primary", which is allowed now


# ---------------------------------------------------------------------------- apply

class ApplyMixedCategoriesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def sign_in(self, fake: FakeIMAP) -> MailSession:
        fake.login("user@example.com", PASSWORD)
        return MailSession(fake, [PASSWORD])

    def mixed(self) -> Tuple[FakeIMAP, MailSession, Rules, List[TrashAction]]:
        fake = old_fake()
        add(fake, "promotions", 120)                      # 1
        add(fake, "social", 120)                          # 2
        add(fake, "updates", 500, subject="Photo news")   # 3
        add(fake, "forums", 120)                          # 4
        add(fake, "social", 130)                          # 5
        add(fake, "updates", 40)                          # 6: too new for updates
        add(fake, "primary", 900)                         # 7: never
        session = self.sign_in(fake)
        r = Rules(trash_categories=list(CATEGORIES), older_than_days=90, max_per_run=100)
        messages, _total = session.scan_trash_candidates(r, NOW)
        actions, _eligible = plan_trash(messages, r, NOW)
        return fake, session, r, actions

    def test_the_plan_has_a_reason_per_message(self) -> None:
        _fake, _session, _r, actions = self.mixed()
        self.assertEqual(sorted((a.uid, a.reason) for a in actions),
                         [(1, "promotion"), (2, "social"), (3, "updates"), (4, "forums"), (5, "social")])

    def test_a_mixed_plan_moves_in_one_batch_and_the_undo_log_is_right(self) -> None:
        fake, session, r, actions = self.mixed()
        log = UndoLog("mail", self.dir / "undo")
        before = len(fake.commands)
        result = session.apply_trash(actions, log, r)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (5, 0, 0))
        sent = fake.commands[before:]
        copies = [c for c in sent if c.startswith("UID COPY")]
        self.assertEqual(copies, ['UID COPY 1:5 "[Gmail]/Trash"'])          # ONE command for the whole mixed batch
        rechecks = [c for c in sent if c.startswith("UID FETCH") and "UID FLAGS" in c]
        self.assertEqual(len(rechecks), 1)
        # the category re-check: one search per non-promotion category, none for promotions
        self.assertEqual(sorted(c for c in sent if c.startswith("UID SEARCH")),
                         ['UID SEARCH UID 1:5',     # the proof that the batch left the folder (all five numbers)
                          'UID SEARCH UID 2,5 X-GM-RAW "category:social"',
                          'UID SEARCH UID 3 X-GM-RAW "category:updates"',
                          'UID SEARCH UID 4 X-GM-RAW "category:forums"'])
        self.assertEqual(fake.uids("INBOX"), [6, 7])
        saved = UndoLog.load(log.path)
        self.assertEqual(sorted((e["uid"], e["action"], e["state"], e["folder"], e["to_folder"])
                                for e in saved.entries),
                         [(u, "trash", "done", "INBOX", "[Gmail]/Trash") for u in (1, 2, 3, 4, 5)])
        by_uid = {e["uid"]: e for e in saved.entries}
        for action in actions:
            self.assertEqual(by_uid[action.uid]["message_id"], action.message_id)
            self.assertTrue(by_uid[action.uid]["message_id"])
            self.assertIn("to_uid", by_uid[action.uid])
        trash = {m.uid: re.search(rb"Message-ID: (\S+)", m.headers).group(1).decode() for m in fake.folders[fake.trash_name]}
        for entry in saved.entries:
            self.assertEqual(trash[entry["to_uid"]], entry["message_id"])

    def test_undo_of_a_mixed_run_brings_everything_back(self) -> None:
        fake, session, r, actions = self.mixed()
        log = UndoLog("mail", self.dir / "undo")
        session.apply_trash(actions, log, r)
        result = session.undo(UndoLog.load(log.path))
        self.assertEqual((result.done, len(result.failed)), (5, 0))
        self.assertEqual(len(fake.uids("INBOX")), 7)
        self.assertEqual(fake.uids(fake.trash_name), [])

    def test_a_message_that_left_its_category_is_skipped(self) -> None:
        fake, session, r, actions = self.mixed()
        fake.message("INBOX", 2).category = "primary"      # the user moved it to Primary after the preview
        result = session.apply_trash(actions, UndoLog("mail", self.dir / "undo"), r)
        self.assertEqual((result.done, result.skipped), (4, 1))
        self.assertIn(2, fake.uids("INBOX"))
        self.assertEqual(session.skip_reasons,
                         [("INBOX UID 2", "the message is no longer in the Gmail category social")])

    def test_a_message_that_became_protected_is_skipped_in_every_category(self) -> None:
        fake, session, r, actions = self.mixed()
        fake.message("INBOX", 2).flags.add("\\Flagged")
        fake.message("INBOX", 3).labels.add("Taxes")
        fake.message("INBOX", 4).labels.add("\\Important")
        result = session.apply_trash(actions, UndoLog("mail", self.dir / "undo"), r)
        self.assertEqual((result.done, result.skipped), (2, 3))
        self.assertEqual(sorted(fake.uids("INBOX")), [2, 3, 4, 6, 7])

    def test_a_search_the_server_refuses_fails_closed(self) -> None:
        fake, session, r, actions = self.mixed()
        fake.fail_when = lambda line: ("NO", [b"nope"]) if line.startswith("UID SEARCH UID") else None
        result = session.apply_trash(actions, UndoLog("mail", self.dir / "undo"), r)
        self.assertEqual((result.done, result.skipped), (1, 4))    # only the promotion (never re-checked) moved
        self.assertEqual(fake.uids(fake.trash_name), [1])
        self.assertTrue(all("could not confirm" in why for _w, why in session.skip_reasons))

    def test_promotions_are_not_rechecked_so_their_path_is_unchanged(self) -> None:
        fake = old_fake()
        add(fake, "promotions", 200)
        session = self.sign_in(fake)
        r = Rules(max_per_run=10)
        actions, _e = plan_trash(session.scan_trash_candidates(r, NOW)[0], r, NOW)
        before = len(fake.commands)
        result = session.apply_trash(actions, UndoLog("mail", self.dir / "undo"), r)
        self.assertEqual(result.done, 1)
        # no category search for a promotion; the only search is the proof that the message left the folder
        self.assertEqual([c for c in fake.commands[before:] if c.startswith("UID SEARCH")], ["UID SEARCH UID 1"])

    def test_the_one_by_one_path_checks_the_category_too(self) -> None:
        fake, session, r, actions = self.mixed()
        fake.message("INBOX", 4).category = "primary"
        # refuse the batch re-check FETCH so every message goes through the careful one-at-a-time path
        fake.fail_when = lambda line: (("NO", [b"busy"]) if line.startswith("UID FETCH 1:5 ") else None)
        result = session.apply_trash(actions, UndoLog("mail", self.dir / "undo"), r)
        self.assertEqual((result.done, result.skipped), (4, 1))
        self.assertIn(4, fake.uids("INBOX"))
        self.assertEqual(session.skip_reasons, [("INBOX UID 4", "the message is no longer in the Gmail category forums")])

    def test_actions_without_a_category_are_applied_as_before(self) -> None:
        fake = old_fake()
        add(fake, "social", 200)
        session = self.sign_in(fake)
        action = TrashAction(1, "INBOX", "news@example.com", "Hello", "newsletter",
                             "<INBOX-1@example.com>", fake.uidvalidity["INBOX"])
        result = session.apply_trash([action], UndoLog("mail", self.dir / "undo"), Rules())
        self.assertEqual(result.done, 1)
        # no category search without a category; the only search is the proof that the message left the folder
        self.assertEqual([c for c in fake.commands if c.startswith("UID SEARCH")], ["UID SEARCH UID 1"])


# ---------------------------------------------------------------------------- the report

class ReportCategoryTests(unittest.TestCase):
    def sign_in(self, fake: FakeIMAP) -> MailSession:
        fake.login("user@example.com", PASSWORD)
        return MailSession(fake, [PASSWORD])

    def report(self) -> Report:
        return build_report([], Rules(), NOW)

    def mailbox(self) -> FakeIMAP:
        fake = old_fake()
        for _ in range(3):
            add(fake, "promotions", 100)
        for _ in range(2):
            add(fake, "social", 100)
        add(fake, "updates", 100)      # too new for the one-year default
        add(fake, "updates", 400)
        add(fake, "updates", 500)
        add(fake, "forums", 20)        # too new
        add(fake, "primary", 900)      # never counted
        return fake

    def test_counts_use_each_categorys_own_age(self) -> None:
        report = self.report()
        add_server_counts(report, self.sign_in(self.mailbox()), Rules())
        self.assertEqual(report.category_counts, [("promotions", 90, 3), ("social", 90, 2),
                                                  ("updates", 365, 2), ("forums", 90, 0)])

    def test_counts_follow_the_rules_ages(self) -> None:
        report = self.report()
        rules_ = Rules(older_than_days=30, category_age_days={"updates": 90})
        add_server_counts(report, self.sign_in(self.mailbox()), rules_)
        self.assertEqual(report.category_counts, [("promotions", 30, 3), ("social", 30, 2),
                                                  ("updates", 90, 3), ("forums", 30, 0)])

    def test_the_four_extra_searches_and_nothing_else_new(self) -> None:
        fake = self.mailbox()
        report = self.report()
        add_server_counts(report, self.sign_in(fake), Rules())
        self.assertEqual([c for c in fake.commands if c.startswith("UID SEARCH")],
                         ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"',
                          'UID SEARCH X-GM-RAW "category:promotions older_than:90d"',
                          'UID SEARCH X-GM-RAW "category:social older_than:90d"',
                          'UID SEARCH X-GM-RAW "category:updates older_than:365d"',
                          'UID SEARCH X-GM-RAW "category:forums older_than:90d"'])

    def test_a_failing_category_search_does_not_break_the_report(self) -> None:
        fake = self.mailbox()
        fake.fail_when = lambda line: ("NO", [b"nope"]) if "category:social" in line else None
        report = self.report()
        add_server_counts(report, self.sign_in(fake), Rules())
        self.assertEqual([c for c, _d, _n in report.category_counts], ["promotions", "updates", "forums"])
        self.assertEqual(report.trash_candidates, 3)
        text = format_report(report, 90)
        self.assertIn("Older mail by Gmail category (counts only)", text)
        self.assertNotIn("social", text)

    def test_every_search_failing_leaves_the_report_without_the_section(self) -> None:
        fake = self.mailbox()
        fake.fail_when = lambda line: ("NO", [b"nope"]) if line.startswith("UID SEARCH") else None
        report = self.report()
        add_server_counts(report, self.sign_in(fake), Rules())
        self.assertIsNone(report.category_counts)
        self.assertIsNone(report.trash_candidates)
        self.assertNotIn("Older mail by Gmail category", format_report(report, 90))

    def test_other_servers_get_no_category_counts_and_no_extra_command(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message()
        report = self.report()
        add_server_counts(report, self.sign_in(fake), Rules())
        self.assertIsNone(report.category_counts)
        self.assertEqual([c for c in fake.commands if "X-GM-RAW" in c], [])

    def test_the_text(self) -> None:
        report = Report(0, [], [], [], 0, 0, category_counts=[("promotions", 90, 49397), ("social", 90, 1),
                                                              ("updates", 365, 0), ("forums", 90, 8)])
        text = format_report(report, 90)
        self.assertIn("Older mail by Gmail category (counts only)", text)
        flat = [" ".join(line.split()) for line in text.splitlines()]
        for line in ("promotions 49397 messages older than 90 days", "social 1 message older than 90 days",
                     "updates 0 messages older than 365 days", "forums 8 messages older than 90 days"):
            self.assertIn(line, flat)

    def test_old_reports_look_the_same(self) -> None:
        report = Report(3, [("a@example.com", 3)], [], [], 0, 0)
        self.assertIsNone(report.category_counts)
        self.assertNotIn("Older mail by Gmail category", format_report(report))

    def test_the_server_count_sentence_names_the_selected_categories(self) -> None:
        report = Report(0, [], [], [], 0, 0, trash_candidates=7, trash_categories=["social", "updates"])
        flat = " ".join(format_report(report, 90).split())
        self.assertIn("(Gmail: categories social, updates;", flat)
        report = Report(0, [], [], [], 0, 0, trash_candidates=7, trash_categories=["promotions"])
        self.assertIn("(Gmail: category Promotions;", " ".join(format_report(report, 90).split()))


# ---------------------------------------------------------------------------- the command line

class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = {"CLEANUP_HOME": str(self.dir / "home"), "CLEANUP_IMAP_HOST": "imap.example.org",
               "CLEANUP_IMAP_USER": "me@example.org", "CLEANUP_IMAP_PASSWORD": PASSWORD}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake: Optional[FakeIMAP] = None
        self.connects = 0
        patcher = mock.patch.object(cli.MailSession, "connect", side_effect=self.connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("cleanup.cli._is_tty", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self, creds: Any, **_kwargs: Any) -> MailSession:
        assert self.fake is not None
        self.connects += 1
        self.fake.login(creds.username, creds.password)
        return MailSession(self.fake, [creds.password])

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def gmail(self) -> FakeIMAP:
        """Old mail in every category, ages counted from today (the command line uses the real clock)."""
        fake = FakeIMAP(gmail=True)
        now = datetime.now(UTC)

        def put(category: str, days: int, subject: str) -> None:
            when = now - timedelta(days=days)
            fake.add_message(category=category, subject=subject, unsubscribe=UNSUB,
                             date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                             internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"))

        put("promotions", 200, "Big sale")               # 1
        put("social", 200, "Someone liked your photo")   # 2
        put("social", 150, "Order of the day")           # 3
        put("updates", 200, "Weekly digest")             # 4: older than 90 days, younger than a year
        put("updates", 500, "Product news")              # 5
        put("updates", 500, "Your invoice is ready")     # 6: kept by the subject list
        put("forums", 200, "New post in your group")     # 7
        put("primary", 900, "Dinner on Friday")          # 8: never
        put("social", 20, "Fresh")                       # 9: too new
        self.fake = fake
        return fake

    def rules_file(self, data: Dict[str, Any]) -> str:
        path = self.dir / "rules.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def plan_lines(self, out: str) -> List[str]:
        return [line.strip() for line in out.splitlines() if re.match(r"\s+\[[a-z]+\]  ", line)]


class RefusalTests(CliCase):
    def test_a_name_that_is_not_a_category_is_refused_before_anything_connects(self) -> None:
        # Changed: this was test_primary_is_refused_before_anything_connects. Primary is allowed now, so the
        # same refusal is checked for "purchases" (an unknown name, also mixed with a valid one).
        self.gmail()
        for value in ("purchases", "Purchases", "social,purchases"):
            with self.subTest(value):
                code, out, err = self.run_cli("trash", "--category", value)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("unknown Gmail category", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertEqual(self.connects, 0)

    def test_unknown_categories_are_refused(self) -> None:
        self.gmail()
        for value in ("spam", "purchases", "", "social,,", "all"):
            with self.subTest(value):
                code, _out, err = self.run_cli("trash", "--category", value)
                self.assertEqual(code, 1)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertIn("cleanup: error:", err)
        code, _out, err = self.run_cli("trash", "--category", "spam")
        self.assertIn("unknown Gmail category 'spam'", err)
        self.assertIn("allowed: promotions, social, updates, forums, primary", err)
        self.assertEqual(self.connects, 0)

    def test_a_rules_file_with_an_unknown_category_is_refused_too(self) -> None:
        # Changed: was test_a_rules_file_with_primary_is_refused_too ("purchases" now stands for the refused name).
        self.gmail()
        path = self.rules_file({"trash_categories": ["social", "purchases"]})
        code, _out, err = self.run_cli("trash", "--rules", path)
        self.assertEqual(code, 1)
        self.assertIn("unknown Gmail category 'purchases'", err)
        self.assertEqual(self.connects, 0)

    def test_other_servers_refuse_categories_in_one_line(self) -> None:
        for argv in (["--category", "social"], ["--category", "promotions,updates"]):
            with self.subTest(argv):
                fake = FakeIMAP(gmail=False)
                fake.add_message(unsubscribe=UNSUB, internal_date="01-Jan-2020 10:00:00 +0000")
                self.fake = fake
                code, out, err = self.run_cli("trash", *argv, "--apply")
                self.assertEqual(code, 1)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertIn("Gmail feature", err)
                self.assertNotIn("Traceback", err)
                self.assertFalse([c for c in fake.commands if c.startswith(("UID MOVE", "UID COPY", "UID STORE", "UID SEARCH"))])
                self.assertEqual(fake.uids("INBOX"), [1])
                self.assertNotIn("Moved", out)

    def test_other_servers_refuse_categories_from_a_rules_file(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message(unsubscribe=UNSUB)
        self.fake = fake
        code, _out, err = self.run_cli("trash", "--rules", self.rules_file({"trash_categories": ["forums"]}))
        self.assertEqual(code, 1)
        self.assertIn("Gmail feature", err)

    def test_promotions_on_another_server_is_the_old_behaviour(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message(unsubscribe=UNSUB, internal_date="01-Jan-2020 10:00:00 +0000",
                         date="Wed, 01 Jan 2020 10:00:00 +0000")
        self.fake = fake
        code, out, err = self.run_cli("trash", "--category", "promotions")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("1 message older than 90 days to move to Trash:", out)
        self.assertIn("[newsletter]", out)

    def test_other_servers_accept_older_than_as_before(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message(unsubscribe=UNSUB, internal_date="01-Jan-2020 10:00:00 +0000",
                         date="Wed, 01 Jan 2020 10:00:00 +0000")
        self.fake = fake
        code, out, _err = self.run_cli("trash", "--older-than", "30")
        self.assertEqual(code, 0)
        self.assertIn("older than 30 days", out)


class TrashCategoryTests(CliCase):
    def test_the_default_is_promotions_only_and_the_text_is_unchanged(self) -> None:
        fake = self.gmail()
        code, out, err = self.run_cli("trash")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.plan_lines(out), ["[promotion]  news@example.com  Big sale"])
        self.assertIn("Looked at the oldest 1 of 1 candidate older than 90 days (the server's count).", out)
        self.assertIn("1 message older than 90 days to move to Trash:", out)
        self.assertNotIn("Gmail categories searched", out)
        self.assertEqual([c for c in fake.commands if c.startswith("UID SEARCH")],
                         ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"'])

    def test_social_shows_the_category_as_the_reason(self) -> None:
        self.gmail()
        code, out, err = self.run_cli("trash", "--category", "social")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.plan_lines(out), ["[social]  news@example.com  Someone liked your photo",
                                                "[social]  news@example.com  Order of the day"])
        self.assertIn("Gmail categories searched: social (older than 90 days).", out)
        self.assertIn("Looked at the oldest 2 of 2 candidates (the server's count).", out)
        self.assertIn("2 messages to move to Trash:", out)

    def test_updates_default_to_a_year_and_the_subject_list_keeps_receipts(self) -> None:
        self.gmail()
        code, out, _err = self.run_cli("trash", "--category", "updates")
        self.assertEqual(code, 0)
        self.assertEqual(self.plan_lines(out), ["[updates]  news@example.com  Product news"])
        self.assertIn("Gmail categories searched: updates (older than 365 days).", out)
        self.assertIn("Looked at the oldest 2 of 2 candidates", out)    # the invoice is a candidate, then kept

    def test_older_than_applies_to_updates_too(self) -> None:
        fake = self.gmail()
        code, out, _err = self.run_cli("trash", "--category", "updates", "--older-than", "30")
        self.assertEqual(code, 0)
        self.assertEqual(self.plan_lines(out), ["[updates]  news@example.com  Product news",     # oldest first
                                                "[updates]  news@example.com  Weekly digest"])
        self.assertIn("Gmail categories searched: updates (older than 30 days).", out)
        self.assertIn('UID SEARCH X-GM-RAW "category:updates older_than:30d"', fake.commands)
        self.assertNotIn("invoice", out)    # still kept: --older-than changes the age, not the subject list

    def test_older_than_applies_to_every_selected_category(self) -> None:
        fake = self.gmail()
        code, out, _err = self.run_cli("trash", "--category", "social,updates,forums", "--older-than", "180")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(c for c in fake.commands if c.startswith("UID SEARCH X-GM-RAW")),
                         ['UID SEARCH X-GM-RAW "category:forums older_than:180d"',
                          'UID SEARCH X-GM-RAW "category:social older_than:180d"',
                          'UID SEARCH X-GM-RAW "category:updates older_than:180d"'])
        self.assertEqual(sorted(line.split("  ")[0] + line.split("  ")[2] for line in self.plan_lines(out)),
                         sorted(["[social]Someone liked your photo", "[updates]Weekly digest",
                                 "[updates]Product news", "[forums]New post in your group"]))

    def test_repeated_and_comma_separated_options_are_the_same(self) -> None:
        self.gmail()
        a = self.run_cli("trash", "--category", "social,updates")
        self.gmail()
        b = self.run_cli("trash", "--category", "social", "--category", "updates")
        self.gmail()
        c = self.run_cli("trash", "--category", "Social", "--category", "updates,social")
        self.assertEqual((a[0], a[2]), (0, ""))
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertIn("Gmail categories searched: social (older than 90 days), updates (older than 365 days).", a[1])
        self.assertEqual(self.plan_lines(a[1])[0], "[updates]  news@example.com  Product news")   # the oldest
        self.assertIn("Looked at the oldest 4 of 4 candidates (the server's count).", a[1])   # one line, in total
        self.assertEqual(a[1].count("Looked at the oldest"), 1)

    def test_a_message_in_two_categories_is_counted_once(self) -> None:
        fake = self.gmail()
        fake.message("INBOX", 5).also_in.add("social")      # 500 days old, Updates and Social
        code, out, _err = self.run_cli("trash", "--category", "social,updates")
        self.assertEqual(code, 0)
        self.assertIn("Looked at the oldest 4 of 4 candidates", out)
        self.assertEqual(sum("Product news" in line for line in self.plan_lines(out)), 1)

    def test_the_category_option_beats_the_rules_file(self) -> None:
        self.gmail()
        path = self.rules_file({"trash_categories": ["forums"]})
        _c, out, _e = self.run_cli("trash", "--rules", path)
        self.assertEqual([line.split("  ")[0] for line in self.plan_lines(out)], ["[forums]"])
        _c, out, _e = self.run_cli("trash", "--rules", path, "--category", "social")
        self.assertEqual({line.split("  ")[0] for line in self.plan_lines(out)}, {"[social]"})

    def test_the_rules_file_ages_and_older_than_override(self) -> None:
        fake = self.gmail()
        path = self.rules_file({"trash_categories": ["social", "updates"],
                                "category_age_days": {"updates": 100, "social": 180}})
        _c, out, _e = self.run_cli("trash", "--rules", path)
        self.assertIn("Gmail categories searched: social (older than 180 days), updates (older than 100 days).", out)
        self.assertEqual({line.split("  ")[0] + line.split("  ")[2] for line in self.plan_lines(out)},
                         {"[social]Someone liked your photo", "[updates]Weekly digest", "[updates]Product news"})
        _c, out, _e = self.run_cli("trash", "--rules", path, "--older-than", "400")
        self.assertIn("social (older than 400 days), updates (older than 400 days)", out)
        self.assertEqual(self.plan_lines(out), ["[updates]  news@example.com  Product news"])
        self.assertIn('UID SEARCH X-GM-RAW "category:social older_than:400d"', fake.commands)

    def test_apply_moves_a_mixed_plan_and_prints_the_undo_command(self) -> None:
        fake = self.gmail()
        code, out, err = self.run_cli("trash", "--category", "promotions,social,updates,forums", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Moved: 5, skipped: 0, failed: 0.", out)
        self.assertEqual(len(fake.uids(fake.trash_name)), 5)
        self.assertEqual(sorted(fake.uids("INBOX")), [4, 6, 8, 9])   # a young update, the invoice, primary, fresh social
        undo = list((self.dir / "home" / "undo").glob("mail-*.json"))
        self.assertEqual(len(undo), 1)
        self.assertEqual(sorted(e["uid"] for e in UndoLog.load(undo[0]).entries), [1, 2, 3, 5, 7])
        self.assertIn("To undo, run:", out)

    def test_primary_mail_is_never_touched_whatever_is_asked(self) -> None:
        fake = self.gmail()
        self.run_cli("trash", "--category", "promotions,social,updates,forums", "--older-than", "1", "--apply")
        self.assertIn(8, fake.uids("INBOX"))
        self.assertFalse([c for c in fake.commands if "category:primary" in c])

    def test_nothing_to_move_says_so_per_category(self) -> None:
        fake = FakeIMAP(gmail=True)
        self.fake = fake
        code, out, _err = self.run_cli("trash", "--category", "social,updates")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to move to Trash.", out)
        self.assertIn("in the Gmail categories searched that are old enough (social: 90 days, updates: 365 days)", out)
        self.assertIn("Looked at the oldest 0 of 0 candidates (the server's count).", out)

    def test_nothing_to_move_when_every_candidate_is_kept(self) -> None:
        fake = FakeIMAP(gmail=True)
        now = datetime.now(UTC) - timedelta(days=500)
        fake.add_message(category="updates", subject="Your tax return", date=now.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                         internal_date=now.strftime("%d-%b-%Y %H:%M:%S +0000"))
        self.fake = fake
        code, out, _err = self.run_cli("trash", "--category", "updates")
        self.assertEqual(code, 0)
        self.assertIn("None of the oldest 1 candidates can be moved", out)
        self.assertIn("an Updates message with a receipt-like subject", out)

    def test_dry_run_changes_nothing(self) -> None:
        fake = self.gmail()
        code, out, _err = self.run_cli("trash", "--category", "social,updates,forums")
        self.assertEqual(code, 0)
        self.assertIn("Dry run: nothing was changed.", out)
        self.assertEqual(len(fake.uids("INBOX")), 9)
        self.assertFalse([c for c in fake.commands if c.startswith(("UID COPY", "UID MOVE", "UID STORE"))])

    def test_protected_mail_is_not_listed_in_any_category(self) -> None:
        fake = self.gmail()
        for message in fake.folders["INBOX"]:
            message.flags.add("\\Flagged")
        code, out, _err = self.run_cli("trash", "--category", "promotions,social,updates,forums", "--older-than", "1")
        self.assertEqual(code, 0)
        self.assertEqual(self.plan_lines(out), [])
        self.assertIn("Nothing to move to Trash.", out)

    def test_help_mentions_the_option(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["trash", "--help"])
        text = " ".join(out.getvalue().split())
        self.assertIn("--category NAME", text)
        self.assertIn("primary means bulk mail only", text)   # changed: it used to say Primary is never cleaned


class ReportCommandTests(CliCase):
    def test_report_prints_the_category_counts(self) -> None:
        self.gmail()
        code, out, err = self.run_cli("report")
        self.assertEqual((code, err), (0, ""))
        flat = [" ".join(line.split()) for line in out.splitlines()]
        self.assertIn("Older mail by Gmail category (counts only)", flat)
        for line in ("promotions 1 message older than 90 days", "social 2 messages older than 90 days",
                     "updates 2 messages older than 365 days", "forums 1 message older than 90 days"):
            self.assertIn(line, flat)

    def test_report_survives_failing_category_searches(self) -> None:
        fake = self.gmail()
        fake.fail_when = lambda line: ("NO", [b"nope"]) if "category:updates" in line else None
        code, out, err = self.run_cli("report")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Older mail by Gmail category (counts only)", out)
        self.assertNotIn("updates ", out.split("Older mail by Gmail category")[1].split("Top senders")[0])

    def test_report_on_another_server_has_no_category_section(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message()
        self.fake = fake
        code, out, _err = self.run_cli("report")
        self.assertEqual(code, 0)
        self.assertNotIn("Older mail by Gmail category", out)

    def test_report_follows_the_rules_ages(self) -> None:
        self.gmail()
        path = self.rules_file({"category_age_days": {"updates": 100}, "trash_categories": ["social"]})
        _code, out, _err = self.run_cli("report", "--rules", path)
        flat = " ".join(out.split())
        self.assertIn("updates 3 messages older than 100 days", flat)
        self.assertIn("(Gmail: categories social;", flat)


if __name__ == "__main__":
    unittest.main()
