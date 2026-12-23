# SPDX-License-Identifier: GPL-3.0-or-later
"""Cleaning Gmail's Primary tab, bulk mail only (`cleanup trash --category primary`).

Primary is opt-in by name and never means "all of Primary": a message must have a List-Unsubscribe header, a subject
without any protected word, and a sender the user has never written to (read from the Sent folder), on top of every
protection that applies to all categories. If the Sent folder cannot be read nothing from Primary is planned.

FakeIMAP (a model of a server) and, for the lines on the wire, the real imaplib client against a scripted server.
No network, no real mailbox. Nothing here shows how a real Gmail answers for Primary or for its Sent folder.
"""
from __future__ import annotations

import re
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import mail_imap
from cleanup.mail_imap import ConnectionLost, MailSession, PrimaryUnavailable, add_server_counts
from cleanup.mail_plan import (PRIMARY_EXTRA_PROTECTED_WORDS, PUBLIC_MAIL_DOMAINS, UPDATES_PROTECTED_WORDS,
                               Correspondents, build_report, category_age_days, format_report, plan_trash)
from cleanup.models import MessageInfo, Rules, TrashAction
from cleanup.rules import CategoryError, RulesError, check_server_categories, load_rules, parse_categories
from cleanup.undo import UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP
from tests.scripted_imap import ScriptedServer, ok
from tests.test_mail_categories import CliCase
from tests.test_mail_imap import MailTestCase

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
UNSUB = "<mailto:unsubscribe@shop.example>"
SENT = "[Gmail]/Sent Mail"
HARMLESS = "Spring newsletter from our shop"


def ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def info(uid: int = 1, *, age: int = 500, subject: str = HARMLESS, from_addr: str = "news@shop.example",
         unsubscribe: Optional[str] = UNSUB, category: str = "primary", **kwargs: Any) -> MessageInfo:
    base: Dict[str, Any] = dict(uid=uid, folder="INBOX", from_addr=from_addr, from_domain=from_addr.rpartition("@")[2],
                                subject=subject, date=ago(age), list_unsubscribe=unsubscribe, size=1000,
                                flags=frozenset(), labels=frozenset(), message_id="<m%d@shop.example>" % uid,
                                is_promotion=category == "promotions", uidvalidity=1000, internal_date=ago(age),
                                category=category)
    base.update(kwargs)
    return MessageInfo(**base)


PRIMARY = Rules(trash_categories=["primary"])
NOBODY = Correspondents()


def planned(msgs: List[MessageInfo], rules: Rules = PRIMARY, who: Optional[Correspondents] = NOBODY) -> List[int]:
    return [a.uid for a in plan_trash(msgs, rules, NOW, who)[0]]


# ---------------------------------------------------------------------------- the fake server helpers

def gmail_fake(*, sent: bool = True) -> FakeIMAP:
    fake = FakeIMAP(gmail=True)
    fake.now = NOW
    if sent:
        fake.add_folder(SENT, ["\\HasNoChildren", "\\Sent"])
    return fake


def wrote_to(fake: FakeIMAP, to: str, cc: Optional[str] = None, folder: str = SENT) -> None:
    fake.add_message(folder, from_="me@example.org", to=to, cc=cc, subject="Re: hello")


