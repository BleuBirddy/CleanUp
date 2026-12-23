# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cleanup.mail_plan. Pure functions: no mailbox, no network. example.com addresses only."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from cleanup.mail_plan import (
    build_report, format_report, is_allowed_sender, is_protected, is_protected_state, is_trash_protected,
    parse_message_info, plan_labels, plan_trash,
)
from cleanup.models import MessageInfo, Report, Rules

UTC = timezone.utc
NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=UTC)
MIB = 1024 * 1024


def make(uid: int = 1, addr: str = "news@example.com", subject: str = "Hello",
         date: Optional[datetime] = NOW - timedelta(days=200), unsub: Optional[str] = None,
         size: int = 1000, flags=(), labels=(), message_id: str = "", promo: bool = False,
         folder: str = "INBOX", internal: Optional[datetime] = None, unknown: bool = False,
         uidvalidity: int = 0) -> MessageInfo:
    return MessageInfo(
        uid=uid, folder=folder, from_addr=addr, from_domain=addr.rpartition("@")[2],
        subject=subject, date=date, list_unsubscribe=unsub, size=size,
        flags=frozenset(flags), labels=frozenset(labels), message_id=message_id,
        is_promotion=promo, uidvalidity=uidvalidity, internal_date=internal, protected_unknown=unknown,
    )


def rules(**kw: Any) -> Rules:
    return Rules(**kw)


