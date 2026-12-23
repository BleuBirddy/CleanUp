# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cleanup.rules."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cleanup.models import DEFAULT_DESKTOP_CATEGORIES, Rules
from cleanup.rules import RulesError, default_rules, load_rules

EXAMPLE = Path(__file__).resolve().parent.parent / "rules.example.json"


class RulesTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, content, name="rules.json"):
        path = self.dir / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def load(self, data):
        return load_rules(self.write(data))

    def assertRejected(self, data, field):
        with self.assertRaises(RulesError) as caught:
            self.load(data)
        self.assertIn(field, str(caught.exception))


class DefaultsAndFileTests(RulesTestCase):
    def test_default_rules_are_the_model_defaults(self):
        self.assertEqual(default_rules(), Rules())
        self.assertEqual(default_rules().desktop_categories, DEFAULT_DESKTOP_CATEGORIES)

    def test_default_rules_are_independent_copies(self):
        a, b = default_rules(), default_rules()
        a.desktop_categories["Images"].append("xyz")
        a.protected_labels.append("x")
        self.assertEqual(b, Rules())
        self.assertNotIn("xyz", DEFAULT_DESKTOP_CATEGORIES["Images"])

    def test_none_gives_defaults(self):
        self.assertEqual(load_rules(None), default_rules())

    def test_empty_object_gives_defaults(self):
        self.assertEqual(self.load({}), default_rules())

    def test_example_file_loads_and_equals_the_defaults(self):
        self.assertTrue(EXAMPLE.is_file(), "rules.example.json is missing from the repository root")
        self.assertEqual(load_rules(EXAMPLE), default_rules())

    def test_example_file_has_every_setting_and_only_example_data(self):
        data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(set(data), set(Rules.__dataclass_fields__))
        self.assertNotIn("@", EXAMPLE.read_text(encoding="utf-8").replace("example.com", ""))

    def test_missing_file(self):
        with self.assertRaisesRegex(RulesError, "Cannot read"):
            load_rules(self.dir / "absent.json")

    def test_invalid_json(self):
        for text in ("", "{oops", "{'a': 1}"):
            with self.subTest(text=text), self.assertRaisesRegex(RulesError, "not valid JSON"):
                load_rules(self.write(text))

    def test_not_an_object(self):
        for value in ([], "x", 3, None):
            with self.subTest(value=value), self.assertRaisesRegex(RulesError, "JSON object"):
                load_rules(self.write(json.dumps(value)))

    def test_unknown_key_is_named(self):
        self.assertRejected({"older_than_dayz": 5}, "older_than_dayz")

    def test_all_unknown_keys_are_named(self):
        with self.assertRaises(RulesError) as caught:
            self.load({"zzz": 1, "aaa": 2, "scan_limit": 10})
        self.assertIn("aaa", str(caught.exception))
        self.assertIn("zzz", str(caught.exception))

    def test_valid_values_are_applied_and_the_rest_keep_defaults(self):
        rules = self.load({
            "scan_folder": "Archive", "scan_limit": 500, "older_than_days": 30, "max_per_run": 50,
            "big_attachment_mb": 10, "label_prefix": "Tidy", "recent_minutes": 0,
            "protected_labels": ["Family"], "allow_senders": ["boss@example.com", "example.org"],
            "sorted_dir_name": "Tidied",
        })
        self.assertEqual((rules.scan_folder, rules.scan_limit, rules.older_than_days, rules.max_per_run),
                         ("Archive", 500, 30, 50))
        self.assertEqual((rules.big_attachment_mb, rules.label_prefix, rules.recent_minutes), (10, "Tidy", 0))
        self.assertEqual(rules.protected_labels, ["Family"])
        self.assertEqual(rules.allow_senders, ["boss@example.com", "example.org"])
        self.assertEqual(rules.sorted_dir_name, "Tidied")
        self.assertEqual(rules.desktop_categories, DEFAULT_DESKTOP_CATEGORIES)