def put(fake: FakeIMAP, *, category: str = "primary", days: int = 500, subject: str = HARMLESS,
        from_: str = "news@shop.example", unsubscribe: Optional[str] = UNSUB, **kwargs: Any) -> Any:
    when = ago(days)
    return fake.add_message(category=category, subject=subject, from_=from_, unsubscribe=unsubscribe,
                            date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                            internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"), **kwargs)


def searches(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith("UID SEARCH")]


def category_searches(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if "X-GM-RAW" in c]


def mutating(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if c.startswith(("UID COPY", "UID MOVE", "UID STORE", "SELECT"))]


# ---------------------------------------------------------------------------- the planner

class PlannerTests(unittest.TestCase):
    def test_a_bulk_primary_message_is_planned_with_its_own_reason(self) -> None:
        actions, eligible = plan_trash([info(1)], PRIMARY, NOW, NOBODY)
        self.assertEqual(eligible, 1)
        self.assertEqual([(a.uid, a.reason, a.category) for a in actions], [(1, "primary-bulk", "primary")])

    def test_no_unsubscribe_header_no_plan(self) -> None:
        self.assertEqual(planned([info(1, unsubscribe=None)]), [])

    def test_without_the_sent_folder_nothing_is_planned(self) -> None:
        self.assertEqual(planned([info(1)], who=None), [])
        self.assertEqual(plan_trash([info(1)], PRIMARY, NOW)[0], [])       # the default argument fails closed too

    def test_every_updates_word_protects_in_any_capitalisation(self) -> None:
        for word in UPDATES_PROTECTED_WORDS:
            for subject in ("Your %s is here" % word, "YOUR %s IS HERE" % word.upper(), "x%sy" % word.title()):
                with self.subTest(word=word, subject=subject):
                    self.assertEqual(planned([info(1, subject=subject)]), [])

    def test_every_extra_word_protects_in_any_capitalisation(self) -> None:
        for word in PRIMARY_EXTRA_PROTECTED_WORDS:
            for subject in ("Your %s is here" % word, "YOUR %s IS HERE" % word.upper(), "x%sy" % word.title()):
                with self.subTest(word=word, subject=subject):
                    self.assertEqual(planned([info(1, subject=subject)]), [])

    def test_the_extra_list_has_the_words_the_brief_names(self) -> None:
        wanted = ("transaction alert balance deposit charge fraud overdue due loan mortgage insurance claim benefits "
                  "enrollment application admission scholarship interview school tuition grade transcript lease rent "
                  "utility medical health doctor prescription pharmacy vaccine vaccination legal court ticket "
                  "warranty travel flight hotel reservation visa passport").split()
        self.assertEqual(sorted(PRIMARY_EXTRA_PROTECTED_WORDS), sorted(wanted))

    def test_the_words_apply_to_primary_only_where_they_should(self) -> None:
        # An extra word protects primary, but not social (whose subjects are not filtered at all).
        msgs = [info(1, subject="Your flight deal", category="primary"),
                info(2, subject="Your flight deal", category="social")]
        r = Rules(trash_categories=["primary", "social"])
        self.assertEqual(planned(msgs, r), [2])

    def test_the_receipt_rule_still_protects(self) -> None:
        self.assertEqual(planned([info(1, subject="receipt")]), [])

    def test_every_general_protection_still_applies(self) -> None:
        rules = Rules(trash_categories=["primary"], protected_labels=["Keep"], allow_senders=["boss@shop.example"])
        for change in (dict(flags=frozenset({"\\Flagged"})), dict(flags=frozenset({"\\Draft"})),
                       dict(labels=frozenset({"\\Important"})), dict(labels=frozenset({"My project"})),
                       dict(labels=frozenset({"Keep"})), dict(from_addr="boss@shop.example"),
                       dict(protected_unknown=True), dict(from_addr="", from_domain="")):
            with self.subTest(change):
                self.assertEqual(planned([info(1, **change)], rules), [])
        self.assertEqual(planned([info(1)], rules), [1])      # the control: nothing changed, planned

    def test_age_is_strict_and_defaults_to_a_year(self) -> None:
        self.assertEqual(planned([info(1, age=366)]), [1])
        self.assertEqual(planned([info(1, age=365)]), [])
        self.assertEqual(planned([info(1, age=200)]), [])

    def test_an_explicit_age_wins_over_the_year(self) -> None:
        r = Rules(trash_categories=["primary"], category_age_days={"primary": 90})
        self.assertEqual(planned([info(1, age=91), info(2, age=89)], r), [1])

    def test_primary_must_be_selected(self) -> None:
        self.assertEqual(planned([info(1)], Rules()), [])
        self.assertEqual(planned([info(1)], Rules(trash_categories=["social"])), [])

    def test_a_message_with_no_date_at_all_is_not_planned(self) -> None:
        self.assertEqual(planned([info(1, date=None, internal_date=None)]), [])

    def test_default_trash_categories_stay_promotions(self) -> None:
        self.assertEqual(Rules().trash_categories, ["promotions"])

    def test_the_cap_and_the_order(self) -> None:
        msgs = [info(1, age=500), info(2, age=900), info(3, age=700)]
        actions, eligible = plan_trash(msgs, Rules(trash_categories=["primary"], max_per_run=2), NOW, NOBODY)
        self.assertEqual(([a.uid for a in actions], eligible), ([2, 3], 3))


class CorrespondentTests(unittest.TestCase):
    def headers(self, *blocks: str) -> Correspondents:
        return Correspondents.from_headers([b.encode() for b in blocks])

    def test_the_exact_address_in_to_or_cc(self) -> None:
        who = self.headers("To: Ann <ann@gmail.com>\r\n\r\n", "Cc: bob@yahoo.com, Cy <cy@example.com>\r\n\r\n")
        for addr in ("ann@gmail.com", "ANN@Gmail.com", "bob@yahoo.com", "cy@example.com"):
            self.assertTrue(who.knows(addr), addr)

    def test_a_public_provider_only_counts_by_exact_address(self) -> None:
        for domain in sorted(PUBLIC_MAIL_DOMAINS):
            who = self.headers("To: friend@%s\r\n\r\n" % domain)
            with self.subTest(domain):
                self.assertTrue(who.knows("friend@%s" % domain))
                self.assertFalse(who.knows("newsletter@%s" % domain))
                self.assertNotIn(domain, who.domains)

    def test_the_public_provider_list_is_the_one_in_the_brief(self) -> None:
        self.assertEqual(PUBLIC_MAIL_DOMAINS, {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com",
                                               "aol.com", "proton.me", "protonmail.com"})

    def test_any_other_domain_counts_as_a_whole(self) -> None:
        who = self.headers("To: Bob <bob@Acme.Example>\r\n\r\n")
        self.assertTrue(who.knows("news@acme.example"))
        self.assertTrue(who.knows("NEWS@ACME.EXAMPLE"))
        self.assertTrue(who.knows("news@mail.acme.example"))      # a subdomain of a written-to domain
        self.assertFalse(who.knows("news@notacme.example"))
        self.assertFalse(who.knows("news@acme.example.org"))
        self.assertFalse(who.knows("news@example"))

    def test_nothing_written_to_nobody_known(self) -> None:
        self.assertFalse(NOBODY.knows("a@b.example"))
        self.assertFalse(self.headers("To: undisclosed-recipients:;\r\n\r\n").knows("a@b.example"))

    def test_garbled_headers_never_raise(self) -> None:
        who = Correspondents.from_headers([b"", b"\xff\xfe To: <<<>>>\r\n\r\n", b"To: a@b\r\n\r\n",
                                           b"To: ok@fine.example\r\n\r\n"])
        self.assertTrue(who.knows("ok@fine.example"))

    def test_several_headers_and_folded_lines(self) -> None:
        who = self.headers("To: a@one.example,\r\n b@two.example\r\nCc: c@three.example\r\nTo: d@four.example\r\n\r\n")
        for domain in ("one", "two", "three", "four"):
            self.assertTrue(who.knows("x@%s.example" % domain), domain)

    def test_a_sender_without_an_address_is_not_known(self) -> None:
        self.assertFalse(self.headers("To: a@b.example\r\n\r\n").knows(""))

    def test_the_planner_uses_it(self) -> None:
        who = Correspondents.from_addresses(["bob@acme.example", "ann@gmail.com"])
        msgs = [info(1, from_addr="bob@acme.example"), info(2, from_addr="news@acme.example"),
                info(3, from_addr="ann@gmail.com"), info(4, from_addr="other@gmail.com"),
                info(5, from_addr="news@shop.example")]
        self.assertEqual(planned(msgs, who=who), [4, 5])


class AgeAndRulesTests(unittest.TestCase):
    def test_default_age_is_a_year_even_with_a_short_older_than_days(self) -> None:
        self.assertEqual(category_age_days(Rules(older_than_days=30), "primary"), 365)
        self.assertEqual(category_age_days(Rules(), "primary"), 365)
        self.assertEqual(category_age_days(Rules(older_than_days=500), "primary"), 500)

    def test_explicit_wins(self) -> None:
        self.assertEqual(category_age_days(Rules(category_age_days={"primary": 90}), "primary"), 90)
        self.assertEqual(category_age_days(Rules(older_than_days=30, category_age_days={"primary": 400}), "primary"), 400)

    def test_primary_is_an_allowed_value_and_purchases_is_not(self) -> None:
        self.assertEqual(parse_categories(["Primary", "social"]), ["primary", "social"])
        with self.assertRaises(CategoryError) as caught:
            parse_categories(["purchases"])
        self.assertIn("allowed: promotions, social, updates, forums, primary", str(caught.exception))
        with self.assertRaises(CategoryError):
            check_server_categories(["primary"], False)

    def test_the_rules_file_accepts_primary(self) -> None:
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text(json.dumps({"trash_categories": ["promotions", "primary"],
                                        "category_age_days": {"primary": 200}}), encoding="utf-8")
            rules = load_rules(path)
            self.assertEqual((rules.trash_categories, rules.category_age_days), (["promotions", "primary"],
                                                                                 {"primary": 200}))
            path.write_text(json.dumps({"trash_categories": ["primary", "purchases"]}), encoding="utf-8")
            with self.assertRaises(RulesError):
                load_rules(path)


# ---------------------------------------------------------------------------- reading the Sent folder

class SentFolderTests(MailTestCase):
    def test_the_sent_attribute_finds_the_folder_whatever_its_name(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_folder("Gesendet", ["\\HasNoChildren", "\\Sent"])
        wrote_to(fake, "ann@family.example", folder="Gesendet")
        session = self.sign_in(fake)
        who = session.load_correspondents()
        self.assertTrue(who.knows("ann@family.example"))
        self.assertIn('EXAMINE "Gesendet"', fake.commands)

    def test_gmails_own_name_is_the_fallback(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_folder(SENT, ["\\HasNoChildren"])      # no \Sent attribute in the listing
        wrote_to(fake, "ann@family.example")
        self.assertTrue(self.sign_in(fake).load_correspondents().knows("ann@family.example"))

    def test_it_only_reads_and_reads_once_per_session(self) -> None:
        fake = gmail_fake()
        for number in range(3):
            wrote_to(fake, "p%d@x.example" % number)
        session = self.sign_in(fake)
        session.load_correspondents()
        first = list(fake.commands)
        self.assertEqual(session.load_correspondents(), session.correspondents)
        self.assertEqual(fake.commands, first)       # nothing more was sent
        self.assertIn('EXAMINE "%s"' % SENT, first)
        self.assertFalse([c for c in first if c.startswith(("SELECT", "UID STORE", "UID COPY", "UID MOVE", "EXPUNGE"))])
        self.assertEqual(fake.body_fetches, [])
        fetches = [c for c in first if c.startswith("UID FETCH")]
        self.assertEqual(fetches, ["UID FETCH 1:3 (BODY.PEEK[HEADER.FIELDS (TO CC)])"])

    def test_the_newest_5000_are_read_in_chunks_of_200(self) -> None:
        fake = gmail_fake()
        first_day = datetime(2020, 1, 1, tzinfo=UTC)
        fake.add_many(200, SENT, first_day=first_day, from_="me@example.org", to="old@oldfriend.example")
        fake.add_many(5000, SENT, first_day=first_day + timedelta(days=30), from_="me@example.org",
                      to=lambda i: "p%d@newfriend.example" % i if i % 2 else "q@newfriend.example")
        self.assertEqual(mail_imap.SENT_SCAN_LIMIT, 5000)
        session = self.sign_in(fake)
        who = session.load_correspondents()
        fetches = [c for c in fake.commands if c.startswith("UID FETCH")]
        self.assertEqual(len(fetches), 25)
        self.assertEqual(fetches[0], "UID FETCH 201:400 (BODY.PEEK[HEADER.FIELDS (TO CC)])")
        self.assertEqual(fetches[-1], "UID FETCH 5001:5200 (BODY.PEEK[HEADER.FIELDS (TO CC)])")
        self.assertTrue(who.knows("q@newfriend.example"))
        self.assertFalse(who.knows("old@oldfriend.example"))      # beyond the newest 5000: not read

    def test_a_missing_sent_folder_fails_closed(self) -> None:
        fake = gmail_fake(sent=False)
        with self.assertRaises(PrimaryUnavailable) as caught:
            self.sign_in(fake).load_correspondents()
        self.assertIn("Sent folder", str(caught.exception))
        self.assertIn("Nothing was searched or moved", str(caught.exception))

    def test_a_refused_fetch_fails_closed_and_is_not_remembered(self) -> None:
        fake = gmail_fake()
        wrote_to(fake, "a@b.example")
        fake.fail_when = lambda line: ("NO", [b"busy"]) if line.startswith("UID FETCH") else None
        session = self.sign_in(fake)
        with self.assertRaises(PrimaryUnavailable):
            session.load_correspondents()
        self.assertIsNone(session.correspondents)
        fake.fail_when = None
        self.assertTrue(session.load_correspondents().knows("a@b.example"))     # a later try may succeed

    def test_a_lost_connection_is_still_a_lost_connection(self) -> None:
        fake = gmail_fake()
        wrote_to(fake, "a@b.example")

        def drop(line: str) -> Any:
            if line.startswith("UID SEARCH"):
                raise OSError("connection reset")
        fake.fail_when = drop
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).load_correspondents()

    def test_an_empty_sent_folder_is_readable_and_knows_nobody(self) -> None:
        who = self.sign_in(gmail_fake()).load_correspondents()
        self.assertEqual(len(who), 0)
        self.assertFalse(who.knows("a@b.example"))


# ---------------------------------------------------------------------------- finding candidates

class CandidateTests(MailTestCase):
    def test_a_default_run_never_searches_primary_or_reads_sent(self) -> None:
        fake = gmail_fake()
        put(fake)
        put(fake, category="promotions", days=200)
        session = self.sign_in(fake)
        messages, _total = session.scan_trash_candidates(Rules(), NOW)
        self.assertEqual([m.category for m in messages], ["promotions"])
        self.assertFalse([c for c in fake.commands if "primary" in c or "Sent" in c])
        self.assertIsNone(session.correspondents)

    def test_a_scan_for_the_report_does_not_search_primary_either(self) -> None:
        fake = gmail_fake()
        put(fake)
        self.sign_in(fake).scan(Rules(trash_categories=["promotions", "primary"]))
        self.assertFalse([c for c in fake.commands if "primary" in c or "Sent" in c])

    def test_the_search_and_the_tag(self) -> None:
        fake = gmail_fake()
        put(fake, days=800)
        put(fake, days=600, subject="Hotel deals")      # found by the search, kept by the planner
        put(fake, days=100)                             # too young for the default year
        put(fake, category="social", days=800)
        session = self.sign_in(fake)
        r = Rules(trash_categories=["primary"])
        messages, total = session.scan_trash_candidates(r, NOW)
        self.assertEqual((total, [m.uid for m in messages], {m.category for m in messages}), (2, [1, 2], {"primary"}))
        self.assertEqual(category_searches(fake), ['UID SEARCH X-GM-RAW "category:primary older_than:365d"'])
        actions, eligible = plan_trash(messages, r, NOW, session.correspondents)
        self.assertEqual(([a.uid for a in actions], eligible), ([1], 1))
        self.assertEqual(actions[0].reason, "primary-bulk")

    def test_the_sent_folder_is_read_before_the_search(self) -> None:
        fake = gmail_fake()
        put(fake)
        self.sign_in(fake).scan_trash_candidates(Rules(trash_categories=["primary"]), NOW)
        lines = fake.commands
        sent_read = lines.index('EXAMINE "%s"' % SENT)
        search = next(i for i, c in enumerate(lines) if "category:primary" in c)
        self.assertLess(sent_read, search)

    def test_explicit_age_goes_on_the_wire(self) -> None:
        fake = gmail_fake()
        self.sign_in(fake).scan_trash_candidates(Rules(trash_categories=["primary"], category_age_days={"primary": 90}),
                                                 NOW)
        self.assertEqual(category_searches(fake), ['UID SEARCH X-GM-RAW "category:primary older_than:90d"'])

    def test_oldest_first_and_stops_at_enough(self) -> None:
        fake = gmail_fake()
        for number in range(450):
            put(fake, days=1000 - number)
        session = self.sign_in(fake)
        messages, total = session.scan_trash_candidates(Rules(trash_categories=["primary"], max_per_run=5), NOW)
        self.assertEqual((total, len(messages)), (450, 200))           # one chunk of 200 was enough
        self.assertEqual(messages[0].uid, 1)
        messages, total = session.scan_trash_candidates(
            Rules(trash_categories=["primary"], max_per_run=1000, scan_limit=250), NOW)
        self.assertEqual((total, len(messages)), (450, 250))

    def test_mixed_with_promotions(self) -> None:
        fake = gmail_fake()
        put(fake, category="promotions", days=200)
        put(fake)
        r = Rules(trash_categories=["promotions", "primary"])
        session = self.sign_in(fake)
        messages, _total = session.scan_trash_candidates(r, NOW)
        actions, _eligible = plan_trash(messages, r, NOW, session.correspondents)
        self.assertEqual([(a.uid, a.reason) for a in actions], [(2, "primary-bulk"), (1, "promotion")])
        self.assertEqual(category_searches(fake), ['UID SEARCH X-GM-RAW "category:promotions older_than:90d"',
                                                   'UID SEARCH X-GM-RAW "category:primary older_than:365d"'])

    def test_a_message_that_is_also_promotions_is_planned_as_the_stricter_primary(self) -> None:
        fake = gmail_fake()
        put(fake, days=500, subject="Flight sale", also_in=["promotions"])
        r = Rules(trash_categories=["promotions", "primary"])
        session = self.sign_in(fake)
        messages, _total = session.scan_trash_candidates(r, NOW)
        self.assertEqual([m.category for m in messages], ["primary"])
        self.assertEqual(plan_trash(messages, r, NOW, session.correspondents)[0], [])   # "flight" protects it

    def test_unreadable_sent_means_no_search_at_all(self) -> None:
        for how in ("missing", "examine", "search", "fetch"):
            with self.subTest(how):
                fake = gmail_fake(sent=(how != "missing"))
                put(fake)
                wrote_to(fake, "a@b.example") if how != "missing" else None
                if how != "missing":
                    needle = {"examine": "EXAMINE", "search": "UID SEARCH", "fetch": "UID FETCH"}[how]
                    fake.fail_when = lambda line, n=needle: (("NO", [b"nope"]) if n in line and (
                        n != "EXAMINE" or "Sent" in line) else None)
                session = self.sign_in(fake)
                with self.assertRaises(PrimaryUnavailable):
                    session.scan_trash_candidates(Rules(trash_categories=["primary"]), NOW)
                self.assertEqual(category_searches(fake), [])
                self.assertEqual(mutating(fake), [])
                self.assertIsNone(session.correspondents)

    def test_unreadable_sent_stops_a_mixed_run_too(self) -> None:
        fake = gmail_fake(sent=False)
        put(fake, category="promotions", days=200)
        with self.assertRaises(PrimaryUnavailable):
            self.sign_in(fake).scan_trash_candidates(Rules(trash_categories=["promotions", "primary"]), NOW)
        self.assertEqual(category_searches(fake), [])

    def test_the_counts_alone_do_not_need_the_sent_folder(self) -> None:
        fake = gmail_fake(sent=False)
        put(fake)
        session = self.sign_in(fake)
        self.assertEqual(session.trash_candidate_uids(Rules(trash_categories=["primary"]), NOW), [1])
        self.assertEqual(session.category_count(Rules(), "primary"), 1)

    def test_other_servers_refuse_primary(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message()
        with self.assertRaises(CategoryError) as caught:
            self.sign_in(fake).scan_trash_candidates(Rules(trash_categories=["primary"]), NOW)
        self.assertIn("Gmail feature", str(caught.exception))
        self.assertFalse([c for c in fake.commands if c.startswith("UID SEARCH")])


# ---------------------------------------------------------------------------- applying

class ApplyTests(MailTestCase):
    def preview(self, fake: FakeIMAP, rules: Optional[Rules] = None) -> Tuple[MailSession, Rules, List[TrashAction]]:
        r = rules or Rules(trash_categories=["primary"], max_per_run=100)
        session = self.sign_in(fake)
        messages, _total = session.scan_trash_candidates(r, NOW)
        actions, _eligible = plan_trash(messages, r, NOW, session.correspondents)
        return session, r, actions

    def three(self) -> FakeIMAP:
        fake = gmail_fake()
        wrote_to(fake, "friend@family.example")
        put(fake, days=800)
        put(fake, days=700, from_="deals@other.example")
        put(fake, days=600, from_="club@third.example")
        return fake

    def test_a_bulk_primary_message_is_moved_through_the_batch_with_proof_and_undo(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        self.assertEqual([a.uid for a in actions], [1, 2, 3])
        before = len(fake.commands)
        log = self.new_log()
        result = session.apply_trash(actions, log, r)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (3, 0, 0))
        sent = fake.commands[before:]
        self.assertEqual([c for c in sent if c.startswith("UID COPY")], ['UID COPY 1:3 "[Gmail]/Trash"'])
        rechecks = [c for c in sent if c.startswith("UID FETCH") and "UID FLAGS" in c]
        self.assertEqual(rechecks, ["UID FETCH 1:3 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS "
                                    "(MESSAGE-ID FROM LIST-UNSUBSCRIBE)])"])
        self.assertEqual(sorted(c for c in sent if c.startswith("UID SEARCH")),
                         ["UID SEARCH UID 1:3",                                    # the proof: they left the folder
                          'UID SEARCH UID 1:3 X-GM-RAW "category:primary"'])       # the category check
        self.assertEqual(fake.uids("INBOX"), [])
        saved = UndoLog.load(log.path)
        self.assertEqual(sorted((e["uid"], e["action"], e["state"], e["folder"], e["to_folder"])
                                for e in saved.entries),
                         [(u, "trash", "done", "INBOX", "[Gmail]/Trash") for u in (1, 2, 3)])
        trash = {m.uid: re.search(rb"Message-ID: (\S+)", m.headers).group(1).decode()
                 for m in fake.folders[fake.trash_name]}
        for entry in saved.entries:
            self.assertEqual(trash[entry["to_uid"]], entry["message_id"])
        self.assertEqual({e["message_id"] for e in saved.entries}, {a.message_id for a in actions})
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, len(undone.failed)), (3, 0))
        self.assertEqual(len(fake.uids("INBOX")), 3)
        self.assertEqual(fake.uids(fake.trash_name), [])

    def test_a_promotions_only_batch_keeps_the_old_recheck_line(self) -> None:
        fake = gmail_fake()
        put(fake, category="promotions", days=200)
        session, r, actions = self.preview(fake, Rules(max_per_run=100))
        before = len(fake.commands)
        session.apply_trash(actions, self.new_log(), r)
        rechecks = [c for c in fake.commands[before:] if c.startswith("UID FETCH") and "UID FLAGS" in c]
        self.assertEqual(rechecks, ["UID FETCH 1 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])"])

    def test_the_command_count_is_the_same_as_for_another_category(self) -> None:
        def run(category: str) -> int:
            fake = gmail_fake()
            wrote_to(fake, "friend@family.example")
            for number in range(5):
                put(fake, category=category, days=800 - number, from_="n%d@s%d.example" % (number, number))
            r = Rules(trash_categories=[category], max_per_run=100, older_than_days=90, category_age_days={category: 400})
            session, _r, actions = self.preview(fake, r)
            before = len(fake.commands)
            self.assertEqual(session.apply_trash(actions, self.new_log(), r).done, 5)
            # (LIST is asked once per session: Primary already listed the folders when it looked for Sent)
            return len([c for c in fake.commands[before:] if not c.startswith("LIST")])
        self.assertEqual(run("primary"), run("updates"))

    def test_a_message_that_lost_its_header_is_skipped(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        message = fake.message("INBOX", 2)
        message.headers = re.sub(rb"List-Unsubscribe:[^\r]*\r\n", b"", message.headers)
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [2])
        self.assertEqual(session.skip_reasons,
                         [("INBOX UID 2", "the message has no List-Unsubscribe header now (Primary: bulk mail only)")])

    def test_a_sender_who_became_a_correspondent_in_another_session_is_skipped(self) -> None:
        fake = self.three()
        _session, r, actions = self.preview(fake)
        wrote_to(fake, "someone@other.example")           # the user writes to deals@other.example's domain later
        later = self.sign_in(fake)                        # a new session: it reads the Sent folder itself
        result = later.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [2])
        self.assertIn("someone you have written to", later.skip_reasons[0][1])

    def test_a_sender_changed_to_a_correspondent_is_skipped_in_the_same_session(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        message = fake.message("INBOX", 3)
        message.headers = message.headers.replace(b"From: club@third.example", b"From: friend@family.example")
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(fake.uids("INBOX"), [3])

    def test_the_one_by_one_path_checks_both_too(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 1).headers = re.sub(rb"List-Unsubscribe:[^\r]*\r\n", b"", fake.message("INBOX", 1).headers)
        fake.message("INBOX", 2).headers = fake.message("INBOX", 2).headers.replace(
            b"From: deals@other.example", b"From: friend@family.example")
        fake.fail_when = lambda line: ("NO", [b"busy"]) if line.startswith("UID FETCH 1:3 ") else None
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (1, 2))
        self.assertEqual(fake.uids("INBOX"), [1, 2])
        self.assertEqual(sorted(w for w, _why in session.skip_reasons), ["INBOX UID 1", "INBOX UID 2"])

    def test_the_general_recheck_still_applies(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.message("INBOX", 1).flags.add("\\Flagged")
        fake.message("INBOX", 2).labels.add("Taxes")
        fake.message("INBOX", 3).category = "social"       # left Primary
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (0, 3))
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3])
        self.assertIn("no longer in the Gmail category primary", dict(session.skip_reasons)["INBOX UID 3"])

    def test_a_refused_category_check_fails_closed(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        fake.fail_when = lambda line: ("NO", [b"nope"]) if line.startswith("UID SEARCH UID") and "category" in line else None
        result = session.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (0, 3))
        self.assertTrue(all("could not confirm" in why for _w, why in session.skip_reasons))

    def test_a_session_that_never_planned_reads_sent_before_changing_anything(self) -> None:
        fake = self.three()
        _session, r, actions = self.preview(fake)
        later = self.sign_in(fake)
        before = len(fake.commands)
        self.assertEqual(later.apply_trash(actions, self.new_log(), r).done, 3)
        sent = fake.commands[before:]
        self.assertLess(sent.index('EXAMINE "%s"' % SENT), next(i for i, c in enumerate(sent) if c.startswith("SELECT")))

    def test_unreadable_sent_at_apply_time_holds_back_primary_but_not_the_rest(self) -> None:
        fake = self.three()
        put(fake, category="promotions", days=200)
        r = Rules(trash_categories=["promotions", "primary"], max_per_run=100)
        _session, _r, actions = self.preview(fake, r)
        self.assertEqual(len(actions), 4)
        fake.fail_when = lambda line: ("NO", [b"nope"]) if "Sent" in line and line.startswith("EXAMINE") else None
        later = self.sign_in(fake)
        result = later.apply_trash(actions, self.new_log(), r)
        self.assertEqual((result.done, result.skipped), (1, 3))
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3])
        self.assertTrue(all("Sent folder could not be read" in why for _w, why in later.skip_reasons))

    def test_nothing_destructive_is_sent(self) -> None:
        fake = self.three()
        session, r, actions = self.preview(fake)
        session.apply_trash(actions, self.new_log(), r)
        self.assert_nothing_destructive(fake)