class ParseTests(unittest.TestCase):
    def parse(self, headers: bytes, **kw: Any) -> MessageInfo:
        args: Dict[str, Any] = dict(uid=7, folder="INBOX", raw_headers=headers, size=123,
                                    flags=["\\Seen"], labels=["Work"])
        args.update(kw)
        return parse_message_info(**args)

    def test_all_fields(self):
        raw = (b"From: Example News <News@Example.COM>\r\n"
               b"Subject: Weekly digest\r\n"
               b"Date: Tue, 04 Mar 2025 10:30:00 +0200\r\n"
               b"List-Unsubscribe: <https://example.com/unsub>, <mailto:u@example.com>\r\n"
               b"Message-ID: <abc123@example.com>\r\n\r\n")
        m = self.parse(raw)
        self.assertEqual((m.uid, m.folder, m.size), (7, "INBOX", 123))
        self.assertEqual(m.from_addr, "news@example.com")
        self.assertEqual(m.from_domain, "example.com")
        self.assertEqual(m.subject, "Weekly digest")
        self.assertEqual(m.date, datetime(2025, 3, 4, 8, 30, tzinfo=UTC))
        self.assertEqual(m.list_unsubscribe, "<https://example.com/unsub>, <mailto:u@example.com>")
        self.assertEqual(m.message_id, "<abc123@example.com>")
        self.assertEqual(m.flags, frozenset({"\\Seen"}))
        self.assertEqual(m.labels, frozenset({"Work"}))
        self.assertFalse(m.is_promotion)

    def test_promotion_flag_passed_through(self):
        self.assertTrue(self.parse(b"Subject: x\r\n\r\n", is_promotion=True).is_promotion)

    def test_encoded_word_subject_utf8_q(self):
        m = self.parse(b"Subject: =?utf-8?q?Caf=C3=A9_menu?=\r\n\r\n")
        self.assertEqual(m.subject, "Café menu")

    def test_encoded_word_subject_base64_and_latin1(self):
        m = self.parse(b"Subject: =?UTF-8?B?SGVsbG8g4pyT?=\r\n\r\n")
        self.assertEqual(m.subject, "Hello \u2713")
        m = self.parse(b"Subject: =?iso-8859-1?q?Andr=E9?=\r\n\r\n")
        self.assertEqual(m.subject, "Andr\u00e9")

    def test_folded_subject_is_unfolded(self):
        m = self.parse(b"Subject: first part\r\n second part\r\n\r\n")
        self.assertEqual(m.subject, "first part second part")

    def test_from_forms(self):
        cases = {
            b"From: news@example.com\r\n\r\n": "news@example.com",
            b"From: <news@example.com>\r\n\r\n": "news@example.com",
            b"From: Example News <NEWS@example.com>\r\n\r\n": "news@example.com",
            b'From: "News, The Team" <news@example.com>\r\n\r\n': "news@example.com",
            b"From: =?utf-8?q?J=C3=BCrgen?= <j@example.org>\r\n\r\n": "j@example.org",
            b'From: "fake@example.org" <real@example.com>\r\n\r\n': "real@example.com",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                m = self.parse(raw)
                self.assertEqual(m.from_addr, expected)
                self.assertEqual(m.from_domain, expected.rpartition("@")[2])

    def test_missing_headers_give_empty_values(self):
        m = self.parse(b"\r\n")
        self.assertEqual((m.from_addr, m.from_domain, m.subject, m.message_id), ("", "", "", ""))
        self.assertIsNone(m.date)
        self.assertIsNone(m.list_unsubscribe)

    def test_empty_and_none_headers_never_raise(self):
        for raw in (b"", None):
            with self.subTest(raw=raw):
                m = self.parse(raw)
                self.assertEqual(m.from_addr, "")
                self.assertIsNone(m.date)

    def test_garbled_headers_never_raise(self):
        samples = [
            b"From: not an address at all\r\n\r\n",
            b"From: <>\r\n\r\n",
            b"From: undisclosed-recipients:;\r\n\r\n",
            b"From: @@@@\r\n\r\n",
            b"From: a@b@c@example.com\r\n\r\n",
            b"Date: not a date\r\n\r\n",
            b"Date: Mon, 99 Foo 99999 99:99:99 +9999\r\n\r\n",
            b"Date: Mon, 01 Jan 0001 00:00:00 +1400\r\n\r\n",
            b"Subject: =?utf-8?q?=FF=FE?=\r\n\r\n",
            b"Subject: =?bogus-charset?q?abc?=\r\n\r\n",
            b"Subject: =?utf-8?b?!!!notbase64!!!?=\r\n\r\n",
            b"Message-ID: \x00\x01\x02\r\n\r\n",
            b"\xff\xfe\xfd garbage without colon\r\nFrom: \xc3\x28 <a@example.com>\r\n\r\n",
            b"From: a@example.com\r\nFrom: b@example.com\r\nDate: x\r\nDate: y\r\n\r\n",
            b"List-Unsubscribe:\r\n\r\n",
            bytes(range(256)),
        ]
        for raw in samples:
            with self.subTest(raw=raw[:40]):
                m = self.parse(raw)
                self.assertIsInstance(m, MessageInfo)
                self.assertIsInstance(m.subject, str)
                self.assertIsInstance(m.from_addr, str)

    def test_address_without_at_sign_is_unknown(self):
        m = self.parse(b"From: postmaster\r\n\r\n")
        self.assertEqual((m.from_addr, m.from_domain), ("", ""))

    def test_naive_date_assumed_utc(self):
        # "-0000" means "time zone unknown", which the email package returns as a naive datetime.
        m = self.parse(b"Date: Mon, 03 Mar 2025 09:00:00 -0000\r\n\r\n")
        self.assertEqual(m.date, datetime(2025, 3, 3, 9, 0, tzinfo=UTC))
        self.assertIsNotNone(m.date.tzinfo)
        self.assertEqual(m.date.utcoffset(), timedelta(0))

    def test_aware_date_converted_to_utc(self):
        m = self.parse(b"Date: Mon, 03 Mar 2025 09:00:00 -0500\r\n\r\n")
        self.assertEqual(m.date, datetime(2025, 3, 3, 14, 0, tzinfo=UTC))
        self.assertIsNotNone(m.date.tzinfo)

    def test_blank_unsubscribe_is_none(self):
        self.assertIsNone(self.parse(b"List-Unsubscribe:   \r\n\r\n").list_unsubscribe)

    def test_flags_and_labels_become_frozensets(self):
        m = self.parse(b"\r\n", flags=iter(["\\Seen", "\\Flagged"]), labels=iter(["\\Important"]))
        self.assertEqual(m.flags, frozenset({"\\Seen", "\\Flagged"}))
        self.assertEqual(m.labels, frozenset({"\\Important"}))


class AllowlistTests(unittest.TestCase):
    def test_exact_address(self):
        m = make(addr="boss@example.com")
        self.assertTrue(is_allowed_sender(m, ["boss@example.com"]))
        self.assertFalse(is_allowed_sender(m, ["other@example.com"]))
        # An address entry is exact: it does not cover the rest of the domain.
        self.assertFalse(is_allowed_sender(make(addr="x@example.com"), ["boss@example.com"]))

    def test_domain_matches_domain_and_subdomain(self):
        self.assertTrue(is_allowed_sender(make(addr="a@example.com"), ["example.com"]))
        self.assertTrue(is_allowed_sender(make(addr="a@mail.example.com"), ["example.com"]))
        self.assertTrue(is_allowed_sender(make(addr="a@deep.mail.example.com"), ["example.com"]))

    def test_lookalike_domain_does_not_match(self):
        self.assertFalse(is_allowed_sender(make(addr="a@notexample.com"), ["example.com"]))
        self.assertFalse(is_allowed_sender(make(addr="a@example.com.evil.org"), ["example.com"]))
        self.assertFalse(is_allowed_sender(make(addr="a@example.org"), ["example.com"]))

    def test_parent_domain_not_matched_by_subdomain_entry(self):
        self.assertFalse(is_allowed_sender(make(addr="a@example.com"), ["mail.example.com"]))

    def test_case_insensitive(self):
        self.assertTrue(is_allowed_sender(make(addr="boss@example.com"), ["BOSS@Example.COM"]))
        self.assertTrue(is_allowed_sender(make(addr="a@mail.example.com"), ["EXAMPLE.com"]))

    def test_whitespace_in_entries_ignored(self):
        self.assertTrue(is_allowed_sender(make(addr="a@example.com"), ["  example.com  "]))

    def test_empty_list_and_empty_entries(self):
        self.assertFalse(is_allowed_sender(make(), []))
        self.assertFalse(is_allowed_sender(make(addr=""), ["", "  "]))
        self.assertFalse(is_allowed_sender(make(addr="a@example.com"), ["", "  "]))

    def test_unknown_sender_never_allowed(self):
        self.assertFalse(is_allowed_sender(make(addr=""), ["example.com", ""]))


class ProtectionTests(unittest.TestCase):
    def test_plain_message_not_protected(self):
        self.assertFalse(is_protected(make(), rules()))

    def test_starred_is_protected(self):
        self.assertTrue(is_protected(make(flags=["\\Flagged"]), rules()))

    def test_seen_alone_is_not_protection(self):
        self.assertFalse(is_protected(make(flags=["\\Seen"]), rules()))

    def test_important_label_with_and_without_backslash(self):
        self.assertTrue(is_protected(make(labels=["\\Important"]), rules()))
        self.assertTrue(is_protected(make(labels=["Important"]), rules()))
        self.assertTrue(is_protected(make(labels=["important"]), rules()))

    def test_protected_labels_case_insensitive(self):
        r = rules(protected_labels=["Taxes"])
        self.assertTrue(is_protected(make(labels=["Taxes"]), r))
        self.assertTrue(is_protected(make(labels=["taxes"]), r))
        self.assertFalse(is_protected(make(labels=["Travel"]), r))

    def test_protected_label_compared_without_backslash(self):
        self.assertTrue(is_protected(make(labels=["\\Starred"]), rules(protected_labels=["Starred"])))
        self.assertTrue(is_protected(make(labels=["Starred"]), rules(protected_labels=["\\Starred"])))

    def test_allowlisted_sender_is_protected(self):
        r = rules(allow_senders=["example.org", "boss@example.com"])
        self.assertTrue(is_protected(make(addr="a@mail.example.org"), r))
        self.assertTrue(is_protected(make(addr="boss@example.com"), r))
        self.assertFalse(is_protected(make(addr="a@example.com"), r))
        self.assertFalse(is_protected(make(addr="a@notexample.org"), r))


class PlanLabelsTests(unittest.TestCase):
    def labels_for(self, msgs, r):
        return [(a.uid, a.label) for a in plan_labels(msgs, r)]

    def test_builtin_newsletters_and_receipts(self):
        msgs = [
            make(1, subject="Weekly", unsub="<https://example.com/u>"),
            make(2, subject="Your Receipt from Shop"),
            make(3, subject="Invoice 42"),
            make(4, subject="Your order has shipped"),
            make(5, subject="Order Confirmation #9"),
            make(6, subject="Lunch?"),
        ]
        got = dict(self.labels_for(msgs, rules()))
        self.assertEqual(got, {1: "Bot/Newsletters", 2: "Bot/Receipts", 3: "Bot/Receipts",
                               4: "Bot/Receipts", 5: "Bot/Receipts"})

    def test_newsletter_wins_over_receipt_builtin(self):
        m = make(1, subject="Your receipt", unsub="<https://example.com/u>")
        self.assertEqual(self.labels_for([m], rules()), [(1, "Bot/Newsletters")])

    def test_label_prefix_used(self):
        m = make(1, subject="receipt")
        self.assertEqual(self.labels_for([m], rules(label_prefix="Tidy")), [(1, "Tidy/Receipts")])

    def test_action_carries_message_details(self):
        m = make(9, addr="shop@example.com", subject="Invoice", folder="Archive")
        a = plan_labels([m], rules())[0]
        self.assertEqual((a.uid, a.folder, a.from_addr, a.subject),
                         (9, "Archive", "shop@example.com", "Invoice"))

    def test_rule_from_domain_matches_domain_and_subdomain_not_lookalike(self):
        r = rules(label_rules=[{"label": "Work", "from_domain": "example.com"}])
        msgs = [make(1, addr="a@example.com"), make(2, addr="a@mail.example.com"),
                make(3, addr="a@notexample.com"), make(4, addr="a@example.org")]
        self.assertEqual({uid for uid, _ in self.labels_for(msgs, r)}, {1, 2})

    def test_rule_from_exact_address(self):
        r = rules(label_rules=[{"label": "Boss", "from": "Boss@Example.com"}])
        msgs = [make(1, addr="boss@example.com"), make(2, addr="x.boss@example.com"),
                make(3, addr="boss@mail.example.com")]
        self.assertEqual(self.labels_for(msgs, r), [(1, "Bot/Boss")])

    def test_rule_subject_contains_case_insensitive(self):
        r = rules(label_rules=[{"label": "Trips", "subject_contains": "FLIGHT"}])
        msgs = [make(1, subject="Your flight to Paris"), make(2, subject="Hotel")]
        self.assertEqual(self.labels_for(msgs, r), [(1, "Bot/Trips")])

    def test_rule_has_list_unsubscribe(self):
        r = rules(label_rules=[{"label": "Lists", "has_list_unsubscribe": True}])
        msgs = [make(1, unsub="<mailto:u@example.com>"), make(2)]
        self.assertEqual(self.labels_for(msgs, r), [(1, "Bot/Lists")])

    def test_first_matching_rule_wins(self):
        r = rules(label_rules=[
            {"label": "First", "from_domain": "example.com"},
            {"label": "Second", "from_domain": "example.com"},
        ])
        self.assertEqual(self.labels_for([make(1)], r), [(1, "Bot/First")])

    def test_rule_beats_builtin(self):
        r = rules(label_rules=[{"label": "Shop", "from_domain": "example.com"}])
        m = make(1, subject="Receipt", unsub="<https://example.com/u>")
        self.assertEqual(self.labels_for([m], r), [(1, "Bot/Shop")])

    def test_later_rule_used_when_first_does_not_match(self):
        r = rules(label_rules=[
            {"label": "A", "from_domain": "example.org"},
            {"label": "B", "subject_contains": "hello"},
        ])
        self.assertEqual(self.labels_for([make(1, subject="Hello there")], r), [(1, "Bot/B")])

    def test_no_match_no_label(self):
        r = rules(label_rules=[{"label": "A", "from_domain": "example.org"}])
        self.assertEqual(plan_labels([make(1)], r), [])

    def test_rule_without_a_condition_matches_nothing(self):
        r = rules(label_rules=[{"label": "A"}])
        self.assertEqual(plan_labels([make(1)], r), [])

    def test_skip_already_labelled(self):
        msgs = [make(1, subject="receipt", labels=["Bot/Receipts"]),
                make(2, subject="receipt", labels=["bot/receipts"]),
                make(3, subject="receipt", labels=["Bot/Newsletters"]),
                make(4, subject="receipt")]
        self.assertEqual({uid for uid, _ in self.labels_for(msgs, rules())}, {3, 4})

    def test_already_labelled_does_not_fall_through_to_other_rule(self):
        r = rules(label_rules=[{"label": "A", "from_domain": "example.com"},
                               {"label": "B", "from_domain": "example.com"}])
        self.assertEqual(plan_labels([make(1, labels=["Bot/A"])], r), [])

    def test_newest_first(self):
        msgs = [make(1, subject="receipt", date=NOW - timedelta(days=30)),
                make(2, subject="receipt", date=NOW - timedelta(days=1)),
                make(3, subject="receipt", date=NOW - timedelta(days=10)),
                make(4, subject="receipt", date=None)]
        self.assertEqual([uid for uid, _ in self.labels_for(msgs, rules())], [2, 3, 1, 4])

    def test_cap_keeps_newest(self):
        msgs = [make(i, subject="receipt", date=NOW - timedelta(days=i)) for i in range(1, 11)]
        got = [uid for uid, _ in self.labels_for(msgs, rules(max_per_run=3))]
        self.assertEqual(got, [1, 2, 3])

    def test_protected_mail_may_still_be_labelled(self):
        # Labelling changes nothing destructive, so protection only guards trashing.
        m = make(1, subject="receipt", flags=["\\Flagged"])
        self.assertEqual(len(plan_labels([m], rules())), 1)

    def test_empty_input(self):
        self.assertEqual(plan_labels([], rules()), [])


class PlanTrashTests(unittest.TestCase):
    R = Rules(older_than_days=90, max_per_run=200)

    def days_ago(self, days: float) -> datetime:
        return NOW - timedelta(days=days)

    def test_age_boundary(self):
        exactly = make(1, date=self.days_ago(90), unsub="<u>")
        just_older = make(2, date=self.days_ago(90) - timedelta(seconds=1), unsub="<u>")
        just_newer = make(3, date=self.days_ago(90) + timedelta(seconds=1), unsub="<u>")
        actions, total = plan_trash([exactly, just_older, just_newer], self.R, NOW)
        self.assertEqual([a.uid for a in actions], [2])
        self.assertEqual(total, 1)

    def test_age_boundary_follows_rules_value(self):
        m = make(1, date=self.days_ago(31), unsub="<u>")
        self.assertEqual(plan_trash([m], Rules(older_than_days=30), NOW)[1], 1)
        self.assertEqual(plan_trash([m], Rules(older_than_days=32), NOW)[1], 0)

    def test_future_date_not_eligible(self):
        m = make(1, date=NOW + timedelta(days=5), unsub="<u>")
        self.assertEqual(plan_trash([m], self.R, NOW), ([], 0))

    def test_unknown_date_skipped(self):
        m = make(1, date=None, unsub="<u>", promo=True)
        self.assertEqual(plan_trash([m], self.R, NOW), ([], 0))

    def test_naive_date_and_naive_now_are_utc(self):
        m = make(1, date=datetime(2025, 1, 1), unsub="<u>")
        self.assertEqual(plan_trash([m], self.R, datetime(2025, 6, 1))[1], 1)

    def test_default_now_is_current_time(self):
        old = make(1, date=datetime.now(UTC) - timedelta(days=400), unsub="<u>")
        new = make(2, date=datetime.now(UTC) - timedelta(days=1), unsub="<u>")
        actions, total = plan_trash([old, new], self.R)
        self.assertEqual(([a.uid for a in actions], total), ([1], 1))

    def test_reasons_and_promotion_wins(self):
        promo = make(1, promo=True, message_id="<p@example.com>")
        news = make(2, unsub="<u>", message_id="<n@example.com>")
        both = make(3, promo=True, unsub="<u>")
        actions, _ = plan_trash([promo, news, both], self.R, NOW)
        self.assertEqual({a.uid: a.reason for a in actions}, {1: "promotion", 2: "newsletter", 3: "promotion"})

    def test_plain_old_mail_never_eligible(self):
        self.assertEqual(plan_trash([make(1)], self.R, NOW), ([], 0))

    def test_action_carries_details(self):
        m = make(5, addr="deals@example.com", subject="Sale!", promo=True,
                 message_id="<m@example.com>", folder="Promos")
        a = plan_trash([m], self.R, NOW)[0][0]
        self.assertEqual((a.uid, a.folder, a.from_addr, a.subject, a.reason, a.message_id),
                         (5, "Promos", "deals@example.com", "Sale!", "promotion", "<m@example.com>"))

    def test_protected_never_included(self):
        r = Rules(protected_labels=["Taxes"], allow_senders=["example.org", "vip@example.com"])
        msgs = [
            make(1, unsub="<u>", flags=["\\Flagged"]),
            make(2, unsub="<u>", labels=["\\Important"]),
            make(3, unsub="<u>", labels=["Important"]),
            make(4, unsub="<u>", labels=["taxes"]),
            make(5, unsub="<u>", addr="news@mail.example.org"),
            make(6, promo=True, addr="vip@example.com"),
            make(7, unsub="<u>"),  # the only one that is not protected
        ]
        actions, total = plan_trash(msgs, r, NOW)
        self.assertEqual([a.uid for a in actions], [7])
        self.assertEqual(total, 1)

    def test_seen_mail_is_still_eligible(self):
        m = make(1, unsub="<u>", flags=["\\Seen"])
        self.assertEqual(plan_trash([m], self.R, NOW)[1], 1)

    def test_oldest_first(self):
        msgs = [make(1, unsub="<u>", date=self.days_ago(100)),
                make(2, unsub="<u>", date=self.days_ago(300)),
                make(3, unsub="<u>", date=self.days_ago(200))]
        self.assertEqual([a.uid for a in plan_trash(msgs, self.R, NOW)[0]], [2, 3, 1])

    def test_cap_keeps_oldest_and_total_counts_all(self):
        r = Rules(older_than_days=90, max_per_run=3)
        msgs = [make(i, unsub="<u>", date=self.days_ago(100 + i)) for i in range(1, 8)]
        msgs.append(make(100, unsub="<u>", date=self.days_ago(5)))  # too new
        msgs.append(make(101, unsub="<u>", flags=["\\Flagged"]))     # protected
        actions, total = plan_trash(msgs, r, NOW)
        self.assertEqual([a.uid for a in actions], [7, 6, 5])
        self.assertEqual(total, 7)

    def test_empty_input(self):
        self.assertEqual(plan_trash([], self.R, NOW), ([], 0))


class ReportTests(unittest.TestCase):
    R = Rules()

    def test_top_senders_counts_order_and_limit(self):
        msgs = []
        uid = 0
        for i in range(30):
            for _ in range(i + 1):
                uid += 1
                msgs.append(make(uid, addr=f"s{i:02d}@example.com", date=None))
        msgs.append(make(9999, addr="", date=None))  # unknown sender is not counted
        report = build_report(msgs, self.R, NOW)
        self.assertEqual(report.total_scanned, len(msgs))
        self.assertEqual(len(report.top_senders), 25)
        self.assertEqual(report.top_senders[0], ("s29@example.com", 30))
        self.assertEqual(report.top_senders[-1], ("s05@example.com", 6))
        counts = [c for _, c in report.top_senders]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertNotIn("", [a for a, _ in report.top_senders])

    def test_top_senders_ties_sorted_by_address(self):
        msgs = [make(1, addr="b@example.com"), make(2, addr="a@example.com")]
        self.assertEqual(build_report(msgs, self.R, NOW).top_senders,
                         [("a@example.com", 1), ("b@example.com", 1)])

    def test_big_attachment_boundary_is_5_mib_inclusive(self):
        msgs = [make(1, size=5 * MIB - 1, subject="under"),
                make(2, size=5 * MIB, subject="exact"),
                make(3, size=5 * MIB + 1, subject="over")]
        report = build_report(msgs, Rules(big_attachment_mb=5), NOW)
        self.assertEqual(report.big_attachments,
                         [("news@example.com", "over", 5 * MIB + 1),
                          ("news@example.com", "exact", 5 * MIB)])

    def test_big_attachment_threshold_follows_rules_and_limit_25(self):
        msgs = [make(i, size=(100 + i) * MIB, subject=str(i)) for i in range(1, 31)]
        msgs.append(make(500, size=2 * MIB))
        report = build_report(msgs, Rules(big_attachment_mb=10), NOW)
        self.assertEqual(len(report.big_attachments), 25)
        sizes = [s for _, _, s in report.big_attachments]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual(sizes[0], 130 * MIB)
        self.assertEqual(build_report([make(1, size=2 * MIB)], Rules(big_attachment_mb=1), NOW)
                         .big_attachments[0][2], 2 * MIB)

    def test_never_read_threshold_is_three(self):
        two = [make(i, addr="two@example.com") for i in (1, 2)]
        three = [make(i, addr="three@example.com") for i in (3, 4, 5)]
        report = build_report(two + three, self.R, NOW)
        self.assertEqual([(a, c) for a, c, _ in report.never_read_senders], [("three@example.com", 3)])

    def test_single_seen_message_excludes_the_sender(self):
        msgs = [make(1, addr="a@example.com"), make(2, addr="a@example.com"),
                make(3, addr="a@example.com", flags=["\\Seen"]),
                make(4, addr="b@example.com"), make(5, addr="b@example.com"),
                make(6, addr="b@example.com"), make(7, addr="b@example.com", flags=["\\Flagged"])]
        report = build_report(msgs, self.R, NOW)
        self.assertEqual([(a, c) for a, c, _ in report.never_read_senders], [("b@example.com", 4)])

    def test_never_read_sorted_limited_and_has_unsubscribe_link(self):
        msgs = []
        uid = 0
        for i in range(30):
            for j in range(3 + i):
                uid += 1
                link = "<https://example.com/u/%d>" % i if (i == 29 and j == 1) else None
                msgs.append(make(uid, addr=f"n{i:02d}@example.com", unsub=link))
        report = build_report(msgs, self.R, NOW)
        self.assertEqual(len(report.never_read_senders), 25)
        self.assertEqual(report.never_read_senders[0],
                         ("n29@example.com", 32, "<https://example.com/u/29>"))
        counts = [c for _, c, _ in report.never_read_senders]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertIsNone(report.never_read_senders[1][2])

    def test_never_read_ignores_unknown_sender(self):
        msgs = [make(i, addr="") for i in range(1, 6)]
        self.assertEqual(build_report(msgs, self.R, NOW).never_read_senders, [])

    def test_would_label_ignores_the_cap(self):
        msgs = [make(i, subject="receipt") for i in range(1, 11)]
        r = Rules(max_per_run=3)
        self.assertEqual(len(plan_labels(msgs, r)), 3)
        self.assertEqual(build_report(msgs, r, NOW).would_label, 10)

    def test_would_trash_is_total_before_the_cap(self):
        msgs = [make(i, unsub="<u>") for i in range(1, 8)]
        r = Rules(max_per_run=2)
        self.assertEqual(len(plan_trash(msgs, r, NOW)[0]), 2)
        self.assertEqual(build_report(msgs, r, NOW).would_trash, 7)

    def test_report_does_not_change_or_mutate_rules(self):
        r = Rules(max_per_run=2)
        build_report([make(1, subject="receipt")], r, NOW)
        self.assertEqual(r.max_per_run, 2)

    def test_empty_scan(self):
        report = build_report([], self.R, NOW)
        self.assertEqual(report, Report(0, [], [], [], 0, 0))


class FormatReportTests(unittest.TestCase):
    def sample(self) -> Report:
        return Report(
            total_scanned=120,
            top_senders=[("news@example.com", 40), ("shop@example.org", 12)],
            big_attachments=[("friend@example.com", "Holiday photos", 7 * MIB + MIB // 2),
                             ("a@example.org", "Small-ish", 5 * MIB)],
            never_read_senders=[("promo@example.com", 9, "<https://example.com/unsub?id=1>"),
                                ("deals@example.org", 3, None)],
            would_label=17,
            would_trash=4,
        )

    def test_contains_the_numbers_and_names(self):
        text = format_report(self.sample())
        for expected in ["120", "17", "news@example.com", "shop@example.org", "Holiday photos",
                         "7.5 MiB", "5.0 MiB", "promo@example.com", "deals@example.org",
                         "https://example.com/unsub?id=1"]:
            self.assertIn(expected, text)
        self.assertIn("Would label: 17", text)
        self.assertIn("Among the newest 120 scanned, eligible to move to Trash: 4", text)

    def test_inbox_size_line_only_when_it_is_known(self):
        report = self.sample()
        self.assertNotIn("Inbox size", format_report(report))
        report.inbox_total = 82530
        text = format_report(report)
        self.assertIn("Inbox size: 82530 messages; the lists below use the newest 120.", text.splitlines())
        report.inbox_total = 1
        self.assertIn("Inbox size: 1 message;", format_report(report))

    def test_server_side_trash_count_replaces_the_misleading_zero(self):
        report = self.sample()
        report.would_trash = 0
        report.trash_candidates = 49397
        text = format_report(report, 90)
        flat = " ".join(text.split())
        self.assertIn("On the server: 49397 messages older than 90 days match the trash search "
                      "(Gmail: category Promotions; other servers: any message, of which only newsletters "
                      "with an unsubscribe header qualify). Run 'cleanup trash' to see what would move.", flat)
        self.assertIn("Among the newest 120 scanned, eligible to move to Trash: 0", text)
        self.assertNotIn("Would move to Trash", text)
        self.assertTrue(all(len(line) <= 100 for line in text.splitlines()))

    def test_server_side_trash_count_is_left_out_when_not_computed(self):
        text = format_report(self.sample(), 90)
        self.assertNotIn("On the server", text)
        self.assertIn("eligible to move to Trash: 4", text)

    def test_server_side_trash_count_can_be_zero_or_one(self):
        report = self.sample()
        report.trash_candidates = 0
        self.assertIn("On the server: 0 messages older than 30 days match", " ".join(format_report(report, 30).split()))
        report.trash_candidates = 1
        self.assertIn("On the server: 1 message older than 30 days match", " ".join(format_report(report, 30).split()))

    def test_without_the_age_the_sentence_still_reads_correctly(self):
        report = self.sample()
        report.trash_candidates = 5
        flat = " ".join(format_report(report).split())
        self.assertIn("On the server: 5 messages older than the age limit match the trash search", flat)

    def test_new_report_fields_default_to_unknown(self):
        report = Report(0, [], [], [], 0, 0)
        self.assertEqual((report.inbox_total, report.trash_candidates), (0, None))
        built = build_report([], Rules(), NOW)
        self.assertEqual((built.inbox_total, built.trash_candidates), (0, None))

    def test_unsubscribe_link_only_for_senders_that_have_one(self):
        text = format_report(self.sample())
        self.assertEqual(text.count("Unsubscribe:"), 1)

    def test_empty_sections_say_none(self):
        text = format_report(Report(0, [], [], [], 0, 0))
        self.assertEqual(text.count("(none)"), 3)

    def test_lines_wrapped_at_100_columns(self):
        long_subject = "word " * 80
        report = Report(1, [], [("a@example.com", long_subject, 9 * MIB)], [], 0, 0)
        lines = format_report(report).splitlines()
        self.assertGreater(len(lines), 5)
        self.assertTrue(all(len(line) <= 100 for line in lines), [l for l in lines if len(l) > 100])

    def test_long_link_is_not_broken_across_lines(self):
        link = "<https://example.com/unsubscribe?token=" + "a" * 150 + ">"
        report = Report(3, [], [], [("a@example.com", 3, link)], 0, 0)
        self.assertIn(link, format_report(report).splitlines()[-1])

    def test_control_characters_in_subject_are_removed(self):
        report = Report(1, [], [("a@example.com", "Hi\x1b[31m\r\nthere\u202eevil\x00", 6 * MIB)], [], 0, 0)
        text = format_report(report)
        for bad in ("\x1b", "\r", "\x00", "\u202e"):
            self.assertNotIn(bad, text)
        self.assertIn("there", text)

    def test_ends_with_newline_and_is_plain_text(self):
        text = format_report(self.sample())
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn("<html", text.lower())

    def test_only_sender_subject_size_counts_and_links_are_printed(self):
        # Build messages that carry extra data a leaky report might print, then check none of it appears.
        msgs = [
            make(i, addr="loud@example.com", subject="Big one", size=6 * MIB,
                 unsub="<https://example.com/u>" if i == 1 else None,
                 labels=["SecretLabelName"], message_id=f"<secret-id-{i}@example.com>",
                 folder="SecretFolderName", flags=["\\Recent"])
            for i in range(1, 5)
        ]
        text = format_report(build_report(msgs, Rules(), NOW))
        for private in ("SecretLabelName", "secret-id", "SecretFolderName", "Recent"):
            self.assertNotIn(private, text)
        for shown in ("loud@example.com", "Big one", "6.0 MiB", "https://example.com/u"):
            self.assertIn(shown, text)

    def test_parsed_headers_end_to_end(self):
        raw = (b"From: Loud <loud@example.com>\r\nSubject: =?utf-8?q?Caf=C3=A9?=\r\n"
               b"Date: Mon, 03 Mar 2025 09:00:00 +0000\r\n"
               b"List-Unsubscribe: <https://example.com/u>\r\nMessage-ID: <x@example.com>\r\n\r\n")
        msgs = [parse_message_info(i, "INBOX", raw, 6 * MIB, [], []) for i in range(1, 4)]
        text = format_report(build_report(msgs, Rules(), NOW))
        self.assertIn("Café", text)
        self.assertIn("Unsubscribe: <https://example.com/u>", text)
        self.assertNotIn("x@example.com", text)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- non-ASCII senders and names

class NonAsciiSenderTests(unittest.TestCase):
    """A raw UTF-8 From header must stay a real string, or allowlists would never match."""

    def parse(self, headers: bytes) -> MessageInfo:
        return parse_message_info(1, "INBOX", headers, 1, [], [])

    def test_raw_utf8_sender_is_a_real_string(self):
        m = self.parse("From: Büro <info@bücher.example>\r\nSubject: Grüße\r\n\r\n".encode("utf-8"))
        self.assertEqual(m.from_addr, "info@bücher.example")
        self.assertEqual(m.from_domain, "bücher.example")
        self.assertEqual(m.subject, "Grüße")
        for text in (m.from_addr, m.subject):
            text.encode("utf-8")        # a lone surrogate would raise here
            self.assertNotRegex(text, "[\ud800-\udfff]")

    def test_printing_does_not_crash(self):
        m = self.parse("From: info@bücher.example\r\n\r\n".encode("utf-8"))
        text = format_report(build_report([m], Rules()))
        text.encode("utf-8")
        self.assertIn("info@bücher.example", text)

    def test_invalid_utf8_is_replaced_not_fatal(self):
        m = self.parse(b"From: a@example.com\r\nSubject: caf\xe9\r\n\r\n")
        self.assertEqual(m.from_addr, "a@example.com")
        self.assertIn("\ufffd", m.subject)

    def test_allowlist_matches_unicode_and_punycode_both_ways(self):
        unicode_msg = self.parse("From: info@bücher.example\r\n\r\n".encode("utf-8"))
        puny_msg = self.parse(b"From: info@xn--bcher-kva.example\r\n\r\n")
        for msg in (unicode_msg, puny_msg):
            for entry in ("bücher.example", "xn--bcher-kva.example", "BÜCHER.EXAMPLE", "info@bücher.example", "INFO@xn--bcher-kva.example"):
                with self.subTest(sender=msg.from_addr, entry=entry):
                    self.assertTrue(is_allowed_sender(msg, [entry]))
            self.assertFalse(is_allowed_sender(msg, ["bucher.example"]))
            self.assertFalse(is_allowed_sender(msg, ["other@bücher.example"]))

    def test_allowlist_subdomain_with_punycode(self):
        msg = self.parse("From: x@mail.bücher.example\r\n\r\n".encode("utf-8"))
        self.assertTrue(is_allowed_sender(msg, ["xn--bcher-kva.example"]))

    def test_sharp_s_and_composed_decomposed_forms(self):
        strasse = self.parse("From: a@STRASSE.example\r\n\r\n".encode("utf-8"))
        self.assertTrue(is_allowed_sender(strasse, ["straße.example"]))
        composed = self.parse("From: caf\u00e9@example.com\r\n\r\n".encode("utf-8"))
        self.assertTrue(is_allowed_sender(composed, ["cafe\u0301@example.com"]))

    def test_protected_labels_use_nfc_and_casefold(self):
        r = rules(protected_labels=["Straße", "Caf\u00e9"])
        for label in ("STRASSE", "straße", "Cafe\u0301", "\\STRASSE"):
            with self.subTest(label):
                self.assertTrue(is_protected(make(labels=[label]), r))
        self.assertFalse(is_protected(make(labels=["Strasser"]), r))

    def test_label_rules_compare_normalised_text(self):
        r = rules(label_rules=[{"label": "Books", "from_domain": "xn--bcher-kva.example"},
                               {"label": "Streets", "subject_contains": "STRASSE"}])
        books = make(uid=1, addr="info@bücher.example")
        streets = make(uid=2, addr="a@example.org", subject="Die Straße")
        self.assertEqual({a.uid: a.label for a in plan_labels([books, streets], r)},
                         {1: "Bot/Books", 2: "Bot/Streets"})

    def test_existing_label_check_is_normalised(self):
        m = make(unsub="<x>", labels=["BOT/NEWSLETTERS"])
        self.assertEqual(plan_labels([m], rules()), [])

    def test_unbalanced_quote_gives_an_unknown_sender(self):
        m = self.parse(b'From: "Bob <bob@example.com>\r\n\r\n')
        self.assertEqual((m.from_addr, m.from_domain), ("", ""))
        self.assertTrue(m.protected_unknown)

    def test_two_at_signs_give_an_unknown_sender(self):
        for header in (b"From: a@b@example.com\r\n\r\n", b"From: <a@b@example.com>\r\n\r\n"):
            with self.subTest(header):
                m = self.parse(header)
                self.assertEqual(m.from_addr, "")
                self.assertTrue(m.protected_unknown)

    def test_several_senders_are_not_guessed(self):
        m = self.parse(b"From: a@example.com, b@example.org\r\n\r\n")
        self.assertEqual(m.from_addr, "")
        self.assertTrue(m.protected_unknown)

    def test_a_missing_from_is_just_unknown_not_protected(self):
        m = self.parse(b"Subject: x\r\n\r\n")
        self.assertEqual(m.from_addr, "")
        self.assertFalse(m.protected_unknown)

    def test_ordinary_addresses_are_unchanged(self):
        for raw, want in ((b"From: Bob Smith <Bob.Smith+tag@Example.COM>\r\n\r\n", "bob.smith+tag@example.com"),
                          (b'From: "Smith, Bob" <bob@example.com>\r\n\r\n', "bob@example.com")):
            with self.subTest(raw):
                m = self.parse(raw)
                self.assertEqual(m.from_addr, want)
                self.assertFalse(m.protected_unknown)


class EncodedWordInQuotedNameTests(unittest.TestCase):
    """A real inbox had 272 old promotions whose From looked like `"=?utf-8?B?...?=" <store@mail.example.com>`:
    an encoded word inside a quoted display name. The standard parser calls that a defect although the address
    is fine; such senders were treated as unreadable and never trashed. The address is read from the
    addr-spec; what the name decodes to must not matter."""

    def parse(self, value: str) -> MessageInfo:
        return parse_message_info(1, "INBOX", ("From: %s\r\n\r\n" % value).encode("utf-8"), 1, [], [])

    def test_the_reported_header_is_readable(self):
        # the display name decodes to "Hello @@ World"
        m = self.parse('"=?utf-8?B?SGVsbG8gQEAgV29ybGQ=?=" <store@mail.example.com>')
        self.assertEqual((m.from_addr, m.from_domain, m.protected_unknown), ("store@mail.example.com", "mail.example.com", False))

    def test_the_hyphenated_local_part_variant_is_readable(self):
        m = self.parse('"=?utf-8?B?SGVsbG8=?=" <x-x@mail.example.com>')
        self.assertEqual((m.from_addr, m.protected_unknown), ("x-x@mail.example.com", False))

    def test_a_promotion_like_this_is_planned_for_trash(self):
        m = parse_message_info(
            1, "INBOX", b'From: "=?utf-8?B?SGVsbG8gQEAgV29ybGQ=?=" <store@mail.example.com>\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n\r\n',
            1, [], [], True)
        plan, eligible = plan_trash([m], rules(), NOW)
        self.assertEqual((eligible, [a.from_addr for a in plan]), (1, ["store@mail.example.com"]))

    def test_names_that_decode_to_awkward_text_do_not_matter(self):
        import base64

        def b(text, charset="utf-8"):
            return "=?%s?B?%s?=" % (charset, base64.b64encode(text.encode(charset)).decode("ascii"))

        names = ["Hello @@ World", "Doe, John", 'say "hi" <evil@evil.example>', "boss@example.com", "a;b:c", "<<>>", "(x",
                 "Caf\u00e9 Zo\u00eb \u2713", "\\", '"', "@"]
        for name in names:
            for form in ('"%s" <store@mail.example.com>', "%s <store@mail.example.com>", '"%s"<store@mail.example.com>',
                         '"%s" <store@mail.example.com> (a comment)'):
                with self.subTest(name=name, form=form):
                    m = self.parse(form % b(name))
                    self.assertEqual((m.from_addr, m.protected_unknown), ("store@mail.example.com", False))

    def test_q_encoding_charsets_two_words_and_folding(self):
        import base64
        cases = [
            '"=?utf-8?Q?Hello_=40=40_World?=" <store@mail.example.com>',
            '"=?UTF-8?q?Caf=C3=A9?=" <store@mail.example.com>',
            '"=?iso-8859-1?Q?M=FCller?=" <store@mail.example.com>',
            '"=?iso-8859-1?B?%s?=" <store@mail.example.com>' % base64.b64encode("M\u00fcller".encode("latin-1")).decode(),
            '"=?koi8-r?B?%s?=" <store@mail.example.com>' % base64.b64encode("\u041f\u0440\u0438\u0432\u0435\u0442".encode("koi8-r")).decode(),
            '"=?iso-2022-jp?B?%s?=" <store@mail.example.com>' % base64.b64encode("\u65e5\u672c".encode("iso-2022-jp")).decode(),
            '"=?shift_jis?B?%s?=" <store@mail.example.com>' % base64.b64encode("\u5e97".encode("shift_jis")).decode(),
            '"=?x-no-such-charset?B?SGk=?=" <store@mail.example.com>',
            '"=?utf-8?B?SGVsbG8=?= =?utf-8?B?V29ybGQ=?=" <store@mail.example.com>',
            '"=?utf-8?B?SGVsbG8=?=" "=?utf-8?B?V29ybGQ=?=" <store@mail.example.com>',
            '"=?utf-8?B?SGVsbG8=?="\r\n <store@mail.example.com>',
            '"=?utf-8?B?SGVsbG8=?=\r\n =?utf-8?B?V29ybGQ=?=" <store@mail.example.com>',
            '=?utf-8?B?SGVsbG8gQEAgV29ybGQ=?= <store@mail.example.com>',
            '"=?utf-8?B?SGVsbG8=?=" <STORE@Mail.Example.COM>',
        ]
        for value in cases:
            with self.subTest(value=value):
                m = self.parse(value)
                self.assertEqual((m.from_addr, m.protected_unknown), ("store@mail.example.com", False))

    def test_real_junk_is_still_unknown(self):
        junk = [
            '"=?utf-8?B?SGVsbG8=?=" <a@example.com>, <b@example.org>',      # a list
            '"=?utf-8?B?SGVsbG8=?=" <a@b@example.com>',                     # two @ in the address
            '"=?utf-8?B?SGVsbG8=?=" <a@example.com',                        # unbalanced angle brackets
            '"=?utf-8?B?SGVsbG8=?=" a@example.com>',
            '"=?utf-8?B?SGVsbG8=?=" <<a@example.com>>',
            '"=?utf-8?B?SGVsbG8=?= <a@example.com>',                        # unbalanced quote
            '"=?utf-8?B?SGVsbG8=?=" <a@example.com> junk',
            '"=?utf-8?B?SGVsbG8=?=" <"a b"@example.com>',
            '"=?utf-8?B?SGVsbG8=?=" <>',
            '"=?utf-8?B?SGVsbG8=?="',
            '"=?utf-8?B?SGVsbG8=?=" <a@>',
        ]
        for value in junk:
            with self.subTest(value=value):
                m = self.parse(value)
                self.assertEqual(m.from_addr, "")
                self.assertTrue(m.protected_unknown)

    def test_a_trusted_address_in_the_name_does_not_make_the_sender_trusted(self):
        import base64
        encoded = "=?utf-8?B?%s?=" % base64.b64encode(b"boss@example.com").decode("ascii")
        for value in ('"boss@example.com" <evil@evil.example>', '"%s" <evil@evil.example>' % encoded):
            with self.subTest(value=value):
                m = self.parse(value)
                self.assertEqual(m.from_addr, "evil@evil.example")
                self.assertFalse(is_allowed_sender(m, ["boss@example.com"]))
                self.assertFalse(is_allowed_sender(m, ["example.com"]))
                self.assertTrue(is_allowed_sender(m, ["evil@evil.example"]))

    def test_a_from_the_parser_cannot_give_back_is_protected(self):
        from unittest import mock
        from email.message import Message
        with mock.patch.object(Message, "__getitem__", side_effect=ValueError("boom")):
            m = parse_message_info(1, "INBOX", b"From: a@example.com\r\nSubject: x\r\n\r\n", 1, [], [])
        self.assertEqual(m.from_addr, "")
        self.assertTrue(m.protected_unknown)


class UnknownProtectionTests(unittest.TestCase):
    def test_unreadable_flags_or_labels_are_protected_and_never_trashed(self):
        m = make(unsub="<x>", unknown=True)
        self.assertTrue(is_protected(m, rules()))
        self.assertTrue(is_trash_protected(m, rules()))
        self.assertEqual(plan_trash([m], rules(), NOW), ([], 0))

    def test_unreadable_flags_keep_a_message_out_of_a_move_label_plan(self):
        m = make(unsub="<x>", unknown=True)
        self.assertEqual(plan_labels([m], rules(), move_mode=True), [])
        self.assertEqual(len(plan_labels([m], rules())), 1)   # a Gmail label is only a label


class MoveModeTests(unittest.TestCase):
    """On servers without labels a label MOVES the message, so protected mail must stay put."""

    def test_protected_messages_are_left_out_in_move_mode(self):
        starred = make(uid=1, unsub="<x>", flags=["\\Flagged"])
        important = make(uid=2, unsub="<x>", labels=["\\Important"])
        keyword = make(uid=3, unsub="<x>", flags=["$Important"])
        allowed = make(uid=4, unsub="<x>", addr="boss@example.com")
        plain = make(uid=5, unsub="<x>")
        r = rules(allow_senders=["boss@example.com"])
        self.assertEqual([a.uid for a in plan_labels([starred, important, keyword, allowed, plain], r, move_mode=True)], [5])

    def test_without_move_mode_protected_mail_may_still_be_labelled(self):
        starred = make(uid=1, unsub="<x>", flags=["\\Flagged"])
        self.assertEqual([a.uid for a in plan_labels([starred], rules())], [1])

    def test_uidvalidity_is_copied_to_the_actions(self):
        m = make(unsub="<x>", uidvalidity=77)
        self.assertEqual(plan_labels([m], rules())[0].uidvalidity, 77)
        self.assertEqual(plan_trash([m], rules(), NOW)[0][0].uidvalidity, 77)


class TrashEligibilityTests(unittest.TestCase):
    def trash(self, *msgs, **kw):
        return plan_trash(list(msgs), rules(**kw), NOW)[0]

    def test_the_later_of_date_and_internaldate_decides(self):
        old = NOW - timedelta(days=400)
        fresh = NOW - timedelta(days=2)
        # an old Date header on mail that arrived two days ago (spoofed or misdated) is not old
        self.assertEqual(self.trash(make(date=old, internal=fresh, unsub="<x>")), [])
        # a recent Date header on mail the server received long ago: the Date header wins
        self.assertEqual(self.trash(make(date=fresh, internal=old, unsub="<x>")), [])
        # both old: eligible
        self.assertEqual(len(self.trash(make(date=old, internal=old, unsub="<x>"))), 1)

    def test_one_known_date_is_enough_but_none_is_not_eligible(self):
        old = NOW - timedelta(days=400)
        self.assertEqual(len(self.trash(make(date=None, internal=old, unsub="<x>"))), 1)
        self.assertEqual(len(self.trash(make(date=old, internal=None, unsub="<x>"))), 1)
        self.assertEqual(self.trash(make(date=None, internal=None, unsub="<x>")), [])

    def test_oldest_first_uses_the_effective_date(self):
        a = make(uid=1, date=NOW - timedelta(days=100), internal=NOW - timedelta(days=300), unsub="<x>")
        b = make(uid=2, date=NOW - timedelta(days=200), internal=NOW - timedelta(days=200), unsub="<x>")
        self.assertEqual([x.uid for x in self.trash(a, b)], [2, 1])

    def test_receipts_are_never_trashed_even_with_list_unsubscribe(self):
        for subject in ("Your receipt from Shop", "INVOICE 2024-17", "Your Order has shipped",
                        "Order Confirmation #12", "Rechnung / invoice"):
            with self.subTest(subject):
                self.assertEqual(self.trash(make(subject=subject, unsub="<x>")), [])
                self.assertEqual(self.trash(make(subject=subject, promo=True)), [])

    def test_draft_and_deleted_are_skipped(self):
        for flag in ("\\Draft", "\\Deleted"):
            with self.subTest(flag):
                self.assertEqual(self.trash(make(unsub="<x>", flags=[flag])), [])

    def test_important_keywords_and_thunderbird_tags_protect(self):
        for flag in ("$Important", "Important", "$label1", "$Label5"):
            with self.subTest(flag):
                self.assertTrue(is_protected(make(flags=[flag]), rules()))
                self.assertEqual(self.trash(make(unsub="<x>", flags=[flag])), [])

    def test_a_gmail_user_label_protects_from_trashing(self):
        m = make(unsub="<x>", labels=["\\Inbox", "Taxes"])
        self.assertEqual(self.trash(m), [])
        self.assertTrue(is_trash_protected(m, rules()))
        self.assertFalse(is_protected(m, rules()))   # it does not stop a (Gmail) label

    def test_system_labels_and_our_own_labels_do_not_protect(self):
        m = make(unsub="<x>", labels=["\\Inbox", "\\Unread", "Bot/Newsletters", "bot/receipts"])
        self.assertEqual(len(self.trash(m)), 1)

    def test_our_label_prefix_follows_the_rules(self):
        m = make(unsub="<x>", labels=["Tidy/Newsletters"])
        self.assertEqual(len(self.trash(m, label_prefix="Tidy")), 1)
        self.assertEqual(self.trash(m), [])    # under the default prefix "Bot" it is somebody's label

    def test_is_protected_state_works_on_bare_flags_and_labels(self):
        self.assertTrue(is_protected_state(["\\Flagged"], [], rules()))
        self.assertTrue(is_protected_state([], ["\\Important"], rules()))
        self.assertFalse(is_protected_state(["\\Seen"], ["Work"], rules()))
        self.assertTrue(is_protected_state(["\\Seen"], ["Work"], rules(), for_trash=True))
