# SPDX-License-Identifier: GPL-3.0-or-later
"""The rules `trash_categories` and `category_age_days`: model defaults, validation, the example file and the
README settings table (which must list every Rules field, so model, validation, example and table stay in sync)."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Any

import tests  # noqa: F401  (puts src on sys.path)
from cleanup.models import GMAIL_CATEGORIES, Rules
from cleanup.rules import CategoryError, RulesError, check_server_categories, load_rules, parse_categories

from tests.test_rules import RulesTestCase

ROOT = Path(__file__).resolve().parent.parent


class DefaultsTests(RulesTestCase):
    def test_defaults(self) -> None:
        rules = Rules()
        self.assertEqual((rules.trash_categories, rules.category_age_days), (["promotions"], {}))
        self.assertEqual(GMAIL_CATEGORIES, ("promotions", "social", "updates", "forums"))

    def test_each_rules_object_has_its_own_copies(self) -> None:
        a, b = Rules(), Rules()
        a.trash_categories.append("social")
        a.category_age_days["social"] = 5
        self.assertEqual((b.trash_categories, b.category_age_days), (["promotions"], {}))

    def test_the_example_file_has_the_defaults(self) -> None:
        data = json.loads((ROOT / "rules.example.json").read_text(encoding="utf-8"))
        self.assertEqual((data["trash_categories"], data["category_age_days"]), (["promotions"], {}))
        self.assertEqual(load_rules(ROOT / "rules.example.json"), Rules())

    def test_the_readme_table_lists_every_setting_and_only_settings(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        section = text.split("## Settings: the rules file", 1)[1].split("\n## ", 1)[0]
        keys = set(re.findall(r"^\| `([a-z_]+)` \|", section, re.M))
        self.assertEqual(keys, set(Rules.__dataclass_fields__))


class TrashCategoriesTests(RulesTestCase):
    def test_valid_lists(self) -> None:
        self.assertEqual(self.load({"trash_categories": ["social", "updates"]}).trash_categories, ["social", "updates"])
        self.assertEqual(self.load({"trash_categories": list(GMAIL_CATEGORIES)}).trash_categories,
                         list(GMAIL_CATEGORIES))

    def test_names_are_lower_cased_and_duplicates_dropped(self) -> None:
        got = self.load({"trash_categories": ["Social", " updates ", "SOCIAL", "forums"]}).trash_categories
        self.assertEqual(got, ["social", "updates", "forums"])

    def test_primary_is_allowed_when_named(self) -> None:
        # Changed: primary used to be refused ("never cleaned automatically"). It is now an allowed value, but it
        # only ever means bulk mail (see tests/test_primary_bulk.py) and must be named; the default stays promotions.
        self.assertEqual(self.load({"trash_categories": ["primary"]}).trash_categories, ["primary"])
        self.assertEqual(self.load({"trash_categories": ["social", " PRIMARY "]}).trash_categories,
                         ["social", "primary"])
        self.assertEqual(self.load({}).trash_categories, ["promotions"])

    def test_unknown_names_are_refused(self) -> None:
        for value in (["spam"], ["social", "purchases"], ["all"], ["promotion"], ["social updates"]):
            with self.subTest(value):
                with self.assertRaises(RulesError) as caught:
                    self.load({"trash_categories": value})
                self.assertIn("trash_categories", str(caught.exception))
                self.assertIn("allowed: promotions, social, updates, forums", str(caught.exception))

    def test_wrong_shapes_are_refused(self) -> None:
        for value in ([], "social", None, 5, {"social": 1}, [5], [None], [""], ["  "], [["social"]]):
            with self.subTest(value):
                self.assertRejected({"trash_categories": value}, "trash_categories")

    def test_a_comma_inside_a_rules_file_entry_is_not_a_list(self) -> None:
        # the command line splits "social,updates"; a rules file must give a real list
        self.assertRejected({"trash_categories": ["social,updates"]}, "trash_categories")

    def test_errors_are_rules_errors(self) -> None:
        self.assertTrue(issubclass(CategoryError, RulesError))


class CategoryAgeTests(RulesTestCase):
    def test_valid(self) -> None:
        got = self.load({"category_age_days": {"updates": 30, "social": 3650, "Forums": 1}}).category_age_days
        self.assertEqual(got, {"updates": 30, "social": 3650, "forums": 1})

    def test_a_category_that_is_not_selected_may_still_have_an_age(self) -> None:
        rules = self.load({"trash_categories": ["social"], "category_age_days": {"updates": 200}})
        self.assertEqual(rules.category_age_days, {"updates": 200})

    def test_range(self) -> None:
        for value in (0, -1, 3651, 100000):
            with self.subTest(value):
                self.assertRejected({"category_age_days": {"social": value}}, "category_age_days")
        for value in (1, 3650):
            self.assertEqual(self.load({"category_age_days": {"social": value}}).category_age_days, {"social": value})

    def test_wrong_value_types(self) -> None:
        for value in ("90", 90.0, 2.5, True, False, None, [90], {"d": 90}):
            with self.subTest(value):
                self.assertRejected({"category_age_days": {"social": value}}, "category_age_days")

    def test_keys_must_be_allowed_categories(self) -> None:
        for key in ("spam", "purchases", "", "social,updates"):
            with self.subTest(key):
                self.assertRejected({"category_age_days": {key: 90}}, "category_age_days")
        # Changed: primary used to be refused here too; it is an allowed key now.
        self.assertEqual(self.load({"category_age_days": {"Primary": 90}}).category_age_days, {"primary": 90})

    def test_the_same_category_twice_is_refused(self) -> None:
        self.assertRejected({"category_age_days": {"social": 90, "Social": 120}}, "category_age_days")

    def test_not_an_object(self) -> None:
        for value in ([], ["social"], "social", 5, None):
            with self.subTest(value):
                self.assertRejected({"category_age_days": value}, "category_age_days")


class ParseHelpersTests(unittest.TestCase):
    def test_parse_categories_splits_commas_and_keeps_order(self) -> None:
        self.assertEqual(parse_categories(["updates,social", "Forums", "social"]), ["updates", "social", "forums"])

    def test_parse_categories_needs_one(self) -> None:
        for values in ([], [""], [","], [" , "]):
            with self.subTest(values), self.assertRaises(CategoryError):
                parse_categories(values)

    def test_where_names_the_source(self) -> None:
        with self.assertRaises(CategoryError) as caught:
            parse_categories(["nope"], "--category")
        self.assertTrue(str(caught.exception).startswith("--category:"))

    def test_server_check(self) -> None:
        check_server_categories(["promotions"], False)
        check_server_categories(["promotions", "social", "updates", "forums", "primary"], True)
        with self.assertRaises(CategoryError):
            check_server_categories(["primary"], False)
        for chosen in (["social"], ["promotions", "forums"]):
            with self.assertRaises(CategoryError) as caught:
                check_server_categories(chosen, False)
            self.assertIn("Gmail feature", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
