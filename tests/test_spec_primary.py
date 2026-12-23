# SPDX-License-Identifier: GPL-3.0-or-later
"""Spec-style tests for "Primary: bulk mail only", written from the feature brief only, not from the code.

The brief: `primary` becomes an allowed `--category` / `trash_categories` / `category_age_days` value but never means
all of Primary. It is opt-in by name (the default stays promotions) and a Primary message is eligible only if it has
a List-Unsubscribe header, its subject has none of the Updates words nor of a broad extra list, its sender is nobody
the user has written to (addresses from To/Cc in the Sent folder; for a domain that is not a big public provider the
whole domain counts), it is old enough (365 days by default, an explicit age wins), and every ordinary protection
holds. If the Sent folder cannot be read, nothing from Primary is planned and the command fails with exit code 1.
Plain data and a fake server; no network.
"""
import unittest
from datetime import datetime, timedelta, timezone

import tests  # noqa: F401  (puts src on sys.path)
from cleanup.mail_plan import PRIMARY_EXTRA_PROTECTED_WORDS, UPDATES_PROTECTED_WORDS, Correspondents, plan_trash
from cleanup.models import MessageInfo, Rules
from cleanup.rules import RulesError, load_rules

from tests.fake_imap import FakeIMAP
from tests.test_mail_categories import CliCase

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
UTC = timezone.utc


def msg(uid=1, days=500, subject="Our spring catalogue", sender="news@shop.example", unsub="<mailto:u@shop.example>",
        **extra):
    when = NOW - timedelta(days=days)
    fields = dict(uid=uid, folder="INBOX", from_addr=sender, from_domain=sender.rpartition("@")[2], subject=subject,
                  date=when, list_unsubscribe=unsub, size=1, flags=frozenset(), labels=frozenset(),
                  message_id="<%d@shop.example>" % uid, uidvalidity=1, internal_date=when, category="primary")
    fields.update(extra)
    return MessageInfo(**fields)


def is_planned(message, rules=None, who=None):
    rules = rules or Rules(trash_categories=["primary"])
    who = Correspondents() if who is None else who
    return bool(plan_trash([message], rules, NOW, who)[0])


def who_wrote_to(*addresses):
    return Correspondents.from_headers([("To: %s\r\n\r\n" % ", ".join(addresses)).encode()])


class WhatQualifiesSpec(unittest.TestCase):
    def test_the_control_case_is_planned_and_each_missing_condition_removes_it(self):
        self.assertTrue(is_planned(msg()))
        failing = {
            "no unsubscribe header": msg(unsub=None),
            "protected subject": msg(subject="Your account statement"),
            "extra protected subject": msg(subject="Your tuition invoice"),
            "starred": msg(flags=frozenset({"\\Flagged"})),
            "important": msg(labels=frozenset({"\\Important"})),
            "user label": msg(labels=frozenset({"Projects"})),
            "draft": msg(flags=frozenset({"\\Draft"})),
            "unreadable sender": msg(protected_unknown=True),
            "too young": msg(days=364),
            "exactly a year": msg(days=365),
            "receipt": msg(subject="Your order confirmation"),
        }
        for why, message in failing.items():
            with self.subTest(why):
                self.assertFalse(is_planned(message))

    def test_a_sender_the_user_wrote_to_is_never_touched(self):
        who = who_wrote_to("news@shop.example")
        self.assertFalse(is_planned(msg(), who=who))
        self.assertTrue(is_planned(msg(sender="other@elsewhere.example"), who=who))

    def test_a_whole_domain_counts_unless_it_is_a_big_public_provider(self):
        for sender, wrote, expected in (
                ("promo@company.example", "colleague@company.example", False),
                ("promo@company.example", "colleague@other.example", True),
                ("promo@gmail.com", "friend@gmail.com", True),
                ("friend@gmail.com", "friend@gmail.com", False),
                ("promo@yahoo.com", "friend@yahoo.com", True),
                ("promo@outlook.com", "x@outlook.com", True),
                ("promo@hotmail.com", "x@hotmail.com", True),
                ("promo@icloud.com", "x@icloud.com", True),
                ("promo@aol.com", "x@aol.com", True),
                ("promo@proton.me", "x@proton.me", True),
                ("promo@protonmail.com", "x@protonmail.com", True)):
            with self.subTest(sender=sender, wrote=wrote):
                self.assertEqual(is_planned(msg(sender=sender), who=who_wrote_to(wrote)), expected)

    def test_copied_recipients_count_as_written_to(self):
        who = Correspondents.from_headers([b"To: a@one.example\r\nCc: news@shop.example\r\n\r\n"])
        self.assertFalse(is_planned(msg(), who=who))

    def test_every_word_of_both_lists_protects_in_any_capitalisation(self):
        extra = ("transaction alert balance deposit charge fraud overdue due loan mortgage insurance claim benefits "
                 "enrollment application admission scholarship interview school tuition grade transcript lease rent "
                 "utility medical health doctor prescription pharmacy vaccine vaccination legal court ticket "
                 "warranty travel flight hotel reservation visa passport").split()
        self.assertTrue(set(extra) <= set(PRIMARY_EXTRA_PROTECTED_WORDS))
        for word in list(UPDATES_PROTECTED_WORDS) + extra:
            for subject in ("A note about %s" % word, "A NOTE ABOUT %s" % word.upper()):
                with self.subTest(word=word, subject=subject):
                    self.assertFalse(is_planned(msg(subject=subject)))

    def test_not_selecting_primary_never_plans_it(self):
        for chosen in (["promotions"], ["social", "updates", "forums"]):
            self.assertFalse(is_planned(msg(), Rules(trash_categories=chosen)))

    def test_without_knowledge_of_the_sent_folder_nothing_is_planned(self):
        self.assertEqual(plan_trash([msg()], Rules(trash_categories=["primary"]), NOW, None)[0], [])


