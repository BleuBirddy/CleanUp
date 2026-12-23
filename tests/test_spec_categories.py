# SPDX-License-Identifier: GPL-3.0-or-later
"""Spec-style tests for cleaning Gmail categories, written from the written requirements only (the feature brief
and docs/DESIGN.md), not from the implementation: the settings, the minimum age of each category, which
categories may be cleaned at all, and the stricter subject filter for Updates. Plain data, no server."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import tests  # noqa: F401  (puts src on sys.path)
from cleanup.mail_plan import format_report, plan_trash
from cleanup.models import MessageInfo, Report, Rules, TrashAction
from cleanup.rules import RulesError, load_rules

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
ALLOWED = ["promotions", "social", "updates", "forums"]


def expected_age(rules: Rules, category: str) -> int:
    """The written rule: the override if there is one; otherwise updates use at least a year; others use the
    general setting."""
    if category in rules.category_age_days:
        return rules.category_age_days[category]
    if category == "updates":
        return max(rules.older_than_days, 365)
    return rules.older_than_days


def message(uid: int, category: str, days_old: int, subject: str = "Hello") -> MessageInfo:
    when = NOW - timedelta(days=days_old)
    return MessageInfo(uid=uid, folder="INBOX", from_addr="sender@example.com", from_domain="example.com",
                       subject=subject, date=when, list_unsubscribe=None, size=100, flags=frozenset(),
                       labels=frozenset(), message_id="<%d@example.com>" % uid, is_promotion=(category == "promotions"),
                       uidvalidity=1, internal_date=when, category=category)


def eligible(msgs, rules):
    return {a.uid: a for a in plan_trash(msgs, rules, NOW)[0]}


class SettingsSpec(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_rules(path)

    def test_defaults_are_promotions_only_with_no_overrides(self):
        rules = Rules()
        self.assertEqual(rules.trash_categories, ["promotions"])
        self.assertEqual(rules.category_age_days, {})

    def test_every_allowed_category_can_be_selected(self):
        self.assertEqual(self.load({"trash_categories": ALLOWED}).trash_categories, ALLOWED)

    def test_primary_and_anything_else_is_rejected(self):
        # Changed: "primary" is no longer in this list (it is allowed, as bulk mail only: tests/test_spec_primary.py).
        for bad in ("personal", "inbox", "spam", "purchases", "Updates2"):
            with self.subTest(bad), self.assertRaises(RulesError):
                self.load({"trash_categories": [bad]})
            with self.subTest(bad, key=True), self.assertRaises(RulesError):
                self.load({"category_age_days": {bad: 30}})

    def test_primary_is_allowed_by_name_and_is_not_the_default(self):
        # Changed from "the primary message says it is never cleaned": the written rule is now opt-in bulk mail only.
        self.assertEqual(self.load({"trash_categories": ["primary"]}).trash_categories, ["primary"])
        self.assertNotIn("primary", Rules().trash_categories)

    def test_ages_are_whole_days_from_1_to_3650(self):
        for good in (1, 3650):
            self.assertEqual(self.load({"category_age_days": {"social": good}}).category_age_days, {"social": good})
        for bad in (0, 3651, -1, 1.5, "30", True, None):
            with self.subTest(bad), self.assertRaises(RulesError):
                self.load({"category_age_days": {"social": bad}})

    def test_the_selection_must_name_at_least_one_category(self):
        with self.assertRaises(RulesError):
            self.load({"trash_categories": []})


class AgeSpec(unittest.TestCase):
    def test_each_category_needs_to_be_older_than_its_own_minimum_age(self):
        settings = [Rules(), Rules(older_than_days=30), Rules(older_than_days=500),
                    Rules(older_than_days=90, category_age_days={"updates": 45, "social": 200}),
                    Rules(older_than_days=400, category_age_days={"forums": 10})]
        for base in settings:
            rules = Rules(trash_categories=list(ALLOWED), older_than_days=base.older_than_days,
                          category_age_days=dict(base.category_age_days))
            for category in ALLOWED:
                age = expected_age(rules, category)
                with self.subTest(older_than=base.older_than_days, overrides=base.category_age_days, category=category):
                    self.assertEqual(eligible([message(1, category, age + 1)], rules).keys(), {1})
                    self.assertEqual(eligible([message(1, category, age)], rules), {})
                    self.assertEqual(eligible([message(1, category, max(age - 1, 0))], rules), {})

    def test_updates_wait_a_year_by_default_the_others_do_not(self):
        rules = Rules(trash_categories=list(ALLOWED))
        msgs = [message(i + 1, c, 200) for i, c in enumerate(ALLOWED)]
        self.assertEqual({a.reason for a in eligible(msgs, rules).values()}, {"promotion", "social", "forums"})

    def test_an_explicit_age_may_shorten_updates(self):
        rules = Rules(trash_categories=["updates"], category_age_days={"updates": 60})
        self.assertEqual(set(eligible([message(1, "updates", 61)], rules)), {1})


class SelectionSpec(unittest.TestCase):
    def test_a_category_is_cleaned_only_when_selected(self):
        msgs = [message(i + 1, c, 2000) for i, c in enumerate(ALLOWED)]
        for chosen in (["social"], ["forums", "updates"], ["promotions"], ALLOWED):
            got = eligible(msgs, Rules(trash_categories=chosen))
            self.assertEqual({msgs[uid - 1].category for uid in got}, set(chosen))

    def test_primary_mail_without_the_bulk_mail_checks_is_never_planned(self):
        # (No unsubscribe header, and no Sent-folder knowledge passed in: nothing from primary is planned.)
        rules = Rules(trash_categories=list(ALLOWED) + ["primary"], older_than_days=1, category_age_days={"primary": 1})
        self.assertEqual(eligible([message(1, "primary", 3000)], rules), {})

    def test_mail_with_no_category_is_not_planned_as_a_category(self):
        self.assertEqual(eligible([message(1, "", 3000)], Rules(trash_categories=list(ALLOWED))), {})

    def test_protected_mail_is_never_planned_in_any_category(self):
        rules = Rules(trash_categories=list(ALLOWED), protected_labels=["Keep"], allow_senders=["boss@example.com"])
        base = message(1, "social", 3000)
        changes = [dict(flags=frozenset({"\\Flagged"})), dict(flags=frozenset({"\\Draft"})),
                   dict(labels=frozenset({"\\Important"})), dict(labels=frozenset({"My project"})),
                   dict(labels=frozenset({"Keep"})), dict(from_addr="boss@example.com"),
                   dict(protected_unknown=True)]
        for category in ALLOWED:
            for change in changes:
                fields = {**base.__dict__, **change, "category": category, "is_promotion": category == "promotions"}
                with self.subTest(category=category, change=change):
                    self.assertEqual(eligible([MessageInfo(**fields)], rules), {})

    def test_receipts_are_kept_in_every_category(self):
        rules = Rules(trash_categories=list(ALLOWED))
        for category in ALLOWED:
            for subject in ("Your receipt", "Invoice 77", "Your order", "Order confirmation"):
                with self.subTest(category=category, subject=subject):
                    self.assertEqual(eligible([message(1, category, 3000, subject)], rules), {})


class UpdatesSubjectSpec(unittest.TestCase):
    WORDS = ("receipt invoice order statement bill payment paid confirmation confirm booking reservation ticket "
             "itinerary shipped shipping delivery delivered tracking security password verification verify "
             "sign-in login code tax 1099 w-2 policy renewal subscription appointment refund return account").split()
    WORDS += ["sign in"]

    def test_an_updates_message_with_any_listed_word_is_never_planned(self):
        rules = Rules(trash_categories=["updates"], category_age_days={"updates": 1})
        for word in self.WORDS:
            for subject in ("Re: %s" % word, "%s!" % word.upper(), "About the %s you asked for" % word.capitalize()):
                with self.subTest(word=word, subject=subject):
                    self.assertEqual(eligible([message(1, "updates", 1000, subject)], rules), {})

    def test_a_harmless_updates_subject_is_eligible(self):
        rules = Rules(trash_categories=["updates"])
        self.assertEqual(set(eligible([message(1, "updates", 1000, "Your weekly reading list")], rules)), {1})

    def test_the_list_is_for_updates_only(self):
        rules = Rules(trash_categories=["social", "forums", "promotions"])
        for category in ("social", "forums", "promotions"):
            for word in ("order", "bill", "password", "code", "tax", "account", "return", "policy"):
                with self.subTest(category=category, word=word):
                    self.assertEqual(len(eligible([message(1, category, 1000, "The %s thread" % word)], rules)), 1)


class ReasonAndReportSpec(unittest.TestCase):
    def test_the_reason_is_the_category_name(self):
        rules = Rules(trash_categories=["social", "updates", "forums"])
        msgs = [message(1, "social", 1000), message(2, "updates", 1000), message(3, "forums", 1000)]
        self.assertEqual({a.uid: a.reason for a in eligible(msgs, rules).values()},
                         {1: "social", 2: "updates", 3: "forums"})

    def test_promotions_keep_their_old_reason(self):
        self.assertEqual(eligible([message(1, "promotions", 1000)], Rules())[1].reason, "promotion")

    def test_trash_action_still_builds_from_the_old_five_fields(self):
        action = TrashAction(1, "INBOX", "a@example.com", "Hi", "promotion")
        self.assertEqual((action.message_id, action.uidvalidity), ("", 0))

    def test_report_without_category_counts_is_what_it_was(self):
        report = Report(10, [], [], [], 0, 0)
        self.assertNotIn("Gmail category", format_report(report, 90))

    def test_report_with_category_counts_lists_them_under_a_heading(self):
        report = Report(10, [], [], [], 0, 0,
                        category_counts=[("promotions", 90, 12), ("social", 90, 5), ("updates", 365, 7), ("forums", 90, 0)])
        text = format_report(report, 90)
        self.assertIn("Older mail by Gmail category (counts only)", text)
        for name in ALLOWED:
            self.assertIn(name, text.split("Older mail by Gmail category")[1])


if __name__ == "__main__":
    unittest.main()