# ---------------------------------------------------------------------------- the report

class ReportTests(unittest.TestCase):
    def sign_in(self, fake: FakeIMAP) -> MailSession:
        fake.login("user@example.com", PASSWORD)
        return MailSession(fake, [PASSWORD])

    def test_primary_is_counted_and_labelled_only_when_selected(self) -> None:
        fake = gmail_fake()
        put(fake, days=500)
        put(fake, days=500, unsubscribe=None)       # counted: the report counts before any protection check
        put(fake, days=100)
        for chosen, expect in ((["promotions"], False), (["promotions", "primary"], True)):
            with self.subTest(chosen):
                rules = Rules(trash_categories=chosen)
                report = build_report([], rules, NOW)
                add_server_counts(report, self.sign_in(fake), rules)
                names = [c for c, _d, _n in report.category_counts]
                self.assertEqual("primary" in names, expect)
                text = format_report(report, 90)
                self.assertEqual("primary (bulk mail only is moved)" in text, expect)
                if expect:
                    self.assertEqual(report.category_counts[-1], ("primary", 365, 2))
                    self.assertIn("primary (bulk mail only is moved) 2 messages older than 365 days", text)

    def test_a_default_report_never_searches_primary(self) -> None:
        fake = gmail_fake()
        put(fake)
        report = build_report([], Rules(), NOW)
        add_server_counts(report, self.sign_in(fake), Rules())
        self.assertFalse([c for c in fake.commands if "primary" in c])