class NumberTests(RulesTestCase):
    RANGES = {
        "older_than_days": (1, 3650),
        "max_per_run": (1, 5000),
        "scan_limit": (1, 20000),
        "big_attachment_mb": (1, 1000),
        "recent_minutes": (0, 1440),
    }

    def test_edges_are_accepted(self):
        for name, (low, high) in self.RANGES.items():
            for value in (low, high):
                with self.subTest(name=name, value=value):
                    self.assertEqual(getattr(self.load({name: value}), name), value)

    def test_out_of_range_is_rejected_and_names_the_field(self):
        for name, (low, high) in self.RANGES.items():
            for value in (low - 1, high + 1, -5):
                with self.subTest(name=name, value=value):
                    self.assertRejected({name: value}, name)

    def test_wrong_types_are_rejected(self):
        for name in self.RANGES:
            for value in ("5", 5.0, 2.5, True, False, None, [5]):
                with self.subTest(name=name, value=value):
                    self.assertRejected({name: value}, name)


class TextFieldTests(RulesTestCase):
    def test_scan_folder_and_prefix(self):
        for name in ("scan_folder", "label_prefix"):
            for value in ("", "  ", 5, None, ["INBOX"]):
                with self.subTest(name=name, value=value):
                    self.assertRejected({name: value}, name)

    def test_text_lists(self):
        for name in ("protected_labels", "allow_senders"):
            for value in ("Family", [""], [" "], [5], ["ok", None], {"a": 1}, None):
                with self.subTest(name=name, value=value):
                    self.assertRejected({name: value}, name)

    def test_sorted_dir_name(self):
        for value in ("", "..", ".", "...", " ", "a/b", "a\\b", "/abs", "../x", 5, None):
            with self.subTest(value=value):
                self.assertRejected({"sorted_dir_name": value}, "sorted_dir_name")

    def test_sorted_dir_name_with_dots_inside_is_fine(self):
        self.assertEqual(self.load({"sorted_dir_name": "Sorted.v2"}).sorted_dir_name, "Sorted.v2")


class LabelRuleTests(RulesTestCase):
    def test_all_four_conditions_are_accepted(self):
        rules = self.load({"label_rules": [
            {"label": "Work", "from_domain": "example.com"},
            {"label": "Boss", "from": "boss@example.com"},
            {"label": "Bills", "subject_contains": "invoice"},
            {"label": "Lists", "has_list_unsubscribe": True},
        ]})
        self.assertEqual(len(rules.label_rules), 4)
        self.assertEqual(rules.label_rules[1], {"label": "Boss", "from": "boss@example.com"})

    def test_empty_list_is_fine(self):
        self.assertEqual(self.load({"label_rules": []}).label_rules, [])

    def test_not_a_list(self):
        for value in ({"label": "x"}, "x", None, 3):
            with self.subTest(value=value):
                self.assertRejected({"label_rules": value}, "label_rules")

    def test_entry_not_an_object(self):
        self.assertRejected({"label_rules": ["x"]}, "label_rules[0]")

    def test_missing_or_empty_label(self):
        self.assertRejected({"label_rules": [{"from_domain": "example.com"}]}, "label_rules[0].label")
        for label in ("", " ", 5, None):
            with self.subTest(label=label):
                self.assertRejected({"label_rules": [{"label": label, "from": "a@example.com"}]}, "label")

    def test_no_condition(self):
        self.assertRejected({"label_rules": [{"label": "X"}]}, "exactly one condition")

    def test_two_conditions(self):
        self.assertRejected({"label_rules": [{"label": "X", "from": "a@example.com", "from_domain": "example.com"}]},
                            "exactly one condition")

    def test_unknown_key_in_rule(self):
        self.assertRejected({"label_rules": [{"label": "X", "from": "a@example.com", "colour": "red"}]}, "colour")

    def test_empty_or_wrong_type_condition_values(self):
        for key in ("from_domain", "from", "subject_contains"):
            for value in ("", "  ", 5, None, True, ["a"]):
                with self.subTest(key=key, value=value):
                    self.assertRejected({"label_rules": [{"label": "X", key: value}]}, key)

    def test_has_list_unsubscribe_must_be_true(self):
        for value in (False, "true", 1, None):
            with self.subTest(value=value):
                self.assertRejected({"label_rules": [{"label": "X", "has_list_unsubscribe": value}]},
                                    "has_list_unsubscribe")

    def test_error_names_the_failing_entry(self):
        self.assertRejected({"label_rules": [{"label": "A", "from": "a@example.com"}, {"label": "B"}]},
                            "label_rules[1]")


