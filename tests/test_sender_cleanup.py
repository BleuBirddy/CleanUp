# SPDX-License-Identifier: GPL-3.0-or-later
"""Sender-based cleanup: `cleanup trash --sender ADDR_OR_DOMAIN` (and `trash_senders` in the rules file).

A narrow, explicit mode: the user names the senders, mail from them goes to Trash when it is older than 2 years
(at least 180 days), EVEN IF Gmail marked it Important and even if its subject looks like a receipt. Starred,
labelled and draft mail, allowlisted senders, unreadable senders and people the user has written to stay protected.

FakeIMAP (a model of a server; its `from:` and `FROM` searches are deliberately LOOSER than a real server's, so the
client's own check is exercised) and, for the lines on the wire, the real imaplib client against a scripted server.
No network, no real mailbox. Nothing here shows how a real Gmail answers `from:` searches.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli
from cleanup.mail_imap import ConnectionLost, MailSession, PrimaryUnavailable
from cleanup.mail_plan import (Correspondents, is_sender_protected, match_sender_entry, plan_sender_trash,
                               plan_trash, sender_age_days, sender_table)
from cleanup.models import (SENDER_DEFAULT_AGE_DAYS, SENDER_MAX_ENTRIES, SENDER_MIN_AGE_DAYS, SENDER_REASON,
                            MessageInfo, Rules, TrashAction)
from cleanup.rules import (SENDER_PUBLIC_DOMAINS, RulesError, SenderError, check_sender_age, check_sender_entry,
                           check_sender_not_own, load_rules, parse_senders)
from cleanup.undo import UndoLog

from tests.fake_imap import FakeIMAP
from tests.scripted_imap import ScriptedServer, ok
from tests.test_mail_categories import CliCase
from tests.test_mail_imap import MailTestCase
from tests.test_rules import RulesTestCase

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
SENT = "[Gmail]/Sent Mail"
AMAZON = "ship@amazon.com"
CHASE = "no.reply.alerts@chase.com"


def ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def info(uid: int = 1, *, age: int = 800, subject: str = "Your package", from_addr: str = AMAZON,
         **kwargs: Any) -> MessageInfo:
    base: Dict[str, Any] = dict(uid=uid, folder="INBOX", from_addr=from_addr, from_domain=from_addr.rpartition("@")[2],
                                subject=subject, date=ago(age), list_unsubscribe=None, size=1000,
                                flags=frozenset(), labels=frozenset(), message_id="<m%d@shop.example>" % uid,
                                uidvalidity=1000, internal_date=ago(age))
    base.update(kwargs)
    return MessageInfo(**base)


NOBODY = Correspondents()
RULES = Rules(max_per_run=100)


def planned(msgs: List[MessageInfo], entries: Tuple[str, ...] = ("amazon.com",), rules: Rules = RULES,
            who: Optional[Correspondents] = NOBODY, age: int = 730) -> List[int]:
    return [a.uid for a in plan_sender_trash(msgs, rules, list(entries), age, NOW, who)[0]]


# ---------------------------------------------------------------------------- the entries

class EntryTests(unittest.TestCase):
    def test_entries_are_lower_cased_and_trimmed(self) -> None:
        self.assertEqual(check_sender_entry("  Ship@Amazon.COM "), "ship@amazon.com")
        self.assertEqual(check_sender_entry("Amazon.com"), "amazon.com")
        self.assertEqual(check_sender_entry("shipment-tracking@amazon.com"), "shipment-tracking@amazon.com")
        self.assertEqual(check_sender_entry("no.reply.alerts@chase.com"), CHASE)
        self.assertEqual(check_sender_entry("a+b=c_d@x-y.example.co.uk"), "a+b=c_d@x-y.example.co.uk")

    def test_every_refusal(self) -> None:
        bad = {
            "empty": "", "blanks": "   ", "space inside": "a b@example.com", "space in a domain": "exa mple.com",
            "double quote": 'a"b@example.com', "single quote": "o'brien@example.com",
            "angle brackets": "<a@example.com>", "angle bracket in a domain": "example.com>", "backtick": "a`b@example.com",
            "backslash": "a\\b@example.com", "tab": "a\tb@example.com", "newline": "a@example.com\nb",
            "domain with no dot": "localhost", "address with a dotless domain": "root@localhost",
            "two at signs": "a@b@example.com", "no local part": "@example.com", "no domain": "a@",
            "leading dot": ".example.com", "trailing dot": "example.com.", "empty label": "a..example.com",
            "leading hyphen": "-example.com", "trailing hyphen": "example-.com", "underscore in a domain": "a_b.example.com",
            "wildcard": "*.example.com", "gmail query operator": "{a b}", "colon": "from:example.com",
            "parenthesis": "(example.com)", "comma": "a@example.com,b@example.com", "semicolon": "a;b@example.com",
            "not ASCII": "bücher.example", "not ASCII address": "ü@example.com",
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(SenderError):
                check_sender_entry(text)
        for value in (None, 5, ["a@b.com"], b"a@b.com"):
            with self.subTest(value), self.assertRaises(SenderError):
                check_sender_entry(value)

    def test_every_public_provider_is_refused_as_a_domain_but_not_as_an_address(self) -> None:
        wanted = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "icloud.com",
                  "me.com", "aol.com", "proton.me", "protonmail.com"}
        self.assertEqual(set(SENDER_PUBLIC_DOMAINS), wanted)
        for domain in sorted(wanted):
            with self.subTest(domain):
                for text in (domain, domain.upper()):
                    with self.assertRaises(SenderError) as caught:
                        check_sender_entry(text)
                    self.assertIn("public mail provider", str(caught.exception))
                self.assertEqual(check_sender_entry("someone@" + domain), "someone@" + domain)
        self.assertEqual(check_sender_entry("em.yahoo.com"), "em.yahoo.com")   # a sub-domain is not the provider

    def test_the_message_names_the_place(self) -> None:
        with self.assertRaises(SenderError) as caught:
            check_sender_entry("a b", "--sender")
        self.assertTrue(str(caught.exception).startswith("--sender:"))

    def test_parse_splits_commas_dedupes_and_keeps_order(self) -> None:
        self.assertEqual(parse_senders(["B@x.com,a.com", "A.com", "b@X.com", "c.example"]),
                         ["b@x.com", "a.com", "c.example"])

    def test_parse_refuses_empty_entries_in_a_list(self) -> None:
        for values in ([], [""], ["a.com,,b.com"], ["a.com,"], [","], ["a.com", " "]):
            with self.subTest(values), self.assertRaises(SenderError):
                parse_senders(values)

    def test_a_rules_list_is_not_split_on_commas(self) -> None:
        with self.assertRaises(SenderError):
            parse_senders(["a.com,b.com"], "trash_senders", split_commas=False)

    def test_at_most_100_distinct_entries(self) -> None:
        self.assertEqual(SENDER_MAX_ENTRIES, 100)
        names = ["s%d.example" % n for n in range(100)]
        self.assertEqual(len(parse_senders(names)), 100)
        self.assertEqual(len(parse_senders(names + names)), 100)                    # duplicates do not count twice
        with self.assertRaises(SenderError) as caught:
            parse_senders(names + ["one.more.example"])
        self.assertIn("at most 100", str(caught.exception))
        with self.assertRaises(SenderError):
            parse_senders([",".join(names + ["one.more.example"])])

    def test_the_account_itself_is_refused(self) -> None:
        for entries in (["me@example.org"], ["ME@Example.Org"], ["a.com", "me@example.org"], ["example.org"]):
            with self.subTest(entries):
                with self.assertRaises(SenderError) as caught:
                    check_sender_not_own(entries, "Me@Example.org")
                self.assertIn("your own account", str(caught.exception))
        check_sender_not_own(["you@example.org", "other.org", "mail.example.org", "notexample.org"], "me@example.org")
        check_sender_not_own(["sub.example.org"], "me@example.org")      # a sub-domain of the own domain is not it
        with self.assertRaises(SenderError):                               # a parent domain of the own domain is
            check_sender_not_own(["example.org"], "me@mail.example.org")

    def test_the_age_floor(self) -> None:
        self.assertEqual((SENDER_DEFAULT_AGE_DAYS, SENDER_MIN_AGE_DAYS, SENDER_REASON), (730, 180, "sender"))
        self.assertEqual(check_sender_age(180), 180)
        self.assertEqual(check_sender_age(3650), 3650)
        for days in (1, 90, 179):
            with self.subTest(days), self.assertRaises(SenderError) as caught:
                check_sender_age(days)
            self.assertIn("at least 180 days", str(caught.exception))

    def test_sender_errors_are_rules_errors(self) -> None:
        self.assertTrue(issubclass(SenderError, RulesError))


class RulesFileTests(RulesTestCase):
    def test_default_is_empty_and_each_object_has_its_own_list(self) -> None:
        a, b = Rules(), Rules()
        a.trash_senders.append("x.com")
        self.assertEqual((Rules().trash_senders, b.trash_senders), ([], []))

    def test_valid_and_normalised(self) -> None:
        got = self.load({"trash_senders": ["Amazon.com", "SHIP@amazon.com", "amazon.com", CHASE]}).trash_senders
        self.assertEqual(got, ["amazon.com", "ship@amazon.com", CHASE])

    def test_every_refusal_names_the_field_and_the_entry_number(self) -> None:
        for bad in ("", "a b@x.com", 'a"b.com', "x@y", "localhost", "gmail.com", "<a@b.com>", 5, None, "a@x.com,b.com"):
            with self.subTest(bad):
                self.assertRejected({"trash_senders": ["ok.example", bad]}, "trash_senders[1]")
        for value in ("amazon.com", {"a": 1}, 5, None):
            with self.subTest(value):
                self.assertRejected({"trash_senders": value}, "trash_senders")

    def test_more_than_100(self) -> None:
        names = ["s%d.example" % n for n in range(101)]
        self.assertEqual(len(self.load({"trash_senders": names[:100]}).trash_senders), 100)
        self.assertRejected({"trash_senders": names}, "trash_senders")


# ---------------------------------------------------------------------------- matching

class MatchTests(unittest.TestCase):
    def test_an_address_entry_is_exact_and_case_insensitive(self) -> None:
        self.assertEqual(match_sender_entry("Ship@Amazon.COM", ["ship@amazon.com"]), "ship@amazon.com")
        self.assertIsNone(match_sender_entry("other@amazon.com", ["ship@amazon.com"]))
        self.assertIsNone(match_sender_entry("xship@amazon.com", ["ship@amazon.com"]))
        self.assertIsNone(match_sender_entry("ship@mail.amazon.com", ["ship@amazon.com"]))

    def test_a_domain_entry_matches_itself_and_subdomains_only(self) -> None:
        for addr in ("a@amazon.com", "A@AMAZON.COM", "a@shipping.amazon.com", "a@x.y.amazon.com"):
            with self.subTest(addr):
                self.assertEqual(match_sender_entry(addr, ["amazon.com"]), "amazon.com")
        for addr in ("a@notamazon.com", "a@amazon.com.evil.example", "a@amazon.co", "a@xamazon.com", "amazon.com", "a@evil.example", "", "a@", "a@com"):
            with self.subTest(addr):
                self.assertIsNone(match_sender_entry(addr, ["amazon.com"]))

    def test_the_exact_address_wins_over_a_domain_and_order_does_not_matter(self) -> None:
        entries = ["amazon.com", "ship.amazon.com", "ship@ship.amazon.com"]
        for order in (entries, entries[::-1]):
            self.assertEqual(match_sender_entry("ship@ship.amazon.com", order), "ship@ship.amazon.com")
            self.assertEqual(match_sender_entry("x@ship.amazon.com", order), "ship.amazon.com")
            self.assertEqual(match_sender_entry("x@amazon.com", order), "amazon.com")

    def test_punycode_and_unicode_domains_are_the_same(self) -> None:
        self.assertEqual(match_sender_entry("info@bücher.example", ["xn--bcher-kva.example"]), "xn--bcher-kva.example")

    def test_no_entries_no_match(self) -> None:
        self.assertIsNone(match_sender_entry("a@amazon.com", []))


# ---------------------------------------------------------------------------- the planner

class PlannerTests(unittest.TestCase):
    def test_a_named_sender_is_planned_with_reason_sender_and_the_entry(self) -> None:
        actions, eligible = plan_sender_trash([info(1)], RULES, ["amazon.com"], 730, NOW, NOBODY)
        self.assertEqual(eligible, 1)
        a = actions[0]
        self.assertEqual((a.uid, a.reason, a.sender, a.category, a.from_addr), (1, "sender", "amazon.com", "", AMAZON))
        self.assertEqual((a.message_id, a.uidvalidity, a.folder), ("<m1@shop.example>", 1000, "INBOX"))

    def test_mail_gmail_marked_important_IS_planned(self) -> None:
        self.assertEqual(planned([info(1, labels=frozenset({"\\Important", "\\Inbox"}))]), [1])
        self.assertEqual(planned([info(1, labels=frozenset({"Important"}))]), [])    # a label the USER made, named so

    def test_the_ordinary_planner_still_protects_the_same_message(self) -> None:
        msg = info(1, labels=frozenset({"\\Important"}), category="primary", list_unsubscribe="<mailto:u@amazon.com>")
        self.assertEqual(plan_trash([msg], Rules(trash_categories=["primary"]), NOW, NOBODY)[0], [])
        self.assertEqual(planned([msg]), [1])

    def test_receipt_and_paper_trail_subjects_ARE_planned(self) -> None:
        for subject in ("Your receipt", "Invoice 12", "Your order has shipped", "Order confirmation #5", "Your statement",
                        "Security code 123456", "Payment received", "Flight itinerary", "Tax form"):
            with self.subTest(subject):
                self.assertEqual(planned([info(1, subject=subject)]), [1])

    def test_nothing_that_protects_is_planned(self) -> None:
        rules = Rules(max_per_run=100, protected_labels=["Keep"])
        for name, change in {
                "starred": dict(flags=frozenset({"\\Flagged"})), "draft": dict(flags=frozenset({"\\Draft"})),
                "deleted": dict(flags=frozenset({"\\Deleted"})), "important keyword": dict(flags=frozenset({"$Important"})),
                "thunderbird tag": dict(flags=frozenset({"$label1"})),
                "user label": dict(labels=frozenset({"My project"})),
                "user label next to Important": dict(labels=frozenset({"\\Important", "Taxes"})),
                "protected label": dict(labels=frozenset({"Keep"})),
                "bot prefix look-alike": dict(labels=frozenset({"Botany"})),
                "unreadable": dict(protected_unknown=True),
                "no sender": dict(from_addr="", from_domain="")}.items():
            with self.subTest(name):
                self.assertEqual(planned([info(1, **change)], rules=rules), [])
        self.assertEqual(planned([info(1)], rules=rules), [1])                       # the control

    def test_the_labels_this_tool_made_and_system_labels_do_not_protect(self) -> None:
        for labels in ({"Bot/Receipts"}, {"\\Inbox", "\\Important", "\\Sent", "\\Unread"}):
            with self.subTest(labels):
                self.assertEqual(planned([info(1, labels=frozenset(labels))]), [1])

    def test_listing_important_in_protected_labels_is_honoured(self) -> None:
        rules = Rules(max_per_run=100, protected_labels=["Important"])
        self.assertEqual(planned([info(1, labels=frozenset({"\\Important"}))], rules=rules), [])

    def test_the_allowlist_still_wins(self) -> None:
        for allow in (AMAZON, "AMAZON.COM", "amazon.com", "shipping.amazon.com"):
            with self.subTest(allow):
                rules = Rules(max_per_run=100, allow_senders=[allow])
                self.assertEqual(planned([info(1, from_addr=AMAZON.replace("@amazon.com", "@shipping.amazon.com")
                                               if allow == "shipping.amazon.com" else AMAZON)], rules=rules), [])
        rules = Rules(max_per_run=100, allow_senders=["other@amazon.com"])
        self.assertEqual(planned([info(1)], rules=rules), [1])

    def test_people_you_have_written_to_are_never_planned(self) -> None:
        self.assertEqual(planned([info(1)], who=Correspondents.from_addresses([AMAZON])), [])
        self.assertEqual(planned([info(1)], who=Correspondents.from_addresses(["boss@amazon.com"])), [])   # the domain
        self.assertEqual(planned([info(1, from_addr="a@mail.amazon.com")],
                                 who=Correspondents.from_addresses(["boss@amazon.com"])), [])           # a subdomain
        self.assertEqual(planned([info(1)], who=Correspondents.from_addresses(["boss@other.example"])), [1])
        # a public provider: only the exact address counts
        self.assertEqual(planned([info(1, from_addr="a@gmail.com"), info(2, from_addr="b@gmail.com")],
                                 entries=("a@gmail.com", "b@gmail.com"), who=Correspondents.from_addresses(["a@gmail.com"])), [2])

    def test_without_the_sent_folder_nothing_is_planned(self) -> None:
        self.assertEqual(planned([info(1)], who=None), [])
        self.assertEqual(plan_sender_trash([info(1)], RULES, ["amazon.com"], 730, NOW)[0], [])

    def test_a_different_sender_is_dropped_whatever_the_server_said(self) -> None:
        msgs = [info(1, from_addr="x@notamazon.com"), info(2, from_addr="x@amazon.com.evil.example"),
                info(3, from_addr="other@example.net"), info(4)]
        self.assertEqual(planned(msgs), [4])
        self.assertEqual(planned([info(1, from_addr="other@amazon.com")], entries=(AMAZON,)), [])

    def test_age_is_strict_and_the_later_date_counts(self) -> None:
        self.assertEqual(planned([info(1, age=731)]), [1])
        self.assertEqual(planned([info(1, age=730)]), [])
        self.assertEqual(planned([info(1, age=200)]), [])
        self.assertEqual(planned([info(1, date=ago(900), internal_date=ago(10))]), [])    # fresh on the server
        self.assertEqual(planned([info(1, date=ago(10), internal_date=ago(900))]), [])    # a fresh Date header
        self.assertEqual(planned([info(1, date=None, internal_date=ago(900))]), [1])
        self.assertEqual(planned([info(1, date=None, internal_date=None)]), [])
        self.assertEqual(planned([info(1, age=200)], age=180), [1])
        self.assertEqual(planned([info(1, age=180)], age=180), [])

    def test_oldest_first_cap_and_eligible_count(self) -> None:
        msgs = [info(1, age=800), info(2, age=1200), info(3, age=900), info(4, age=1000)]
        actions, eligible = plan_sender_trash(msgs, Rules(max_per_run=2), ["amazon.com"], 730, NOW, NOBODY)
        self.assertEqual(([a.uid for a in actions], eligible), ([2, 4], 4))

    def test_the_entry_chosen_is_the_most_specific(self) -> None:
        actions, _n = plan_sender_trash([info(1)], RULES, ["amazon.com", AMAZON], 730, NOW, NOBODY)
        self.assertEqual(actions[0].sender, AMAZON)

    def test_sender_protection_is_the_trash_protection_minus_gmail_important(self) -> None:
        self.assertFalse(is_sender_protected(info(1, labels=frozenset({"\\Important"})), RULES))
        self.assertTrue(is_sender_protected(info(1, labels=frozenset({"\\Important", "Work"})), RULES))
        self.assertTrue(is_sender_protected(info(1, flags=frozenset({"\\Flagged"})), RULES))

    def test_age_defaults_and_the_rules_file_cannot_shorten_it(self) -> None:
        self.assertEqual(sender_age_days(Rules()), 730)
        self.assertEqual(sender_age_days(Rules(older_than_days=30)), 730)
        self.assertEqual(sender_age_days(Rules(older_than_days=1000)), 1000)
        self.assertEqual(sender_age_days(Rules(older_than_days=30), 200), 200)       # explicit wins
        self.assertEqual(sender_age_days(Rules(older_than_days=1000), 200), 200)

    def test_the_table_counts_messages_and_the_important_ones(self) -> None:
        msgs = [info(1, labels=frozenset({"\\Important"})), info(2), info(3, labels=frozenset({"\\Important"})),
                info(4, from_addr=CHASE), info(5, from_addr=CHASE, labels=frozenset({"\\Inbox"}))]
        actions, _n = plan_sender_trash(msgs, RULES, ["amazon.com", "chase.com"], 730, NOW, NOBODY)
        self.assertEqual(sender_table(actions, msgs), [(AMAZON, 3, 2), (CHASE, 2, 0)])
        self.assertEqual(sender_table([], msgs), [])


# ---------------------------------------------------------------------------- the fake server helpers

def gmail_fake(*, sent: bool = True) -> FakeIMAP:
    fake = FakeIMAP(gmail=True)
    fake.now = NOW
    if sent:
        fake.add_folder(SENT, ["\\HasNoChildren", "\\Sent"])
    return fake


def plain_fake(*, sent: bool = True) -> FakeIMAP:
    fake = FakeIMAP(gmail=False)
    if sent:
        fake.add_folder("Sent", ["\\HasNoChildren", "\\Sent"])
    return fake


def wrote_to(fake: FakeIMAP, to: str, folder: str = SENT) -> None:
    fake.add_message(folder, from_="me@example.org", to=to, subject="Re: hello")


def put(fake: FakeIMAP, *, days: int = 800, subject: str = "Your package", from_: str = AMAZON, **kwargs: Any) -> Any:
    when = ago(days)
    return fake.add_message(subject=subject, from_=from_, date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                            internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"), **kwargs)


def searches(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith("UID SEARCH")]


def changes(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith(("UID COPY", "UID MOVE", "UID STORE", "SELECT"))]


# ---------------------------------------------------------------------------- finding candidates

class SearchTests(MailTestCase):
    def test_gmail_sends_one_from_search_per_entry_with_the_age(self) -> None:
        fake = gmail_fake()
        put(fake)
        session = self.sign_in(fake)
        session.scan_sender_candidates(RULES, ["ship@amazon.com", "chase.com", "steampowered.com"], 730, NOW)
        self.assertEqual(searches(fake), [
            'UID SEARCH ALL',
            'UID SEARCH X-GM-RAW "from:ship@amazon.com older_than:730d"',
            'UID SEARCH X-GM-RAW "from:chase.com older_than:730d"',
            'UID SEARCH X-GM-RAW "from:steampowered.com older_than:730d"'])

    def test_the_sent_folder_is_read_before_any_search_and_only_read(self) -> None:
        fake = gmail_fake()
        put(fake)
        self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)
        first_search = next(i for i, c in enumerate(fake.commands) if "X-GM-RAW" in c)
        self.assertLess(fake.commands.index('EXAMINE "%s"' % SENT), first_search)
        self.assertEqual(changes(fake), [])
        self.assertEqual(fake.body_fetches, [])
        self.assertTrue(all("BODY.PEEK" in c for c in fake.commands if c.startswith("UID FETCH")))

    def test_other_servers_use_from_and_before_with_english_month_names(self) -> None:
        for now, cutoff in ((NOW, "21-Dec-2024"), (datetime(2026, 3, 5, tzinfo=UTC), "05-Mar-2024"),
                            (datetime(2026, 9, 30, tzinfo=UTC), "30-Sep-2024")):
            with self.subTest(cutoff):
                fake = plain_fake()
                put(fake)
                self.sign_in(fake).scan_sender_candidates(RULES, ["ship@amazon.com", "chase.com"], 730, now)
                self.assertEqual([c for c in searches(fake) if "FROM" in c],
                                 ['UID SEARCH FROM "ship@amazon.com" BEFORE %s' % cutoff,
                                  'UID SEARCH FROM "chase.com" BEFORE %s' % cutoff])
                self.assertFalse([c for c in fake.commands if "X-GM" in c])

    def test_the_age_on_the_wire_follows_the_age_given(self) -> None:
        fake = gmail_fake()
        self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 180, NOW)
        self.assertIn('UID SEARCH X-GM-RAW "from:amazon.com older_than:180d"', fake.commands)

    def test_candidates_are_the_union_without_duplicates_oldest_first(self) -> None:
        fake = gmail_fake()
        put(fake, days=800)                                   # 1: amazon
        put(fake, days=900, from_=CHASE)                      # 2: chase
        put(fake, days=950, from_="x@steam.example")          # 3: nobody named
        put(fake, days=850)                                   # 4: amazon again
        session = self.sign_in(fake)
        self.assertEqual(session.sender_candidate_uids(RULES, ["amazon.com", AMAZON, "chase.com"], 730, NOW), [1, 2, 4])

    def test_only_messages_older_than_the_age_are_asked_for(self) -> None:
        fake = gmail_fake()
        put(fake, days=800)
        put(fake, days=100)
        messages, total = self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)
        self.assertEqual(([m.uid for m in messages], total), ([1], 1))

    def test_a_sender_the_server_over_matched_is_read_but_dropped_by_the_plan(self) -> None:
        fake = gmail_fake()
        put(fake, from_="x@notamazon.com")                    # the fake's from: is a substring match, like a loose server
        put(fake)
        session = self.sign_in(fake)
        messages, total = session.scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)
        self.assertEqual((total, [m.uid for m in messages]), (2, [1, 2]))
        actions, eligible = plan_sender_trash(messages, RULES, ["amazon.com"], 730, NOW, session.correspondents)
        self.assertEqual(([a.uid for a in actions], eligible), ([2], 1))

    def test_other_servers_over_match_too_and_are_dropped(self) -> None:
        fake = plain_fake()
        put(fake, from_="x@notamazon.com")
        put(fake)
        session = self.sign_in(fake)
        messages, total = session.scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)
        self.assertEqual(total, 2)
        self.assertEqual([a.uid for a in plan_sender_trash(messages, RULES, ["amazon.com"], 730, NOW,
                                                           session.correspondents)[0]], [2])

    def test_headers_come_in_chunks_of_200_and_it_stops_at_enough(self) -> None:
        fake = gmail_fake()
        fake.add_many(1000, first_day=datetime(2020, 1, 1, tzinfo=UTC), from_=AMAZON, subject="Your package")
        session = self.sign_in(fake)
        before = len(fake.commands)
        messages, total = session.scan_sender_candidates(Rules(max_per_run=50), ["amazon.com"], 730, NOW)
        self.assertEqual((total, len(messages)), (1000, 200))             # one chunk was enough for 50
        fetches = [c for c in fake.commands[before:] if c.startswith("UID FETCH")]
        self.assertEqual(len(fetches), 1)
        self.assertTrue(fetches[0].startswith("UID FETCH 1,2,3,"))
        self.assertEqual(len(fetches[0].split(" ")[2].split(",")), 200)
        self.assertIn("X-GM-LABELS", fetches[0])
        self.assertIn("BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)]", fetches[0])

    def test_scan_limit_caps_what_is_read(self) -> None:
        fake = gmail_fake()
        fake.add_many(500, first_day=datetime(2020, 1, 1, tzinfo=UTC), from_=AMAZON, labels=["Taxes"])   # all protected
        messages, total = self.sign_in(fake).scan_sender_candidates(Rules(scan_limit=300, max_per_run=10),
                                                                    ["amazon.com"], 730, NOW)
        self.assertEqual((total, len(messages)), (500, 300))

    def test_nothing_found_reads_no_headers(self) -> None:
        fake = gmail_fake()
        put(fake, from_="x@steam.example")
        before = len(fake.commands)
        self.assertEqual(self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW), ([], 0))
        self.assertFalse([c for c in fake.commands[before:] if c.startswith("UID FETCH")])

    def test_an_unreadable_sent_folder_means_no_search_at_all(self) -> None:
        for fake in (gmail_fake(sent=False), plain_fake(sent=False)):
            put(fake)
            with self.subTest(gmail=fake.gmail):
                with self.assertRaises(PrimaryUnavailable) as caught:
                    self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)
                self.assertIn("Sender cleanup needs the Sent folder", str(caught.exception))
                self.assertIn("Nothing was searched or moved", str(caught.exception))
                self.assertEqual([c for c in searches(fake) if "FROM" in c.upper() and "ALL" not in c], [])
                self.assertFalse([c for c in fake.commands if "X-GM-RAW" in c])

    def test_a_refused_sent_fetch_fails_closed(self) -> None:
        fake = gmail_fake()
        wrote_to(fake, "a@b.example")
        put(fake)
        fake.fail_when = lambda line: ("NO", [b"busy"]) if line.startswith("UID FETCH") else None
        with self.assertRaises(PrimaryUnavailable):
            self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)
        self.assertFalse([c for c in fake.commands if "X-GM-RAW" in c])

    def test_a_lost_connection_stays_a_lost_connection(self) -> None:
        fake = gmail_fake()
        put(fake)

        def drop(line: str) -> Any:
            if line.startswith("UID SEARCH ALL"):
                raise OSError("connection reset")
        fake.fail_when = drop
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)

    def test_a_refused_search_is_an_error_not_an_empty_answer(self) -> None:
        fake = gmail_fake()
        fake.fail_when = lambda line: ("NO", [b"nope"]) if "from:" in line else None
        from cleanup.mail_imap import MailError
        with self.assertRaises(MailError):
            self.sign_in(fake).scan_sender_candidates(RULES, ["amazon.com"], 730, NOW)

    def test_the_ordinary_trash_search_is_unchanged(self) -> None:
        fake = gmail_fake()
        put(fake, category="promotions", subject="Big sale")
        self.sign_in(fake).scan_trash_candidates(Rules(), NOW)
        self.assertEqual(searches(fake), ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"'])


# ---------------------------------------------------------------------------- applying

class ApplyTests(MailTestCase):
    ENTRIES = ["amazon.com", CHASE]

    def preview(self, fake: FakeIMAP, rules: Optional[Rules] = None) -> Tuple[MailSession, Rules, List[TrashAction]]:
        r = rules or Rules(max_per_run=100)
        session = self.sign_in(fake)
        messages, _total = session.scan_sender_candidates(r, self.ENTRIES, 730, NOW)
        actions, _eligible = plan_sender_trash(messages, r, self.ENTRIES, 730, NOW, session.correspondents)
        return session, r, actions

    def three(self) -> FakeIMAP:
        fake = gmail_fake()
        wrote_to(fake, "friend@family.example")
        put(fake, days=900, labels=["\\Important", "\\Inbox"], subject="Your order has shipped")   # 1
        put(fake, days=850, from_=CHASE, labels=["\\Important"], subject="Alert: receipt")        # 2
        put(fake, days=800, subject="Your invoice")                                                  # 3
        return fake

    def test_important_mail_is_moved_through_the_batch_with_proof_and_undo(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        self.assertEqual([(a.uid, a.reason) for a in actions], [(1, "sender"), (2, "sender"), (3, "sender")])
        before = len(fake.commands)
        log = self.new_log()
        result = session.apply_trash(actions, log, r)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (3, 0, 0))
        sent = fake.commands[before:]
        self.assertEqual([c for c in sent if c.startswith("UID COPY")], ['UID COPY 1:3 "[Gmail]/Trash"'])
        self.assertEqual([c for c in sent if c.startswith("UID FETCH") and "UID FLAGS" in c],
                         ["UID FETCH 1:3 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])"])
        self.assertEqual([c for c in sent if c.startswith("UID SEARCH")], ["UID SEARCH UID 1:3"])   # only the proof
        self.assertFalse([c for c in sent if "category:" in c])
        self.assertEqual(fake.uids("INBOX"), [])
        saved = UndoLog.load(log.path)
        self.assertEqual(sorted((e["uid"], e["action"], e["state"], e["folder"], e["to_folder"]) for e in saved.entries),
                         [(u, "trash", "done", "INBOX", "[Gmail]/Trash") for u in (1, 2, 3)])
        self.assertEqual(sorted(set().union(*[set(e) for e in saved.entries])),
                         ["action", "folder", "message_id", "state", "to_folder", "to_uid", "to_uidvalidity", "uid",
                          "uidvalidity"])                                   # the same entry fields as any trash move
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, len(undone.failed)), (3, 0))
        self.assertEqual(len(fake.uids("INBOX")), 3)
        self.assertEqual(fake.uids(fake.trash_name), [])
        self.assert_nothing_destructive(fake)

    def test_the_same_run_on_a_server_with_move(self) -> None:
        fake = plain_fake()
        put(fake, days=900)
        put(fake, days=850)
        session = self.sign_in(fake)
        r = Rules(max_per_run=100)
        messages, _t = session.scan_sender_candidates(r, ["amazon.com"], 730, NOW)
        actions, _e = plan_sender_trash(messages, r, ["amazon.com"], 730, NOW, session.correspondents)
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (2, 0, 0))
        self.assertEqual(fake.uids("INBOX"), [])
        self.assertEqual(len(fake.uids(fake.trash_name)), 2)

    def test_starred_in_the_meantime_is_skipped(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 2).flags.add("\\Flagged")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [2])
        self.assertIn("protected now", dict(session.skip_reasons)["INBOX UID 2"])

    def test_labelled_drafted_or_unreadable_in_the_meantime_is_skipped(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 1).labels.add("Taxes")
        fake.message("INBOX", 2).flags.add("\\Draft")
        fake.message("INBOX", 3).labels.add("Bot/Receipts")            # the tool's own label does not protect
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (1, 2))
        self.assertEqual(fake.uids("INBOX"), [1, 2])

    def test_a_protected_label_added_in_the_meantime_is_skipped(self) -> None:
        fake = self.three()
        r = Rules(max_per_run=100, protected_labels=["Keep"])
        session, _r, actions = self.preview(fake, r)
        fake.message("INBOX", 3).labels.add("Keep")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))

    def test_an_allowlisted_sender_added_in_the_meantime_is_skipped(self) -> None:
        fake = self.three()
        session, _r, actions = self.preview(fake)
        result = session.apply_trash(actions, self.new_log(), Rules(max_per_run=100, allow_senders=[CHASE]))
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [2])

    def test_becoming_important_is_not_a_reason_to_skip(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 3).labels.add("\\Important")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (3, 0))

    def test_a_changed_from_header_is_skipped(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        message = fake.message("INBOX", 3)
        message.headers = message.headers.replace(b"From: ship@amazon.com", b"From: someone@example.net")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [3])
        self.assertIn("no longer from the named sender", dict(session.skip_reasons)["INBOX UID 3"])

    def test_a_from_header_that_became_a_look_alike_or_unreadable_is_skipped(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 1).headers = fake.message("INBOX", 1).headers.replace(b"From: ship@amazon.com",
                                                                                    b"From: ship@notamazon.com")
        fake.message("INBOX", 3).headers = fake.message("INBOX", 3).headers.replace(b"From: ship@amazon.com",
                                                                                    b"From: a@amazon.com, b@amazon.com")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (1, 2))
        self.assertEqual(fake.uids("INBOX"), [1, 3])

    def test_a_sender_who_became_a_correspondent_is_skipped_in_another_session(self) -> None:
        fake = self.three()
        _session, r, actions = self.preview(fake)
        wrote_to(fake, "billing@chase.com")                            # the user writes to chase.com later
        later = self.sign_in(fake)
        result = later.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [2])
        self.assertIn("someone you have written to", later.skip_reasons[0][1])

    def test_a_from_changed_to_a_correspondent_is_skipped_in_the_same_session(self) -> None:
        fake = self.three()
        wrote_to(fake, "boss@helpdesk.example")
        session, r, actions = self.preview(fake)
        self.assertEqual(len(actions), 3)
        message = fake.message("INBOX", 3)
        message.headers = message.headers.replace(b"From: ship@amazon.com", b"From: ship@helpdesk.example")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))     # no longer the named sender (and now a correspondent)
        self.assertEqual(fake.uids("INBOX"), [3])

    def test_a_correspondent_domain_means_nothing_is_planned(self) -> None:
        fake = self.three()
        wrote_to(fake, "boss@amazon.com")
        session, r, actions = self.preview(fake)
        self.assertEqual([a.uid for a in actions], [2])                # chase.com is still fair game
        self.assertEqual(session.apply_trash(actions, self.new_log(), r).done, 1)

    def test_the_one_by_one_path_checks_the_same_things(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 1).flags.add("\\Flagged")
        fake.message("INBOX", 2).headers = fake.message("INBOX", 2).headers.replace(
            b"From: no.reply.alerts@chase.com", b"From: other@example.net")
        fake.message("INBOX", 3).labels.add("\\Important")             # Important does not matter
        fake.fail_when = lambda line: ("NO", [b"busy"]) if line.startswith("UID FETCH 1:3 ") else None
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (1, 2))
        self.assertEqual(fake.uids("INBOX"), [1, 2])
        self.assertEqual(sorted(w for w, _why in session.skip_reasons), ["INBOX UID 1", "INBOX UID 2"])

    def test_a_session_that_never_planned_reads_sent_before_changing_anything(self) -> None:
        fake = self.three()
        _session, r, actions = self.preview(fake)
        later = self.sign_in(fake)
        before = len(fake.commands)
        self.assertEqual(later.apply_trash(actions, self.new_log(), r).done, 3)
        sent = fake.commands[before:]
        self.assertLess(sent.index('EXAMINE "%s"' % SENT), next(i for i, c in enumerate(sent) if c.startswith("SELECT")))

    def test_unreadable_sent_at_apply_time_holds_sender_actions_back_but_not_the_others(self) -> None:
        fake = self.three()
        put(fake, category="promotions", days=200, subject="Big sale", from_="deals@store.example")      # 4
        _session, r, actions = self.preview(fake)
        other = TrashAction(4, "INBOX", "deals@store.example", "Big sale", "promotion",
                            "<INBOX-4@example.com>", fake.uidvalidity["INBOX"], "promotions")
        fake.fail_when = lambda line: ("NO", [b"nope"]) if "Sent" in line and line.startswith("EXAMINE") else None
        later = self.sign_in(fake)
        result = later.apply_trash(actions + [other], self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (1, 3))
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3])
        self.assertTrue(all("Sent folder could not be read" in why for _w, why in later.skip_reasons))

    def test_an_action_without_its_entry_is_never_applied(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        bare = [TrashAction(a.uid, a.folder, a.from_addr, a.subject, "sender", a.message_id, a.uidvalidity) for a in actions]
        result = session.apply_trash(bare, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (0, 3))

    def test_ordinary_actions_still_skip_important_mail(self) -> None:
        fake = gmail_fake()
        put(fake, category="promotions", days=200, labels=["\\Important"])
        session = self.sign_in(fake)
        messages, _t = session.scan_trash_candidates(Rules(), NOW)
        self.assertEqual(plan_trash(messages, Rules(), NOW)[0], [])
        action = TrashAction(1, "INBOX", "news@example.com", "Your package", "promotion", messages[0].message_id,
                             fake.uidvalidity["INBOX"], "promotions")
        result = session.apply_trash([action], self.new_log(), Rules())
        self.assertEqual((result.done, result.skipped), (0, 1))

    def test_a_large_run_is_batched(self) -> None:
        fake = gmail_fake()
        fake.add_many(120, first_day=datetime(2020, 1, 1, tzinfo=UTC), from_=AMAZON, subject="Your package",
                      labels=["\\Important"])
        r = Rules(max_per_run=500)
        session = self.sign_in(fake)
        messages, _t = session.scan_sender_candidates(r, ["amazon.com"], 730, NOW)
        actions, _e = plan_sender_trash(messages, r, ["amazon.com"], 730, NOW, session.correspondents)
        before = len(fake.commands)
        self.assertEqual(session.apply_trash(actions, self.new_log(), r).done, 120)
        copies = [c for c in fake.commands[before:] if c.startswith("UID COPY")]
        self.assertEqual(len(copies), 3)                                # 50 + 50 + 20


# ---------------------------------------------------------------------------- the real imaplib client

SENT_HDR = b"To: ann@family.example\r\n\r\n"
MSG_HDR = (b"From: Amazon <ship@amazon.com>\r\nSubject: Your package\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
           b"Message-ID: <m1@amazon.com>\r\n\r\n")


def sender_server(gmail: bool = True) -> Any:
    def handle(tag: str, command: str) -> Optional[bytes]:
        if command.startswith("CAPABILITY"):
            return ok(tag, b"CAPABILITY IMAP4rev1 MOVE UIDPLUS" + (b" X-GM-EXT-1" if gmail else b""))
        if command.startswith("LIST"):
            return ok(tag, b'LIST (\\HasNoChildren) "/" "INBOX"', b'LIST (\\HasNoChildren \\Sent) "/" "Sent"')
        if command.startswith(("SELECT", "EXAMINE")):
            return b"* 1000 EXISTS\r\n* OK [UIDVALIDITY 7] x\r\n" + tag.encode() + b" OK [READ-ONLY] done\r\n"
        if command.startswith("UID SEARCH ALL"):
            return ok(tag, b"SEARCH 1")
        if command.startswith("UID FETCH 1 (BODY.PEEK[HEADER.FIELDS (TO CC)])"):
            return (b"* 1 FETCH (UID 1 BODY[HEADER.FIELDS (TO CC)] {%d}\r\n" % len(SENT_HDR) + SENT_HDR + b")\r\n"
                    + tag.encode() + b" OK done\r\n")
        if command.startswith("UID SEARCH") and ("from:" in command or "FROM" in command):
            return ok(tag, b"SEARCH 41")
        if command.startswith("UID FETCH 41 "):
            labels = b" X-GM-LABELS (\\Important)" if gmail else b""
            return (b'* 1 FETCH (UID 41 FLAGS (\\Seen)' + labels + b' INTERNALDATE "01-Jan-2024 00:00:00 +0000"'
                    b" RFC822.SIZE 99 BODY[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)] {%d}\r\n"
                    % len(MSG_HDR) + MSG_HDR + b")\r\n" + tag.encode() + b" OK done\r\n")
        return None
    return handle


class WireTests(unittest.TestCase):
    def test_the_gmail_lines_through_the_real_imaplib(self) -> None:
        server = ScriptedServer(sender_server())
        self.addCleanup(server.shutdown)
        session = server.session()
        messages, total = session.scan_sender_candidates(Rules(), ["ship@amazon.com", "chase.com"], 730, NOW)
        self.assertEqual((total, [m.uid for m in messages]), (1, [41]))
        commands = server.commands
        wanted = ['EXAMINE "Sent"', "UID SEARCH ALL", "UID FETCH 1 (BODY.PEEK[HEADER.FIELDS (TO CC)])", 'EXAMINE "INBOX"',
                  'UID SEARCH X-GM-RAW "from:ship@amazon.com older_than:730d"',
                  'UID SEARCH X-GM-RAW "from:chase.com older_than:730d"']
        positions = [commands.index(line) for line in wanted]
        self.assertEqual(positions, sorted(positions))
        self.assertFalse([c for c in commands if c.startswith("SELECT")])
        self.assertEqual(messages[0].labels, frozenset({"\\Important"}))
        actions, eligible = plan_sender_trash(messages, Rules(), ["ship@amazon.com"], 730, NOW, session.correspondents)
        self.assertEqual((len(actions), eligible, actions[0].sender), (1, 1, "ship@amazon.com"))

    def test_the_lines_for_a_server_that_is_not_gmail(self) -> None:
        server = ScriptedServer(sender_server(gmail=False))
        self.addCleanup(server.shutdown)
        server.session().scan_sender_candidates(Rules(), ["ship@amazon.com", "chase.com"], 730, NOW)
        self.assertEqual([c for c in server.commands if "FROM" in c and c.startswith("UID SEARCH")],
                         ['UID SEARCH FROM "ship@amazon.com" BEFORE 21-Dec-2024',
                          'UID SEARCH FROM "chase.com" BEFORE 21-Dec-2024'])
        self.assertFalse([c for c in server.commands if "X-GM" in c])

    def test_an_unreadable_sent_folder_sends_no_search(self) -> None:
        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith("EXAMINE") and "Sent" in command:
                return tag.encode() + b" NO [NONEXISTENT] Unknown Mailbox\r\n"
            return sender_server()(tag, command)
        server = ScriptedServer(handle)
        self.addCleanup(server.shutdown)
        with self.assertRaises(PrimaryUnavailable):
            server.session().scan_sender_candidates(Rules(), ["amazon.com"], 730, NOW)
        self.assertFalse([c for c in server.commands if "from:" in c or "FROM" in c])


# ---------------------------------------------------------------------------- the command line

BANNER = ("Sender cleanup: from %s older than %d days. Mail that Gmail marked Important IS included. Starred mail, "
          "labelled mail, drafts and mail from people you have written to are never touched.")


class SenderCliTests(CliCase):
    def mailbox(self, gmail: bool = True) -> FakeIMAP:
        fake = FakeIMAP(gmail=gmail)
        fake.add_folder(SENT if gmail else "Sent", ["\\HasNoChildren", "\\Sent"])
        wrote_to(fake, "friend@family.example", SENT if gmail else "Sent")
        self.fake = fake
        now = datetime.now(UTC)

        def put_now(days: int, subject: str, from_: str, **kwargs: Any) -> None:
            when = now - timedelta(days=days)
            fake.add_message(subject=subject, from_=from_, date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                             internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"), **kwargs)

        imp = ["\\Important"] if gmail else []
        put_now(900, "Your order has shipped", AMAZON, labels=imp)                       # 1: Important, receipt-ish
        put_now(900, "Your receipt", AMAZON)                                             # 2
        put_now(900, "Alert", CHASE, labels=imp)                                         # 3
        put_now(900, "Starred", AMAZON, flags=["\\Flagged"])                             # 4: starred
        put_now(900, "Labelled", AMAZON, labels=["Taxes"] if gmail else [])              # 5: labelled (Gmail only)
        put_now(900, "Hi", "friend@family.example")                                      # 6: written to
        put_now(900, "Look-alike", "x@notamazon.com")                                    # 7: another sender
        put_now(400, "Too young for two years", AMAZON)                                  # 8
        put_now(900, "Other", "x@steam.example")                                         # 9: not named
        put_now(900, "Draft", AMAZON, flags=["\\Draft"])                                 # 10
        return fake

    def plan_lines(self, out: str) -> List[str]:
        return [line.strip() for line in out.splitlines() if re.match(r"\s+\[[a-z-]+\]  ", line)]

    def test_the_preview_prints_the_banner_the_plan_and_the_table_and_changes_nothing(self) -> None:
        fake = self.mailbox()
        code, out, err = self.run_cli("trash", "--sender", "amazon.com,%s" % CHASE)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[0], BANNER % ("amazon.com, " + CHASE, 730))
        self.assertEqual(self.plan_lines(out), ["[sender]  ship@amazon.com  Your order has shipped",
                                                "[sender]  ship@amazon.com  Your receipt",
                                                "[sender]  no.reply.alerts@chase.com  Alert"])
        table = out[out.index("Would move, per sender:"):].splitlines()
        self.assertEqual([" ".join(r.split()) for r in table[:6]], [
            "Would move, per sender:", "Sender Messages Marked Important", "ship@amazon.com 2 1",
            "no.reply.alerts@chase.com 1 1", "Total 3 2", "Dry run: nothing was changed. Add --apply to do it."])
        self.assertLess(out.index("Sender cleanup:"), out.index("[sender]"))
        self.assertLess(out.index("[sender]"), out.index("Would move, per sender:"))
        self.assertEqual(fake.uids("INBOX"), list(range(1, 11)))
        self.assertEqual(changes(fake), [])
        self.assertIn('UID SEARCH X-GM-RAW "from:amazon.com older_than:730d"', fake.commands)
        self.assertIn('UID SEARCH X-GM-RAW "from:%s older_than:730d"' % CHASE, fake.commands)

    def test_the_option_is_repeatable_and_comma_separated_and_case_insensitive(self) -> None:
        self.mailbox()
        code, out, _err = self.run_cli("trash", "--sender", "AMAZON.com", "--sender", CHASE.upper(), "--sender", "amazon.com")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], BANNER % ("amazon.com, " + CHASE, 730))

    def test_apply_moves_what_the_preview_showed_and_prints_the_table_again(self) -> None:
        fake = self.mailbox()
        code, out, err = self.run_cli("trash", "--sender", "amazon.com,%s" % CHASE, "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[0], BANNER % ("amazon.com, " + CHASE, 730))
        self.assertIn("Moved: 3, skipped: 0, failed: 0.", out)
        self.assertEqual(fake.uids("INBOX"), [4, 5, 6, 7, 8, 9, 10])
        table = out[out.index("Moved, per sender:"):].splitlines()
        self.assertEqual([" ".join(r.split()) for r in table[:4]],
                         ["Moved, per sender:", "Sender Messages Marked Important", "ship@amazon.com 2 1",
                          "no.reply.alerts@chase.com 1 1"])
        self.assertIn("To undo, run:", out)
        self.assertEqual(len(list((self.dir / "home" / "undo").glob("mail-*.json"))), 1)
        self.assertNotIn("Dry run", out)

    def test_apply_has_no_confirmation_prompt(self) -> None:
        self.mailbox()
        import builtins
        from unittest import mock
        with mock.patch.object(builtins, "input", side_effect=AssertionError("asked")):
            code, _out, _err = self.run_cli("trash", "--sender", "amazon.com", "--apply")
        self.assertEqual(code, 0)

    def test_the_undo_file_reverses_it(self) -> None:
        fake = self.mailbox()
        _code, out, _err = self.run_cli("trash", "--sender", "amazon.com", "--apply")
        path = re.search(r"cleanup undo (\S+) --user", out).group(1).strip("'\"")
        code, out, err = self.run_cli("undo", path)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(fake.uids("INBOX")), 10)

    def test_the_default_age_is_two_years_and_older_than_overrides_it(self) -> None:
        fake = self.mailbox()
        code, out, _err = self.run_cli("trash", "--sender", AMAZON, "--older-than", "300")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], BANNER % (AMAZON, 300))
        self.assertIn('UID SEARCH X-GM-RAW "from:%s older_than:300d"' % AMAZON, fake.commands)
        self.assertIn("[sender]  ship@amazon.com  Too young for two years", self.plan_lines(out))
        code, out, _err = self.run_cli("trash", "--sender", AMAZON, "--older-than", "180")
        self.assertEqual(out.splitlines()[0], BANNER % (AMAZON, 180))

    def test_below_the_floor_is_an_error_and_nothing_connects(self) -> None:
        self.mailbox()
        for days in ("179", "90", "1"):
            with self.subTest(days):
                code, out, err = self.run_cli("trash", "--sender", AMAZON, "--older-than", days)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("at least 180 days", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertEqual(self.connects, 0)

    def test_the_rules_file_cannot_shorten_the_default_age_but_explicit_wins(self) -> None:
        self.mailbox()
        path = self.rules_file({"older_than_days": 30})
        _code, out, _err = self.run_cli("trash", "--sender", AMAZON, "--rules", path)
        self.assertEqual(out.splitlines()[0], BANNER % (AMAZON, 730))
        _code, out, _err = self.run_cli("trash", "--sender", AMAZON, "--rules", path, "--older-than", "200")
        self.assertEqual(out.splitlines()[0], BANNER % (AMAZON, 200))
        path = self.rules_file({"older_than_days": 1000})
        _code, out, _err = self.run_cli("trash", "--sender", AMAZON, "--rules", path)
        self.assertEqual(out.splitlines()[0], BANNER % (AMAZON, 1000))
        path = self.rules_file({"category_age_days": {"promotions": 5}, "trash_categories": ["social"]})
        _code, out, _err = self.run_cli("trash", "--sender", AMAZON, "--rules", path)
        self.assertEqual(out.splitlines()[0], BANNER % (AMAZON, 730))

    def test_sender_and_category_are_mutually_exclusive(self) -> None:
        self.mailbox()
        for argv in (["--sender", AMAZON, "--category", "promotions"], ["--category", "social", "--sender", AMAZON]):
            with self.subTest(argv):
                code, out, err = self.run_cli("trash", *argv)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("--sender cannot be combined with --category", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
        path = self.rules_file({"trash_senders": [AMAZON]})
        code, out, err = self.run_cli("trash", "--rules", path, "--category", "social")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("trash_senders cannot be combined with --category", err)
        self.assertEqual(self.connects, 0)

    def test_every_refused_entry_is_one_line_exit_1_and_nothing_connects(self) -> None:
        self.mailbox()
        for entry in ("", "a b", 'a"b', "o'b@x.com", "<a@b.com>", "localhost", "gmail.com", "yahoo.com", "me@example.org",
                      "example.org", "a.com,,b.com"):
            with self.subTest(entry):
                code, out, err = self.run_cli("trash", "--sender", entry)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith("cleanup: error: --sender:"), err)
                self.assertEqual(len(err.strip().splitlines()), 1)
        code, _out, err = self.run_cli("trash", "--sender", ",".join("s%d.example" % n for n in range(101)))
        self.assertEqual(code, 1)
        self.assertIn("at most 100", err)
        self.assertEqual(self.connects, 0)     # the own address is checked after the credentials are known, before connecting
        self.assertEqual(changes(self.fake), [])
        self.assertEqual([c for c in self.fake.commands if "from:" in c], [])

    def test_an_exact_address_at_a_public_provider_is_allowed(self) -> None:
        fake = self.mailbox()
        put(fake, from_="promo@gmail.com", days=900)
        code, out, _err = self.run_cli("trash", "--sender", "promo@gmail.com")
        self.assertEqual(code, 0)
        self.assertIn("[sender]  promo@gmail.com  Your package", self.plan_lines(out))

    def test_the_rules_file_senders_are_used_when_there_is_no_option(self) -> None:
        fake = self.mailbox()
        path = self.rules_file({"trash_senders": ["Amazon.com", CHASE]})
        code, out, _err = self.run_cli("trash", "--rules", path)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], BANNER % ("amazon.com, " + CHASE, 730))
        self.assertEqual(len(self.plan_lines(out)), 3)
        self.assertEqual(changes(fake), [])
        code, out, _err = self.run_cli("trash", "--rules", path, "--sender", "steam.example")    # the option replaces it
        self.assertEqual(out.splitlines()[0], BANNER % ("steam.example", 730))
        self.assertEqual(self.plan_lines(out), ["[sender]  x@steam.example  Other"])

    def test_an_invalid_rules_file_entry_is_refused(self) -> None:
        self.mailbox()
        path = self.rules_file({"trash_senders": ["ok.example", "gmail.com"]})
        code, out, err = self.run_cli("trash", "--rules", path)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("trash_senders[1]", err)

    def test_the_own_address_in_a_rules_file_is_refused_too(self) -> None:
        self.mailbox()
        code, out, err = self.run_cli("trash", "--rules", self.rules_file({"trash_senders": ["me@example.org"]}))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("your own account", err)
        self.assertEqual(self.connects, 0)
        self.assertEqual(changes(self.fake), [])

    def test_the_max_option_caps_the_run(self) -> None:
        fake = self.mailbox()
        code, out, _err = self.run_cli("trash", "--sender", "amazon.com,%s" % CHASE, "--max", "1", "--apply")
        self.assertEqual(code, 0)
        self.assertIn("Moved: 1, skipped: 0, failed: 0.", out)
        self.assertIn("2 more eligible messages left for the next run", out)
        self.assertEqual(len(fake.uids("INBOX")), 9)

    def test_an_unreadable_sent_folder_exits_1_and_sends_no_search_or_move(self) -> None:
        fake = self.mailbox()
        del fake.folders[SENT], fake.attributes[SENT]
        for argv in (["--sender", "amazon.com"], ["--sender", "amazon.com", "--apply"]):
            with self.subTest(argv):
                code, out, err = self.run_cli("trash", *argv)
                self.assertEqual(code, 1)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertIn("Sender cleanup needs the Sent folder", err)
                self.assertIn("Nothing was searched or moved", err)
                self.assertNotIn("Moved", out)
        self.assertEqual([c for c in fake.commands if "X-GM-RAW" in c], [])
        self.assertEqual(changes(fake), [])
        self.assertEqual(len(fake.uids("INBOX")), 10)

    def test_nothing_to_move_says_why(self) -> None:
        self.mailbox()
        code, out, _err = self.run_cli("trash", "--sender", "steam.example", "--older-than", "1000")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], BANNER % ("steam.example", 1000))
        self.assertIn("Nothing to move to Trash.", out)
        self.assertNotIn("per sender", out)
        code, out, _err = self.run_cli("trash", "--sender", "family.example")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to move to Trash.", out)
        self.assertIn("someone you have written to", out)

    def test_other_servers_work_too(self) -> None:
        fake = self.mailbox(gmail=False)
        code, out, err = self.run_cli("trash", "--sender", "amazon.com,%s" % CHASE, "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Moved: 4, skipped: 0, failed: 0.", out)          # no labels there, so the "labelled" one moves too
        self.assertTrue([c for c in fake.commands if c.startswith('UID SEARCH FROM "amazon.com" BEFORE ')])
        table = out[out.index("Moved, per sender:"):].splitlines()
        self.assertEqual(" ".join(table[2].split()), "ship@amazon.com 3 0")

    def test_a_large_table_is_cut_but_the_total_is_complete(self) -> None:
        fake = self.mailbox()
        fake.add_many(120, first_day=datetime(2019, 1, 1, tzinfo=UTC), from_=lambda i: "s%03d@bulk.example" % i,
                      labels=["\\Important"])
        code, out, _err = self.run_cli("trash", "--sender", "bulk.example", "--max", "500")
        self.assertEqual(code, 0)
        self.assertIn("... and 20 more senders (20 messages)", out)
        self.assertIn("Total 120 120", " ".join(out.split()))

    def test_help_describes_the_option(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["trash", "--help"])
        text = " ".join(out.getvalue().split())
        for phrase in ("--sender ADDR_OR_DOMAIN", "EVEN IF Gmail marked it Important", "730 days",
                       "Cannot be combined with --category"):
            self.assertIn(phrase, text)

    def test_ordinary_trash_runs_never_print_the_banner(self) -> None:
        fake = self.mailbox()
        code, out, _err = self.run_cli("trash")
        self.assertEqual(code, 0)
        self.assertNotIn("Sender cleanup", out)
        self.assertFalse([c for c in fake.commands if "from:" in c])


class ExampleFileTests(unittest.TestCase):
    def test_the_example_file_lists_trash_senders_as_empty(self) -> None:
        from pathlib import Path
        data = json.loads((Path(__file__).resolve().parent.parent / "rules.example.json").read_text(encoding="utf-8"))
        self.assertEqual(data["trash_senders"], [])


if __name__ == "__main__":
    unittest.main()
