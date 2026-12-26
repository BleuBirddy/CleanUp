# SPDX-License-Identifier: GPL-3.0-or-later
"""Spec-style tests for sender-based cleanup (`cleanup trash --sender`), written from the feature brief only:
what the command line promises, what the rules file accepts, which mail is and is not protected, the exact
search lines, the banner and the preview table, and that the README and the example file say the same.

Like the rest of the suite these use fakes only (FakeIMAP; no network, no mailbox). They say nothing about how a
real server answers a `from:` search."""
from __future__ import annotations

import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli, mail_plan, models, rules as rules_module
from cleanup.mail_imap import MailSession
from cleanup.models import Rules
from cleanup.rules import RulesError, load_rules

from tests.fake_imap import FakeIMAP
from tests.test_mail_categories import CliCase

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc
BANNER_TAIL = ("Mail that Gmail marked Important IS included. Starred mail, labelled mail, drafts and mail from "
               "people you have written to are never touched.")


class Mailbox(CliCase):
    """A Gmail-like account whose old mail comes from a handful of automated senders."""

    def box(self, gmail: bool = True) -> FakeIMAP:
        fake = FakeIMAP(gmail=gmail)
        sent = "[Gmail]/Sent Mail" if gmail else "Sent"
        fake.add_folder(sent, ["\\HasNoChildren", "\\Sent"])
        fake.add_message(sent, from_="me@example.org", to="aunt@family.example", subject="Hello")
        self.fake = fake
        return fake

    def add(self, fake: FakeIMAP, days: int, from_: str, subject: str = "Notice", **kwargs: Any) -> int:
        when = datetime.now(UTC) - timedelta(days=days)
        return fake.add_message(subject=subject, from_=from_, date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                                internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"), **kwargs).uid

    def planned(self, out: str) -> List[str]:
        return [" ".join(line.split()) for line in out.splitlines() if re.match(r"\s+\[sender\]", line)]


class CommandLineTests(Mailbox):
    def test_brief_1_the_option_is_repeatable_and_comma_separated(self) -> None:
        fake = self.box()
        a = self.add(fake, 900, "shipment-tracking@amazon.com")
        b = self.add(fake, 900, "no.reply.alerts@chase.com")
        c = self.add(fake, 900, "deals@steam.example")
        for argv in (["--sender", "shipment-tracking@amazon.com,no.reply.alerts@chase.com"],
                     ["--sender", "shipment-tracking@amazon.com", "--sender", "no.reply.alerts@chase.com"]):
            code, out, err = self.run_cli("trash", *argv)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(len(self.planned(out)), 2, out)
        self.assertEqual(fake.uids("INBOX"), [a, b, c])        # a dry run changes nothing

    def test_brief_1_a_domain_entry_covers_subdomains_but_not_look_alikes(self) -> None:
        fake = self.box()
        self.add(fake, 900, "a@amazon.com")
        self.add(fake, 900, "b@mail.amazon.com")
        self.add(fake, 900, "c@notamazon.com")
        self.add(fake, 900, "d@amazon.com.example.net")
        _code, out, _err = self.run_cli("trash", "--sender", "Amazon.COM")
        self.assertEqual(self.planned(out), ["[sender] a@amazon.com Notice", "[sender] b@mail.amazon.com Notice"])

    def test_brief_1_an_address_entry_is_exact_and_case_insensitive(self) -> None:
        fake = self.box()
        self.add(fake, 900, "Ship@Amazon.com")
        self.add(fake, 900, "other@amazon.com")
        _code, out, _err = self.run_cli("trash", "--sender", "SHIP@amazon.COM")
        self.assertEqual(len(self.planned(out)), 1)

    def test_brief_1_refusals(self) -> None:
        self.box()
        cases = ["", "two words", 'quo"te', "sin'gle", "<a@b.com>", "nodot", "a@nodot", "gmail.com", "googlemail.com",
                 "yahoo.com", "outlook.com", "hotmail.com", "live.com", "icloud.com", "me.com", "aol.com", "proton.me",
                 "protonmail.com", "me@example.org", "a.com,,b.com"]
        for entry in cases:
            with self.subTest(entry):
                code, out, err = self.run_cli("trash", "--sender", entry)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith("cleanup: error:"))
        code, _out, err = self.run_cli("trash", "--sender", ",".join("s%d.example" % i for i in range(101)))
        self.assertEqual(code, 1)
        self.assertIn("100", err)
        code, _out, _err = self.run_cli("trash", "--sender", ",".join("s%d.example" % i for i in range(100)))
        self.assertEqual(code, 0)

    def test_brief_1_exact_addresses_at_public_providers_are_fine(self) -> None:
        fake = self.box()
        self.add(fake, 900, "promo@gmail.com")
        _code, out, _err = self.run_cli("trash", "--sender", "promo@gmail.com")
        self.assertEqual(len(self.planned(out)), 1)

    def test_brief_1_sender_and_category_do_not_mix(self) -> None:
        self.box()
        code, out, err = self.run_cli("trash", "--sender", "amazon.com", "--category", "updates")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("--category", err)
        self.assertIn("--sender", err)

    def test_brief_2_default_age_is_730_and_older_than_overrides_but_not_below_180(self) -> None:
        fake = self.box()
        self.add(fake, 600, "a@amazon.com", "Young")
        self.add(fake, 800, "a@amazon.com", "Old")
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com")
        self.assertEqual(self.planned(out), ["[sender] a@amazon.com Old"])
        self.assertIn("older than 730 days", out.splitlines()[0])
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com", "--older-than", "400")
        self.assertEqual(self.planned(out), ["[sender] a@amazon.com Old", "[sender] a@amazon.com Young"])
        self.assertIn("older than 400 days", out.splitlines()[0])
        code, out, err = self.run_cli("trash", "--sender", "amazon.com", "--older-than", "179")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("180", err)
        code, _out, _err = self.run_cli("trash", "--sender", "amazon.com", "--older-than", "180")
        self.assertEqual(code, 0)

    def test_brief_2_a_rules_file_does_not_lower_the_default_age(self) -> None:
        fake = self.box()
        self.add(fake, 600, "a@amazon.com", "Young")
        path = self.rules_file({"older_than_days": 30})
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com", "--rules", path)
        self.assertEqual(self.planned(out), [])
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com", "--rules", path, "--older-than", "300")
        self.assertEqual(len(self.planned(out)), 1)

    def test_brief_3_the_search_lines_on_gmail(self) -> None:
        fake = self.box()
        self.add(fake, 900, "a@amazon.com")
        self.run_cli("trash", "--sender", "a@amazon.com,chase.com")
        found = [c for c in fake.commands if "from:" in c]
        self.assertEqual(found, ['UID SEARCH X-GM-RAW "from:a@amazon.com older_than:730d"',
                                 'UID SEARCH X-GM-RAW "from:chase.com older_than:730d"'])

    def test_brief_3_the_search_lines_elsewhere(self) -> None:
        fake = self.box(gmail=False)
        self.add(fake, 900, "a@amazon.com")
        self.run_cli("trash", "--sender", "a@amazon.com,chase.com")
        cutoff = datetime.now(UTC) - timedelta(days=730)
        date = "%02d-%s-%04d" % (cutoff.day, ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                                              "Nov", "Dec"][cutoff.month - 1], cutoff.year)
        found = [c for c in fake.commands if c.startswith("UID SEARCH FROM")]
        self.assertEqual(found, ['UID SEARCH FROM "a@amazon.com" BEFORE %s' % date,
                                 'UID SEARCH FROM "chase.com" BEFORE %s' % date])

    def test_brief_3_oldest_first_and_capped(self) -> None:
        fake = self.box()
        self.add(fake, 800, "a@amazon.com", "Third")
        self.add(fake, 1000, "a@amazon.com", "First")
        self.add(fake, 900, "a@amazon.com", "Second")
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com", "--max", "2")
        self.assertEqual(self.planned(out), ["[sender] a@amazon.com First", "[sender] a@amazon.com Second"])

    def test_brief_4_important_and_receipt_subjects_are_planned(self) -> None:
        fake = self.box()
        self.add(fake, 900, "a@amazon.com", "Your order has shipped", labels=["\\Important"])
        self.add(fake, 900, "a@amazon.com", "Your receipt from Amazon")
        self.add(fake, 900, "a@amazon.com", "Statement and invoice", labels=["\\Inbox", "\\Important"])
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com")
        self.assertEqual(len(self.planned(out)), 3)

    def test_brief_4_what_still_protects(self) -> None:
        fake = self.box()
        self.add(fake, 900, "a@amazon.com", "starred", flags=["\\Flagged"])
        self.add(fake, 900, "a@amazon.com", "draft", flags=["\\Draft"])
        self.add(fake, 900, "a@amazon.com", "deleted", flags=["\\Deleted"])
        self.add(fake, 900, "a@amazon.com", "labelled", labels=["My label"])
        self.add(fake, 900, "a@amazon.com", "protected label", labels=["Keep"])
        self.add(fake, 900, "a@amazon.com", "own prefix is fine", labels=["Bot/Receipts"])
        self.add(fake, 900, "aunt@family.example", "someone I wrote to")
        self.add(fake, 900, "x@amazon.com", "on the allowlist")
        path = self.rules_file({"protected_labels": ["Keep"], "allow_senders": ["x@amazon.com"]})
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com,family.example", "--rules", path)
        self.assertEqual(self.planned(out), ["[sender] a@amazon.com own prefix is fine"])

    def test_brief_4_an_unreadable_sent_folder_fails_closed_with_exit_1(self) -> None:
        fake = self.box()
        del fake.folders["[Gmail]/Sent Mail"], fake.attributes["[Gmail]/Sent Mail"]
        self.add(fake, 900, "a@amazon.com")
        for extra in ([], ["--apply"]):
            code, out, err = self.run_cli("trash", "--sender", "amazon.com", *extra)
            self.assertEqual(code, 1)
            self.assertNotIn("Moved", out)
            self.assertIn("Sent", err)
        self.assertFalse([c for c in fake.commands if "from:" in c or c.startswith(("UID COPY", "UID MOVE"))])

    def test_brief_5_the_apply_moves_with_proof_and_the_undo_file_reverses_it(self) -> None:
        fake = self.box()
        for _ in range(3):
            self.add(fake, 900, "a@amazon.com", labels=["\\Important"])
        code, out, err = self.run_cli("trash", "--sender", "amazon.com", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Moved: 3, skipped: 0, failed: 0.", out)
        self.assertEqual(fake.uids("INBOX"), [])
        self.assertTrue(any(re.fullmatch(r"UID SEARCH UID [\d,:]+", c) for c in fake.commands))   # the proof
        path = re.search(r"cleanup undo (\S+) --user", out).group(1).strip("'\"")
        entries = json.loads(Path(path).read_text(encoding="utf-8"))["entries"]
        self.assertEqual(sorted(set(e["state"] for e in entries)), ["done"])
        self.assertEqual({e["action"] for e in entries}, {"trash"})
        code, _out, _err = self.run_cli("undo", path)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.uids("INBOX")), 3)

    def test_brief_6_the_banner_comes_first_and_says_what_it_should(self) -> None:
        fake = self.box()
        self.add(fake, 900, "a@amazon.com")
        for extra in ([], ["--apply"]):
            _code, out, _err = self.run_cli("trash", "--sender", "amazon.com,b@chase.com", *extra)
            self.assertEqual(out.splitlines()[0],
                             "Sender cleanup: from amazon.com, b@chase.com older than 730 days. " + BANNER_TAIL)
        _code, out, _err = self.run_cli("trash", "--sender", "nobody.example")      # also when there is nothing to do
        self.assertTrue(out.startswith("Sender cleanup: from nobody.example older than 730 days. "))

    def test_brief_6_the_dry_run_table_and_the_apply_table(self) -> None:
        fake = self.box()
        self.add(fake, 900, "a@amazon.com", labels=["\\Important"])
        self.add(fake, 900, "a@amazon.com")
        self.add(fake, 900, "a@amazon.com", labels=["\\Important"])
        self.add(fake, 900, "b@chase.com")
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com,chase.com")
        rows = [" ".join(line.split()) for line in out.splitlines()]
        self.assertIn("a@amazon.com 3 2", rows)
        self.assertIn("b@chase.com 1 0", rows)
        self.assertLess(rows.index("a@amazon.com 3 2"), rows.index("Dry run: nothing was changed. Add --apply to do it."))
        self.assertGreater(out.index("a@amazon.com"), out.index("[sender]"))
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com,chase.com", "--apply")
        rows = [" ".join(line.split()) for line in out.splitlines()]
        self.assertIn("a@amazon.com 3 2", rows)
        self.assertIn("b@chase.com 1 0", rows)

    def test_brief_6_apply_never_asks(self) -> None:
        from unittest import mock
        fake = self.box()
        self.add(fake, 900, "a@amazon.com")
        with mock.patch("builtins.input", side_effect=AssertionError("prompted")), \
                mock.patch("getpass.getpass", side_effect=AssertionError("prompted")):
            code, _out, _err = self.run_cli("trash", "--sender", "amazon.com", "--apply")
        self.assertEqual(code, 0)

    def test_brief_7_other_commands_are_unchanged(self) -> None:
        fake = self.box()
        self.add(fake, 200, "x@shop.example", "Big sale", promotion=True)
        code, out, _err = self.run_cli("trash")
        self.assertEqual(code, 0)
        self.assertNotIn("Sender cleanup", out)
        self.assertIn("[promotion]", out)
        code, out, _err = self.run_cli("report")
        self.assertEqual(code, 0)
        self.assertNotIn("Sender cleanup", out)