# ---------------------------------------------------------------------------- the real imaplib client

SENT_HEADERS = {1: b"To: ann@family.example\r\n\r\n", 2: b"To: Bob <bob@club.example>\r\nCc: cy@gmail.com\r\n\r\n",
                3: b"To: dee@work.example\r\n\r\n"}
INBOX_HDR = (b"From: Shop <news@shop.example>\r\nSubject: Spring newsletter\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
             b"List-Unsubscribe: <mailto:u@shop.example>\r\nMessage-ID: <m1@shop.example>\r\n\r\n")


def primary_server() -> Any:
    def handle(tag: str, command: str) -> Optional[bytes]:
        if command.startswith("CAPABILITY"):
            return ok(tag, b"CAPABILITY IMAP4rev1 MOVE UIDPLUS X-GM-EXT-1")
        if command.startswith("LIST"):
            return ok(tag, b'LIST (\\HasNoChildren) "/" "INBOX"',
                      b'LIST (\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"')
        if command.startswith(("SELECT", "EXAMINE")):
            return b"* 1000 EXISTS\r\n* OK [UIDVALIDITY 7] x\r\n" + tag.encode() + b" OK [READ-ONLY] done\r\n"
        if "X-GM-RAW" in command and "category:primary" in command:
            return ok(tag, b"SEARCH 41")
        if command.startswith("UID SEARCH ALL"):
            return ok(tag, b"SEARCH 1 2 3")
        if command.startswith("UID FETCH 1:3 (BODY.PEEK[HEADER.FIELDS (TO CC)])"):
            out = b""
            for number, header in SENT_HEADERS.items():
                out += (b"* %d FETCH (UID %d BODY[HEADER.FIELDS (TO CC)] {%d}\r\n" % (number, number, len(header))) \
                    + header + b")\r\n"
            return out + tag.encode() + b" OK done\r\n"
        if command.startswith("UID FETCH 41 "):
            return (b'* 1 FETCH (UID 41 FLAGS (\\Seen) X-GM-LABELS (\\Inbox) INTERNALDATE "01-Jan-2024 00:00:00 +0000"'
                    b" RFC822.SIZE 99 BODY[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)] {%d}\r\n"
                    % len(INBOX_HDR) + INBOX_HDR + b")\r\n" + tag.encode() + b" OK done\r\n")
        return None
    return handle