class CategoryTests(RulesTestCase):
    def test_valid_categories_replace_the_defaults(self):
        rules = self.load({"desktop_categories": {"Pics": ["jpg", "png"], "Text": ["txt"]}})
        self.assertEqual(rules.desktop_categories, {"Pics": ["jpg", "png"], "Text": ["txt"]})

    def test_extensions_are_lower_cased(self):
        rules = self.load({"desktop_categories": {"Pics": ["JPG", "Png"]}})
        self.assertEqual(rules.desktop_categories, {"Pics": ["jpg", "png"]})

    def test_repeat_inside_one_category_is_merged(self):
        rules = self.load({"desktop_categories": {"Pics": ["jpg", "JPG", "png"]}})
        self.assertEqual(rules.desktop_categories, {"Pics": ["jpg", "png"]})

    def test_empty_mapping_and_empty_category_are_fine(self):
        self.assertEqual(self.load({"desktop_categories": {}}).desktop_categories, {})
        self.assertEqual(self.load({"desktop_categories": {"Empty": []}}).desktop_categories, {"Empty": []})

    def test_not_an_object(self):
        for value in (["Images"], "Images", None):
            with self.subTest(value=value):
                self.assertRejected({"desktop_categories": value}, "desktop_categories")

    def test_bad_category_names(self):
        for name in ("", "a/b", "a\\b", "..", ".", " ", "../up"):
            with self.subTest(name=name):
                self.assertRejected({"desktop_categories": {name: ["jpg"]}}, "desktop_categories")

    def test_values_must_be_lists(self):
        for value in ("jpg", None, {"a": 1}, 5):
            with self.subTest(value=value):
                self.assertRejected({"desktop_categories": {"Pics": value}}, "Pics")

    def test_bad_extensions(self):
        for ext in (".jpg", "tar.gz", "", " ", "j pg", "a/b", "a\\b", 5, None, ["jpg"]):
            with self.subTest(ext=ext):
                self.assertRejected({"desktop_categories": {"Pics": [ext]}}, "Pics")

    def test_extension_in_two_categories_is_rejected_even_with_different_case(self):
        with self.assertRaises(RulesError) as caught:
            self.load({"desktop_categories": {"A": ["jpg"], "B": ["png", "JPG"]}})
        message = str(caught.exception)
        for part in ("jpg", "'A'", "'B'"):
            self.assertIn(part, message)


class WindowsUnsafeNamesTests(RulesTestCase):
    """Rules files get shared, so names that Windows cannot create are refused on every system."""

    BAD_NAMES = ["a:b", "a<b", "a>b", 'a"b', "a|b", "a?b", "a*b", "a\x01b", "a\tb", "a\x7fb",
                 "Photos.", "Photos ", "Photos...", "CON", "con", "Prn", "AUX", "NUL", "COM1", "com9", "LPT1", "lpt9",
                 "NUL.txt", "con.tar.gz", "Aux.", "CON "]

    def test_sorted_dir_name_rejects_them(self):
        for name in self.BAD_NAMES:
            with self.subTest(name=name):
                self.assertRejected({"sorted_dir_name": name}, "sorted_dir_name")

    def test_category_names_reject_them(self):
        for name in self.BAD_NAMES:
            with self.subTest(name=name):
                self.assertRejected({"desktop_categories": {name: ["abc"]}}, "desktop_categories")

    def test_extensions_reject_forbidden_characters(self):
        for ext in ["a:b", "a<b", "a>b", 'a"b', "a|b", "a?b", "a*b", "a\x01b"]:
            with self.subTest(ext=ext):
                self.assertRejected({"desktop_categories": {"Fine": [ext]}}, "desktop_categories")

    def test_names_that_only_look_like_device_names_are_fine(self):
        for name in ("Console", "CON1", "COM0", "COM10", "LPT", "Nullable", "Aux files", "my.con", "NUL2"):
            with self.subTest(name=name):
                self.assertEqual(self.load({"sorted_dir_name": name}).sorted_dir_name, name)
                self.assertIn(name, self.load({"desktop_categories": {name: ["abc"]}}).desktop_categories)

    def test_ordinary_unicode_and_spaced_names_are_fine(self):
        self.assertEqual(self.load({"sorted_dir_name": "Sorted files"}).sorted_dir_name, "Sorted files")
        self.assertEqual(self.load({"sorted_dir_name": "Sortiert \u00e4\u00f6"}).sorted_dir_name, "Sortiert \u00e4\u00f6")

    def test_the_example_file_still_loads(self):
        self.assertIsInstance(load_rules(EXAMPLE), Rules)


if __name__ == "__main__":
    unittest.main()