class RulesFileTests(unittest.TestCase):
    def load(self, data: Any) -> Rules:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_rules(path)

    def test_brief_8_the_field_exists_with_an_empty_default(self) -> None:
        self.assertEqual(Rules().trash_senders, [])
        self.assertEqual(self.load({}).trash_senders, [])

    def test_brief_8_the_same_checks_as_the_option(self) -> None:
        self.assertEqual(self.load({"trash_senders": ["A@B.com", "b.com", "a@b.com"]}).trash_senders, ["a@b.com", "b.com"])
        for bad in (["a b"], ['"x.com'], ["<a@b.com>"], ["nodot"], [""], ["gmail.com"], ["yahoo.com"], "a.com", [5],
                    ["s%d.example" % i for i in range(101)]):
            with self.subTest(bad), self.assertRaises(RulesError):
                self.load({"trash_senders": bad})
        self.assertEqual(self.load({"trash_senders": ["me@gmail.com"]}).trash_senders, ["me@gmail.com"])

    def test_brief_8_the_example_file_equals_the_defaults_and_lists_the_field(self) -> None:
        data = json.loads((ROOT / "rules.example.json").read_text(encoding="utf-8"))
        self.assertIn("trash_senders", data)
        self.assertEqual(load_rules(ROOT / "rules.example.json"), Rules())

    def test_brief_8_the_readme_table_lists_the_field(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        table = text.split("## Settings: the rules file", 1)[1].split("\n## ", 1)[0]
        self.assertRegex(table, r"(?m)^\| `trash_senders` \|")


class ConstantsAndDocsTests(unittest.TestCase):
    def test_the_named_constants(self) -> None:
        self.assertEqual(models.SENDER_DEFAULT_AGE_DAYS, 730)
        self.assertEqual(models.SENDER_MIN_AGE_DAYS, 180)

    def test_brief_10_the_readme_has_the_section_and_the_examples(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("### Sender-based cleanup", text)
        section = text.split("### Sender-based cleanup", 1)[1].split("\n### ", 1)[0]
        self.assertIn("cleanup trash --sender no.reply.alerts@chase.com,shipment-tracking@amazon.com", section)
        self.assertRegex(section, r"cleanup trash --sender [a-z.]+\.com --sender")        # a domain example
        self.assertIn("Sender cleanup: from", section)
        self.assertIn("Mail that Gmail marked Important IS included.", section)
        for phrase in ("preview", "never moved", "NOT protected", "730", "180", "100 entries", "Sent folder"):
            self.assertIn(phrase, section)
        limits = text.split("## Status and limits", 1)[1]
        self.assertIn("Sender-based cleanup", limits)
        # Sender mode was first documented as "fakes only". It has since been used on a real Gmail account
        # (298 messages), so the section must now say what was done for real AND what was not checked.
        self.assertIn("298 messages", limits)
        self.assertIn("Not checked:", limits)

    def test_brief_10_design_notes_describe_it(self) -> None:
        text = (ROOT / "docs" / "DESIGN.md").read_text(encoding="utf-8")
        self.assertIn("## Sender-based cleanup", text)
        self.assertIn("trash_senders", text)
        self.assertIn("test_sender_cleanup.py", text)

    def test_the_not_applied_protections_are_documented_in_the_code(self) -> None:
        source = (ROOT / "src" / "cleanup" / "mail_plan.py").read_text(encoding="utf-8")
        comment = source.split("SENDER MODE IS DELIBERATELY DIFFERENT", 1)[1].split("def match_sender_entry", 1)[0]
        for phrase in ("Gmail Important protection is NOT applied", "receipt-subject rule", "Updates / Primary subject"):
            self.assertIn(phrase, comment)
        self.assertTrue(hasattr(mail_plan, "plan_sender_trash"))
        self.assertTrue(hasattr(rules_module, "SENDER_PUBLIC_DOMAINS"))


class SessionTests(unittest.TestCase):
    def test_brief_5_a_batch_of_important_mail_is_moved_in_one_command(self) -> None:
        import tempfile
        from cleanup.mail_plan import plan_sender_trash
        from cleanup.undo import UndoLog
        from tests.test_mail_imap import creds
        fake = FakeIMAP(gmail=True)
        fake.add_folder("[Gmail]/Sent Mail", ["\\HasNoChildren", "\\Sent"])
        fake.add_many(60, first_day=datetime(2019, 1, 1, tzinfo=UTC), from_="a@amazon.com", labels=["\\Important"])
        session = MailSession.connect(creds(), factory=lambda host, port, timeout: fake)
        r = Rules(max_per_run=100)
        messages, _total = session.scan_sender_candidates(r, ["amazon.com"], 730)
        actions, _eligible = plan_sender_trash(messages, r, ["amazon.com"], 730, correspondents=session.correspondents)
        with tempfile.TemporaryDirectory() as tmp:
            result = session.apply_trash(actions, UndoLog("mail", Path(tmp)), r)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (60, 0, 0))
        self.assertEqual(len([c for c in fake.commands if c.startswith("UID COPY")]), 2)      # 50 + 10
        self.assertEqual(fake.uids("INBOX"), [])


if __name__ == "__main__":
    unittest.main()