class WireTests(unittest.TestCase):
    def test_the_lines_through_the_real_imaplib(self) -> None:
        server = ScriptedServer(primary_server())
        self.addCleanup(server.shutdown)
        session = server.session()
        messages, total = session.scan_trash_candidates(Rules(trash_categories=["primary"]), NOW)
        self.assertEqual((total, [m.uid for m in messages], messages[0].category), (1, [41], "primary"))
        commands = server.commands
        wanted = ['EXAMINE "[Gmail]/Sent Mail"', "UID SEARCH ALL",
                  "UID FETCH 1:3 (BODY.PEEK[HEADER.FIELDS (TO CC)])", 'EXAMINE "INBOX"',
                  'UID SEARCH X-GM-RAW "category:primary older_than:365d"']
        positions = [commands.index(line) for line in wanted]
        self.assertEqual(positions, sorted(positions))          # in this order: the Sent folder first
        self.assertFalse([c for c in commands if c.startswith("SELECT")])
        who = session.correspondents
        for known in ("ann@family.example", "bob@club.example", "cy@gmail.com", "x@club.example", "x@work.example"):
            self.assertTrue(who.knows(known), known)
        for unknown in ("news@shop.example", "x@gmail.com"):
            self.assertFalse(who.knows(unknown), unknown)
        self.assertEqual(len(plan_trash(messages, Rules(trash_categories=["primary"]), NOW, who)[0]), 1)

    def test_the_sent_header_fetch_is_header_only_and_peeks(self) -> None:
        server = ScriptedServer(primary_server())
        self.addCleanup(server.shutdown)
        server.session().load_correspondents()
        fetches = [c for c in server.commands if c.startswith("UID FETCH")]
        self.assertEqual(fetches, ["UID FETCH 1:3 (BODY.PEEK[HEADER.FIELDS (TO CC)])"])
        self.assertTrue(all("BODY.PEEK[HEADER.FIELDS" in c and "RFC822" not in c for c in fetches))

    def test_an_unreadable_sent_folder_sends_no_search(self) -> None:
        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith("EXAMINE") and "Sent" in command:
                return tag.encode() + b" NO [NONEXISTENT] Unknown Mailbox\r\n"
            return primary_server()(tag, command)
        server = ScriptedServer(handle)
        self.addCleanup(server.shutdown)
        with self.assertRaises(PrimaryUnavailable):
            server.session().scan_trash_candidates(Rules(trash_categories=["primary"]), NOW)
        self.assertFalse([c for c in server.commands if "X-GM-RAW" in c])