class SettingsSpec(unittest.TestCase):
    def load(self, text):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.json"
            path.write_text(text, encoding="utf-8")
            return load_rules(path)

    def test_primary_is_allowed_for_the_selection_and_for_ages(self):
        rules = self.load('{"trash_categories": ["promotions", "primary"], "category_age_days": {"primary": 400}}')
        self.assertEqual((rules.trash_categories, rules.category_age_days), (["promotions", "primary"], {"primary": 400}))

    def test_other_names_are_still_refused(self):
        for text in ('{"trash_categories": ["purchases"]}', '{"category_age_days": {"purchases": 30}}'):
            with self.subTest(text), self.assertRaises(RulesError):
                self.load(text)

    def test_the_default_is_unchanged(self):
        self.assertEqual(Rules().trash_categories, ["promotions"])
        self.assertEqual(self.load("{}").trash_categories, ["promotions"])


class CommandLineSpec(CliCase):
    def server(self, *, with_sent=True):
        fake = FakeIMAP(gmail=True)
        if with_sent:
            fake.add_folder("[Gmail]/Sent Mail", ["\\HasNoChildren", "\\Sent"])
            fake.add_message("[Gmail]/Sent Mail", from_="me@example.org", to="pal@friends.example")
        self.fake = fake
        now = datetime.now(UTC)

        def put(days, subject, sender, unsub="<mailto:u@shop.example>"):
            when = now - timedelta(days=days)
            fake.add_message(category="primary", subject=subject, from_=sender, unsubscribe=unsub,
                             date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                             internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"))
        put(600, "Our spring catalogue", "news@shop.example")       # 1: moves
        put(600, "Our spring catalogue", "pal@friends.example")     # 2: written to
        put(600, "Dinner on Friday", "pal2@friends.example", unsub=None)   # 3: personal
        put(200, "Our autumn catalogue", "news@shop.example")       # 4: younger than a year
        return fake

    def test_the_one_clear_line(self):
        self.server()
        code, out, _err = self.run_cli("trash", "--category", "primary")
        self.assertEqual(code, 0)
        self.assertIn("Primary: bulk mail only (an unsubscribe header is required), older than 365 days; "
                      "mail from people you have written to is never touched.", out)

    def test_preview_then_apply(self):
        fake = self.server()
        self.run_cli("trash", "--category", "primary")
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3, 4])           # a preview moves nothing
        code, out, _err = self.run_cli("trash", "--category", "primary", "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(fake.uids("INBOX"), [2, 3, 4])
        self.assertIn("Moved: 1", out)

    def test_older_than_overrides_the_year(self):
        fake = self.server()
        code, out, _err = self.run_cli("trash", "--category", "primary", "--older-than", "90", "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(fake.uids("INBOX"), [2, 3])                 # 1 and 4 moved
        self.assertIn("older than 90 days", out)

    def test_unreadable_sent_folder_fails_with_exit_code_1_and_nothing_is_searched_or_moved(self):
        fake = self.server(with_sent=False)
        code, _out, err = self.run_cli("trash", "--category", "primary", "--apply")
        self.assertEqual(code, 1)
        self.assertTrue(err.strip())
        self.assertFalse([c for c in fake.commands if "X-GM-RAW" in c or c.startswith(("UID COPY", "UID MOVE"))])
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3, 4])

    def test_default_run_never_looks_at_primary(self):
        fake = self.server()
        code, _out, _err = self.run_cli("trash", "--apply")
        self.assertEqual(code, 0)
        self.assertFalse([c for c in fake.commands if "primary" in c])
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3, 4])

    def test_unknown_names_are_still_rejected_before_connecting(self):
        self.server()
        code, _out, err = self.run_cli("trash", "--category", "purchases")
        self.assertEqual(code, 1)
        self.assertIn("purchases", err)
        self.assertEqual(self.connects, 0)


if __name__ == "__main__":
    unittest.main()