# ---------------------------------------------------------------------------- the command line

class PrimaryCliTests(CliCase):
    BANNER = ("Primary: bulk mail only (an unsubscribe header is required), older than %d days; "
              "mail from people you have written to is never touched.")

    def mailbox(self) -> FakeIMAP:
        fake = FakeIMAP(gmail=True)
        fake.add_folder(SENT, ["\\HasNoChildren", "\\Sent"])
        wrote_to(fake, "friend@family.example")
        self.fake = fake
        now = datetime.now(UTC)

        def put_now(days: int, subject: str, from_: str, category: str = "primary", unsub: Optional[str] = UNSUB) -> None:
            when = now - timedelta(days=days)
            fake.add_message(category=category, subject=subject, from_=from_, unsubscribe=unsub,
                             date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                             internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"))

        put_now(800, "Spring newsletter", "news@shop.example")                  # 1: bulk, old
        put_now(200, "Summer newsletter", "news@shop.example")                  # 2: bulk, 200 days
        put_now(800, "Spring newsletter", "friend@family.example")              # 3: from someone written to
        put_now(800, "Your statement", "news@shop.example")                     # 4: protected word
        put_now(800, "Dinner on Friday", "pal@example.net", unsub=None)         # 5: personal, no header
        put_now(200, "Big sale", "deals@store.example", category="promotions")  # 6: promotions
        return fake

    def plan_lines(self, out: str) -> List[str]:
        return [line.strip() for line in out.splitlines() if re.match(r"\s+\[[a-z-]+\]  ", line)]

    def test_the_preview_prints_the_banner_the_plan_and_changes_nothing(self) -> None:
        fake = self.mailbox()
        code, out, err = self.run_cli("trash", "--category", "primary")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(self.BANNER % 365, out.splitlines())
        self.assertEqual(self.plan_lines(out), ["[primary-bulk]  news@shop.example  Spring newsletter"])
        self.assertIn("Dry run: nothing was changed.", out)
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3, 4, 5, 6])
        self.assertEqual(mutating(fake), [])
        self.assertEqual(category_searches(fake), ['UID SEARCH X-GM-RAW "category:primary older_than:365d"'])

    def test_explicit_older_than_wins_over_the_year(self) -> None:
        self.mailbox()
        code, out, _err = self.run_cli("trash", "--category", "primary", "--older-than", "90")
        self.assertEqual(code, 0)
        self.assertIn(self.BANNER % 90, out.splitlines())
        self.assertEqual(self.plan_lines(out), ["[primary-bulk]  news@shop.example  Spring newsletter",
                                                "[primary-bulk]  news@shop.example  Summer newsletter"])
        self.assertIn('UID SEARCH X-GM-RAW "category:primary older_than:90d"', self.fake.commands)

    def test_the_rules_file_age_wins_too(self) -> None:
        self.mailbox()
        path = self.rules_file({"trash_categories": ["primary"], "category_age_days": {"primary": 120}})
        code, out, _err = self.run_cli("trash", "--rules", path)
        self.assertEqual(code, 0)
        self.assertIn(self.BANNER % 120, out.splitlines())
        self.assertEqual(len(self.plan_lines(out)), 2)

    def test_a_short_older_than_days_in_the_rules_does_not_shorten_primary(self) -> None:
        self.mailbox()
        path = self.rules_file({"trash_categories": ["primary"], "older_than_days": 30})
        _code, out, _err = self.run_cli("trash", "--rules", path)
        self.assertIn(self.BANNER % 365, out.splitlines())

    def test_apply_moves_only_the_bulk_mail_and_prints_the_undo_command(self) -> None:
        fake = self.mailbox()
        code, out, err = self.run_cli("trash", "--category", "primary", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Moved: 1, skipped: 0, failed: 0.", out)
        self.assertEqual(fake.uids("INBOX"), [2, 3, 4, 5, 6])
        self.assertIn("To undo, run:", out)
        self.assertEqual(len(list((self.dir / "home" / "undo").glob("mail-*.json"))), 1)

    def test_mixed_promotions_and_primary(self) -> None:
        fake = self.mailbox()
        code, out, _err = self.run_cli("trash", "--category", "promotions,primary", "--apply")
        self.assertEqual(code, 0)
        self.assertIn("Gmail categories searched: promotions (older than 90 days), primary (older than 365 days).", out)
        self.assertEqual(sorted(self.plan_lines(out)), ["[primary-bulk]  news@shop.example  Spring newsletter",
                                                        "[promotion]  deals@store.example  Big sale"])
        self.assertEqual(fake.uids("INBOX"), [2, 3, 4, 5])
        self.assertEqual(out.count("Primary: bulk mail only"), 1)

    def test_the_default_run_never_mentions_or_searches_primary(self) -> None:
        fake = self.mailbox()
        code, out, _err = self.run_cli("trash")
        self.assertEqual(code, 0)
        self.assertNotIn("Primary", out)
        self.assertFalse([c for c in fake.commands if "primary" in c or "Sent" in c])

    def test_an_unreadable_sent_folder_exits_1_and_sends_no_search_or_move(self) -> None:
        fake = self.mailbox()
        del fake.folders[SENT], fake.attributes[SENT]
        for argv in (["--category", "primary"], ["--category", "primary", "--apply"],
                     ["--category", "promotions,primary", "--apply"]):
            with self.subTest(argv):
                code, out, err = self.run_cli("trash", *argv)
                self.assertEqual(code, 1)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertTrue(err.startswith("cleanup: error:"))
                self.assertIn("Sent folder", err)
                self.assertIn("Nothing was searched or moved", err)
                self.assertNotIn("Moved", out)
        self.assertEqual(category_searches(fake), [])
        self.assertEqual(mutating(fake), [])
        self.assertEqual(fake.uids("INBOX"), [1, 2, 3, 4, 5, 6])

    def test_other_servers_refuse_primary_in_one_line(self) -> None:
        fake = FakeIMAP(gmail=False)
        fake.add_message(unsubscribe=UNSUB, internal_date="01-Jan-2020 10:00:00 +0000")
        self.fake = fake
        code, out, err = self.run_cli("trash", "--category", "primary")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Gmail feature", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_nothing_to_move_mentions_primary_protection(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_folder(SENT, ["\\HasNoChildren", "\\Sent"])
        self.fake = fake
        when = datetime.now(UTC) - timedelta(days=800)
        fake.add_message(category="primary", subject="Dinner", unsubscribe=None,
                         date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                         internal_date=when.strftime("%d-%b-%Y %H:%M:%S +0000"))
        code, out, _err = self.run_cli("trash", "--category", "primary")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to move to Trash.", out)
        self.assertIn("Primary mail that is not bulk mail", " ".join(out.split()))

    def test_help_says_what_primary_means(self) -> None:
        import contextlib
        import io
        from cleanup import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["trash", "--help"])
        text = " ".join(out.getvalue().split())
        self.assertIn("forums or primary", text)
        self.assertIn("primary means bulk mail only", text)

    def test_the_report_labels_primary_when_selected(self) -> None:
        self.mailbox()
        code, out, _err = self.run_cli("report", "--rules", self.rules_file({"trash_categories": ["promotions", "primary"]}))
        self.assertEqual(code, 0)
        self.assertIn("primary (bulk mail only is moved)", out)
        before = len(self.fake.commands)
        code, out, _err = self.run_cli("report")
        self.assertNotIn("primary", out)
        self.assertFalse([c for c in self.fake.commands[before:] if "primary" in c or "Sent" in c])


if __name__ == "__main__":
    unittest.main()
