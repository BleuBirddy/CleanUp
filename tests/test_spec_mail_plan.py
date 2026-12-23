# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for mail_plan, written from the written design (interfaces and required behaviour) and
models.py only, not from the implementation.

Fake example.com / example.org addresses only. No network, no real data.
"""
from __future__ import annotations

import base64
import copy
import time
import unittest
from datetime import datetime, timedelta, timezone

from cleanup import mail_plan as mp
from cleanup.models import (
    LabelAction,
    MessageInfo,
    Report,
    Rules,
    TrashAction,
)

UTC = timezone.utc
NOW = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
MIB = 1024 * 1024


def days_ago(n):
    return NOW - timedelta(days=n)


def raw(*lines, eol="\r\n"):
    """Header block as bytes, terminated by a blank line."""
    return (eol.join(lines) + eol + eol).encode("utf-8")


def parse(*lines, eol="\r\n", uid=7, folder="INBOX", size=1234, flags=(), labels=(), promo=False):
    return mp.parse_message_info(uid, folder, raw(*lines, eol=eol), size, flags, labels, promo)


def b_word(text, charset):
    return "=?%s?B?%s?=" % (charset, base64.b64encode(text.encode(charset)).decode("ascii"))


def mk(uid=1, addr="news@example.com", subject="Hello", date=None, unsub=None, size=1000,
       flags=(), labels=(), msgid=None, promo=False, folder="INBOX"):
    addr = addr.lower()
    domain = addr.split("@", 1)[1] if "@" in addr else ""
    return MessageInfo(
        uid=uid, folder=folder, from_addr=addr, from_domain=domain, subject=subject,
        date=date, list_unsubscribe=unsub, size=size, flags=frozenset(flags),
        labels=frozenset(labels), message_id=("<m%d@example.com>" % uid) if msgid is None else msgid,
        is_promotion=promo,
    )


def has_number(text, n):
    return str(n) in text or ("{:,}".format(n)) in text


# --------------------------------------------------------------------------- parse_message_info
class ParseBasicTests(unittest.TestCase):
    def test_all_fields(self):
        info = mp.parse_message_info(
            42, "Some Folder",
            raw("From: News Team <News@Example.COM>", "Subject: Weekly digest",
                "Date: Mon, 01 Jan 2024 10:00:00 +0000",
                "List-Unsubscribe: <https://example.com/u/abc>, <mailto:u@example.com>",
                "Message-ID: <abc123@example.com>"),
            98765, ["\\Seen", "\\Flagged"], ["Work", "\\Important"], True)
        self.assertIsInstance(info, MessageInfo)
        self.assertEqual(info.uid, 42)
        self.assertEqual(info.folder, "Some Folder")
        self.assertEqual(info.from_addr, "news@example.com")
        self.assertEqual(info.from_domain, "example.com")
        self.assertEqual(info.subject, "Weekly digest")
        self.assertEqual(info.date, datetime(2024, 1, 1, 10, 0, tzinfo=UTC))
        self.assertIsNotNone(info.date.tzinfo)
        self.assertIn("https://example.com/u/abc", info.list_unsubscribe)
        self.assertIn("abc123@example.com", info.message_id)
        self.assertEqual(info.size, 98765)
        self.assertEqual(info.flags, frozenset({"\\Seen", "\\Flagged"}))
        self.assertEqual(info.labels, frozenset({"Work", "\\Important"}))
        self.assertIs(info.is_promotion, True)

    def test_flags_and_labels_accept_any_iterable(self):
        info = mp.parse_message_info(1, "INBOX", raw("Subject: x"), 1,
                                     (f for f in ["\\Seen"]), iter(["A", "A", "B"]))
        self.assertEqual(info.flags, frozenset({"\\Seen"}))
        self.assertEqual(info.labels, frozenset({"A", "B"}))
        self.assertIsInstance(info.flags, frozenset)
        self.assertIsInstance(info.labels, frozenset)

    def test_promotion_default_false(self):
        info = mp.parse_message_info(1, "INBOX", raw("Subject: x"), 1, [], [])
        self.assertIs(info.is_promotion, False)

    def test_empty_and_garbage_never_raise(self):
        for data in (b"", b"\r\n", b"\r\n\r\n", b"\x00\x01\x02", b"\xff\xfe\xfd garbage",
                     b"no colon here at all", b":::\r\n:\r\n", b"From\r\nSubject\r\nDate\r\n"):
            with self.subTest(data=data):
                info = mp.parse_message_info(1, "INBOX", data, 0, [], [])
                self.assertEqual(info.from_addr, "")
                self.assertEqual(info.from_domain, "")
                self.assertEqual(info.subject, "")
                self.assertIsNone(info.date)
                self.assertIsNone(info.list_unsubscribe)
                self.assertEqual(info.message_id, "")

    def test_missing_headers_individually(self):
        info = parse("Subject: only subject")
        self.assertEqual(info.from_addr, "")
        self.assertEqual(info.from_domain, "")
        self.assertIsNone(info.date)
        self.assertIsNone(info.list_unsubscribe)
        self.assertEqual(info.message_id, "")
        info = parse("From: a@example.com")
        self.assertEqual(info.subject, "")

    def test_header_names_case_insensitive(self):
        info = parse("FROM: A <A@EXAMPLE.COM>", "SUBJECT: Loud", "date: Mon, 01 Jan 2024 10:00:00 +0000",
                     "list-unsubscribe: <mailto:u@example.com>", "MESSAGE-ID: <x@example.com>")
        self.assertEqual(info.from_addr, "a@example.com")
        self.assertEqual(info.subject, "Loud")
        self.assertIsNotNone(info.date)
        self.assertIsNotNone(info.list_unsubscribe)
        self.assertIn("x@example.com", info.message_id)

    def test_lf_only_and_mixed_line_endings(self):
        a = parse("From: a@example.com", "Subject: lf", eol="\n")
        self.assertEqual((a.from_addr, a.subject), ("a@example.com", "lf"))
        data = b"From: a@example.com\nSubject: mixed\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n\r\n"
        b = mp.parse_message_info(1, "INBOX", data, 1, [], [])
        self.assertEqual((b.from_addr, b.subject), ("a@example.com", "mixed"))
        self.assertIsNotNone(b.date)

    def test_headers_without_terminating_blank_line(self):
        info = mp.parse_message_info(1, "INBOX", b"From: a@example.com\r\nSubject: s", 1, [], [])
        self.assertEqual((info.from_addr, info.subject), ("a@example.com", "s"))

    def test_body_text_is_never_read_as_headers(self):
        data = (b"Subject: real subject\r\n\r\n"
                b"From: attacker@evil.example.org\r\nSubject: BODY-SUBJECT\r\nSECRET BODY TEXT\r\n")
        info = mp.parse_message_info(1, "INBOX", data, 1, [], [])
        self.assertEqual(info.subject, "real subject")
        self.assertEqual(info.from_addr, "")
        self.assertNotIn("SECRET", repr(info))
        self.assertNotIn("BODY-SUBJECT", repr(info))


class ParseSubjectTests(unittest.TestCase):
    def test_folded_subject_crlf(self):
        info = parse("Subject: Hello", " world", "From: a@example.com")
        self.assertNotIn("\r", info.subject)
        self.assertNotIn("\n", info.subject)
        self.assertTrue(info.subject.startswith("Hello"))
        self.assertTrue(info.subject.endswith("world"))
        self.assertEqual(info.from_addr, "a@example.com")

    def test_folded_subject_tab_and_many_lines(self):
        info = parse("Subject: one", "\ttwo", " three", "\tfour")
        for word in ("one", "two", "three", "four"):
            self.assertIn(word, info.subject)
        self.assertNotIn("\r", info.subject)
        self.assertNotIn("\n", info.subject)

    def test_fold_inside_from_header(self):
        info = parse("From: \"Long Name\"", " <fold@Example.com>")
        self.assertEqual(info.from_addr, "fold@example.com")

    def test_encoded_words_several_charsets_base64(self):
        samples = [
            ("utf-8", "Caf\u00e9 cr\u00e8me \u2013 \u65e5\u672c\u8a9e"),
            ("iso-8859-1", "Caf\u00e9 na\u00efve"),
            ("iso-8859-15", "Prix 5\u20ac"),
            ("windows-1252", "Price \u20ac5 \u201cquoted\u201d"),
            ("koi8-r", "\u041f\u0440\u0438\u0432\u0435\u0442"),
            ("iso-2022-jp", "\u3053\u3093\u306b\u3061\u306f"),
            ("shift_jis", "\u3053\u3093\u306b\u3061\u306f"),
            ("big5", "\u4f60\u597d"),
            ("gb2312", "\u4f60\u597d"),
        ]
        for charset, text in samples:
            with self.subTest(charset=charset):
                info = parse("Subject: " + b_word(text, charset))
                self.assertEqual(info.subject, text)

    def test_encoded_words_q_encoding(self):
        cases = [
            ("=?iso-8859-1?Q?caf=E9_au_lait?=", "caf\u00e9 au lait"),
            ("=?UTF-8?q?caf=C3=A9_au_lait?=", "caf\u00e9 au lait"),
            ("=?windows-1252?Q?=80_5?=", "\u20ac 5"),
        ]
        for header, want in cases:
            with self.subTest(header=header):
                self.assertEqual(parse("Subject: " + header).subject, want)

    def test_encoded_word_mixed_with_plain_text(self):
        info = parse("Subject: Re: " + b_word("\u00fcber", "utf-8") + " tail")
        self.assertEqual(info.subject, "Re: \u00fcber tail")

    def test_adjacent_encoded_words_folded_are_joined(self):
        info = parse("Subject: =?utf-8?B?SGVs?=", " =?utf-8?B?bG8=?=")
        self.assertEqual(info.subject, "Hello")

    def test_bad_encoded_words_never_raise(self):
        for subject in ("=?x-nonexistent-charset?B?SGk=?=", "=?utf-8?B?!!!not base64!!!?=",
                        "=?utf-8?Q?=ZZ=?=", "=?utf-8?X?abc?=", "=?utf-8?B?", "=?=?=?=",
                        "=?utf-8?B?/w==?="):
            with self.subTest(subject=subject):
                info = parse("Subject: " + subject)
                self.assertIsInstance(info.subject, str)

    def test_raw_8bit_subject_never_raises(self):
        for payload in (b"caf\xe9", b"\xff\xfe", "caf\u00e9".encode("utf-8")):
            with self.subTest(payload=payload):
                data = b"From: a@example.com\r\nSubject: " + payload + b"\r\n\r\n"
                info = mp.parse_message_info(1, "INBOX", data, 1, [], [])
                self.assertIsInstance(info.subject, str)
                self.assertEqual(info.from_addr, "a@example.com")

    def test_subject_with_fake_header_text_does_not_spoof_from(self):
        info = parse("Subject: Re: From: spoof@evil.example.org", "From: real@example.com")
        self.assertEqual(info.from_addr, "real@example.com")

    def test_folded_continuation_that_looks_like_a_header_is_not_a_header(self):
        info = parse("Subject: Hello", " From: spoof@evil.example.org")
        self.assertEqual(info.from_addr, "")
        self.assertEqual(info.from_domain, "")
        info = parse("Subject: Hello", " List-Unsubscribe: <mailto:x@example.com>")
        self.assertIsNone(info.list_unsubscribe)

    def test_subject_that_decodes_to_crlf_injection_does_not_raise_or_spoof(self):
        evil = "=?utf-8?Q?Hi=0D=0ABcc:_evil@example.org=0D=0AFrom:_spoof@evil.example.org?="
        info = parse("Subject: " + evil, "From: real@example.com")
        self.assertIsInstance(info.subject, str)
        self.assertEqual(info.from_addr, "real@example.com")

    def test_duplicate_headers_do_not_raise(self):
        info = parse("From: a@example.com", "From: b@example.org", "Subject: one", "Subject: two",
                     "Date: Mon, 01 Jan 2024 10:00:00 +0000", "Date: Tue, 02 Jan 2024 10:00:00 +0000",
                     "Message-ID: <1@example.com>", "Message-ID: <2@example.com>",
                     "List-Unsubscribe: <mailto:a@example.com>", "List-Unsubscribe: <mailto:b@example.com>")
        self.assertIn(info.from_addr, ("a@example.com", "b@example.org"))
        self.assertIn(info.subject, ("one", "two"))
        self.assertIsNotNone(info.date)

    def test_huge_subject_is_fast(self):
        start = time.monotonic()
        info = parse("Subject: " + "word " * 50000, "From: a@example.com")
        self.assertLess(time.monotonic() - start, 10.0)
        self.assertIsInstance(info.subject, str)
        self.assertEqual(info.from_addr, "a@example.com")

    def test_pathological_from_never_raises(self):
        for value in ("<" * 5000, "\"" * 5001, "(" * 3000 + "a@example.com", "@" * 2000,
                      "a@" + "b." * 3000 + "com"):
            with self.subTest(value=value[:20]):
                start = time.monotonic()
                info = parse("From: " + value)
                self.assertLess(time.monotonic() - start, 10.0)
                self.assertIsInstance(info.from_addr, str)


class ParseFromTests(unittest.TestCase):
    def check(self, header_value, want_addr, want_domain):
        info = parse("From: " + header_value)
        self.assertEqual(info.from_addr, want_addr, header_value)
        self.assertEqual(info.from_domain, want_domain, header_value)

    def test_from_forms(self):
        cases = [
            ("John <john@example.com>", "john@example.com", "example.com"),
            ('"Doe, John" <John.Doe@Example.COM>', "john.doe@example.com", "example.com"),
            ("<bare@example.com>", "bare@example.com", "example.com"),
            ("Plain@EXAMPLE.org", "plain@example.org", "example.org"),
            ("Name <user+tag@Sub.Example.com>", "user+tag@sub.example.com", "sub.example.com"),
            ('"Evil <a@evil.example.org>" <real@example.com>', "real@example.com", "example.com"),
            ('"a@evil.example.org" <real@example.com>', "real@example.com", "example.com"),
            ('"<script>" <x@example.com>', "x@example.com", "example.com"),
            ("  Padded   <  pad@example.com  >  ", "pad@example.com", "example.com"),
            (b_word("Jos\u00e9 \u00dcber", "utf-8") + " <jose@example.com>", "jose@example.com", "example.com"),
        ]
        for value, addr, domain in cases:
            with self.subTest(value=value):
                self.check(value, addr, domain)

    def test_encoded_word_inside_a_quoted_display_name_does_not_hide_the_address(self):
        # Seen on a real inbox (272 old promotions): the name is an encoded word inside quotes, the address plain.
        # The address comes from the addr-spec; the decoded name (here "Hello @@ World") must not matter.
        cases = [
            '"' + b_word("Hello @@ World", "utf-8") + '" <store@mail.example.com>',
            '"=?utf-8?Q?Hello_=40=40_World?=" <store@mail.example.com>',
            '"' + b_word("Doe, John", "utf-8") + '" <store@mail.example.com>',
            '"' + b_word('He said "hi" <x@evil.example.org>', "utf-8") + '" <store@mail.example.com>',
            '"' + b_word("Caf\u00e9", "iso-8859-1") + '" <store@mail.example.com>',
            '"' + b_word("\u65e5\u672c\u8a9e", "iso-2022-jp") + '" <store@mail.example.com>',
            '"' + b_word("\u041f\u0440\u0438\u0432\u0435\u0442", "koi8-r") + '" <store@mail.example.com>',
            b_word("Hello @@ World", "utf-8") + " <store@mail.example.com>",
            '"' + b_word("Hello", "utf-8") + " " + b_word("World", "utf-8") + '" <store@mail.example.com>',
            '"' + b_word("Hello", "utf-8") + '"\r\n <store@mail.example.com>',
        ]
        for value in cases:
            with self.subTest(value=value):
                info = parse("From: " + value)
                self.assertEqual((info.from_addr, info.from_domain), ("store@mail.example.com", "mail.example.com"))
                self.assertFalse(info.protected_unknown)
        info = parse("From: " + '"' + b_word("x", "utf-8") + '" <x-x@mail.example.com>')
        self.assertEqual((info.from_addr, info.protected_unknown), ("x-x@mail.example.com", False))

    def test_folded_from_header_with_an_encoded_name(self):
        info = parse('From: "' + b_word("Hello", "utf-8") + '"', "  <store@mail.example.com>")
        self.assertEqual((info.from_addr, info.protected_unknown), ("store@mail.example.com", False))

    def test_real_junk_next_to_an_encoded_name_is_still_unknown(self):
        name = '"' + b_word("Hello", "utf-8") + '"'
        for value in (name + " <a@example.com>, <b@example.org>", name + " <a@b@example.com>",
                      name + " <a@example.com", name + " a@example.com>", '"' + b_word("Hello", "utf-8") + " <a@example.com>"):
            with self.subTest(value=value):
                info = parse("From: " + value)
                self.assertEqual(info.from_addr, "")
                self.assertTrue(info.protected_unknown)

    def test_a_trusted_address_hidden_in_an_encoded_name_is_not_the_sender(self):
        m = parse('From: "' + b_word("boss@example.com", "utf-8") + '" <evil@evil.example.org>')
        self.assertEqual(m.from_addr, "evil@evil.example.org")
        self.assertFalse(mp.is_allowed_sender(m, ["boss@example.com"]))
        self.assertFalse(mp.is_allowed_sender(m, ["example.com"]))

    def test_raw_utf8_display_name(self):
        data = b"From: J\xc3\xbcrgen <j@example.com>\r\n\r\n"
        info = mp.parse_message_info(1, "INBOX", data, 1, [], [])
        self.assertEqual(info.from_addr, "j@example.com")

    def test_from_without_address(self):
        for value in ("Undisclosed recipients", "undisclosed-recipients:;", "", "   "):
            with self.subTest(value=value):
                info = parse("From: " + value)
                self.assertEqual(info.from_addr, "")
                self.assertEqual(info.from_domain, "")

    def test_multiple_addresses_stay_consistent(self):
        info = parse("From: a@example.com, B@Example.org")
        self.assertEqual(info.from_addr, info.from_addr.lower())
        if info.from_addr:
            self.assertEqual(info.from_domain, info.from_addr.rpartition("@")[2])

    def test_invariants_over_many_inputs(self):
        for value in ("A <A@B.C>", "x", "@", "a@", "@b", "a@b@example.com", "<>", "\\", "a@example.com>"):
            with self.subTest(value=value):
                info = parse("From: " + value)
                self.assertEqual(info.from_addr, info.from_addr.lower())
                self.assertEqual(info.from_domain, info.from_domain.lower())
                if "@" in info.from_addr:
                    self.assertEqual(info.from_domain, info.from_addr.rpartition("@")[2])
                else:
                    self.assertEqual(info.from_domain, "")


class ParseDateTests(unittest.TestCase):
    def date(self, value):
        return parse("Date: " + value).date

    def test_timezone_offsets_give_correct_instant(self):
        cases = [
            ("Mon, 01 Jan 2024 10:00:00 +0000", datetime(2024, 1, 1, 10, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 +0200", datetime(2024, 1, 1, 8, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 -0500", datetime(2024, 1, 1, 15, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 +0530", datetime(2024, 1, 1, 4, 30, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 +1400", datetime(2023, 12, 31, 20, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 -1200", datetime(2024, 1, 1, 22, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 GMT", datetime(2024, 1, 1, 10, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 EST", datetime(2024, 1, 1, 15, 0, tzinfo=UTC)),
            ("Mon, 01 Jan 2024 10:00:00 +0000 (UTC)", datetime(2024, 1, 1, 10, 0, tzinfo=UTC)),
            ("1 Jan 2024 10:00:00 +0100", datetime(2024, 1, 1, 9, 0, tzinfo=UTC)),
        ]
        for value, want in cases:
            with self.subTest(value=value):
                got = self.date(value)
                self.assertIsNotNone(got)
                self.assertIsNotNone(got.tzinfo)
                self.assertIsNotNone(got.utcoffset())
                self.assertEqual(got, want)

    def test_naive_dates_are_assumed_utc(self):
        for value in ("Mon, 01 Jan 2024 10:00:00", "Mon, 01 Jan 2024 10:00:00 -0000"):
            with self.subTest(value=value):
                got = self.date(value)
                self.assertIsNotNone(got)
                self.assertIsNotNone(got.tzinfo)
                self.assertEqual(got.utcoffset(), timedelta(0))
                self.assertEqual(got, datetime(2024, 1, 1, 10, 0, tzinfo=UTC))

    def test_missing_or_invalid_dates_are_none(self):
        self.assertIsNone(parse("Subject: x").date)
        for value in ("", "yesterday", "not a date", "Mon, 32 Jan 2024 10:00:00 +0000",
                      "Mon, 01 Foo 2024 10:00:00 +0000", "Mon, 01 Jan 2024 10:00:00 +9999",
                      "\u2603\u2603\u2603", "0", "2024-13-45T99:99:99Z"):
            with self.subTest(value=value):
                self.assertIsNone(self.date(value))

    def test_date_results_are_comparable_with_each_other(self):
        a = self.date("Mon, 01 Jan 2024 10:00:00")
        b = self.date("Mon, 01 Jan 2024 10:00:00 +0200")
        self.assertTrue(b < a)  # would raise TypeError if one were naive

    def test_far_future_and_past_dates_do_not_raise(self):
        for value in ("Fri, 01 Jan 2100 00:00:00 +0000", "Mon, 01 Jan 1971 00:00:00 +0000"):
            with self.subTest(value=value):
                self.assertIsNotNone(self.date(value))


# --------------------------------------------------------------------------- is_allowed_sender
class AllowedSenderTests(unittest.TestCase):
    def test_empty_allowlist(self):
        self.assertFalse(mp.is_allowed_sender(mk(addr="a@example.com"), []))
        self.assertFalse(mp.is_allowed_sender(mk(addr="a@example.com"), ()))

    def test_exact_address(self):
        m = mk(addr="boss@example.com")
        self.assertTrue(mp.is_allowed_sender(m, ["boss@example.com"]))
        self.assertTrue(mp.is_allowed_sender(m, ["other@example.com", "boss@example.com"]))
        self.assertFalse(mp.is_allowed_sender(m, ["other@example.com"]))

    def test_address_entry_is_case_insensitive(self):
        m = mk(addr="boss@example.com")
        self.assertTrue(mp.is_allowed_sender(m, ["BOSS@Example.COM"]))
        self.assertTrue(mp.is_allowed_sender(m, ("Boss@example.com",)))

    def test_address_entry_does_not_cover_domain_siblings_or_subdomains(self):
        self.assertFalse(mp.is_allowed_sender(mk(addr="b@example.com"), ["a@example.com"]))
        self.assertFalse(mp.is_allowed_sender(mk(addr="a@sub.example.com"), ["a@example.com"]))
        self.assertFalse(mp.is_allowed_sender(mk(addr="aa@example.com"), ["a@example.com"]))
        self.assertFalse(mp.is_allowed_sender(mk(addr="a@example.com"), ["aa@example.com"]))
        self.assertFalse(mp.is_allowed_sender(mk(addr="xa@example.com"), ["a@example.com"]))

    def test_domain_entry_matches_domain_and_subdomains(self):
        for addr in ("a@example.com", "b@news.example.com", "c@deep.er.sub.example.com"):
            with self.subTest(addr=addr):
                self.assertTrue(mp.is_allowed_sender(mk(addr=addr), ["example.com"]))

    def test_domain_entry_case_insensitive(self):
        self.assertTrue(mp.is_allowed_sender(mk(addr="a@news.example.com"), ["EXAMPLE.com"]))
        self.assertTrue(mp.is_allowed_sender(mk(addr="a@example.com"), ["Example.Com"]))

    def test_lookalike_domains_do_not_match(self):
        for addr in ("a@notexample.com", "a@example.com.evil.org", "a@evilexample.com",
                     "a@example.org", "a@example.co", "a@xexample.com", "a@example.community",
                     "a@example-com.org", "a@com", "a@exampleXcom"):
            with self.subTest(addr=addr):
                self.assertFalse(mp.is_allowed_sender(mk(addr=addr), ["example.com"]))

    def test_subdomain_entry_does_not_match_parent(self):
        self.assertFalse(mp.is_allowed_sender(mk(addr="a@example.com"), ["news.example.com"]))
        self.assertTrue(mp.is_allowed_sender(mk(addr="a@x.news.example.com"), ["news.example.com"]))

    def test_unknown_sender_is_not_allowed(self):
        m = mk(addr="")
        self.assertFalse(mp.is_allowed_sender(m, ["example.com", "a@example.com"]))

    def test_display_name_tricks_end_to_end(self):
        m = parse("From: \"admin@example.com\" <attacker@evil.example.org>")
        self.assertFalse(mp.is_allowed_sender(m, ["example.com"]))
        self.assertFalse(mp.is_allowed_sender(m, ["admin@example.com"]))
        m = parse("From: =?utf-8?Q?x?= <Mixed.Case@Example.COM>")
        self.assertTrue(mp.is_allowed_sender(m, ["mixed.case@example.com"]))
        self.assertTrue(mp.is_allowed_sender(m, ["EXAMPLE.COM"]))

    def test_returns_bool(self):
        self.assertIs(mp.is_allowed_sender(mk(addr="a@example.com"), ["example.com"]), True)
        self.assertIs(mp.is_allowed_sender(mk(addr="a@example.com"), ["example.org"]), False)


# --------------------------------------------------------------------------- is_protected
class ProtectedTests(unittest.TestCase):
    def test_plain_message_is_not_protected(self):
        rules = Rules()
        self.assertFalse(mp.is_protected(mk(flags=["\\Seen"], labels=["Newsletters"]), rules))
        self.assertFalse(mp.is_protected(mk(), rules))

    def test_starred(self):
        self.assertTrue(mp.is_protected(mk(flags=["\\Flagged"]), Rules()))
        self.assertTrue(mp.is_protected(mk(flags=["\\Seen", "\\Flagged"]), Rules()))

    def test_important_label_forms(self):
        self.assertTrue(mp.is_protected(mk(labels=["\\Important"]), Rules()))
        self.assertTrue(mp.is_protected(mk(labels=["Important"]), Rules()))
        self.assertTrue(mp.is_protected(mk(labels=["Work", "\\Important"]), Rules()))

    def test_important_is_exact_not_substring(self):
        self.assertFalse(mp.is_protected(mk(labels=["Unimportant"]), Rules()))
        self.assertFalse(mp.is_protected(mk(labels=["ImportantStuffNot"]), Rules()))

    def test_protected_labels_case_insensitive(self):
        rules = Rules(protected_labels=["Work"])
        self.assertTrue(mp.is_protected(mk(labels=["Work"]), rules))
        self.assertTrue(mp.is_protected(mk(labels=["work"]), rules))
        self.assertTrue(mp.is_protected(mk(labels=["WORK"]), rules))
        rules = Rules(protected_labels=["TAXES"])
        self.assertTrue(mp.is_protected(mk(labels=["taxes"]), rules))

    def test_protected_labels_ignore_leading_backslash_on_message_label(self):
        rules = Rules(protected_labels=["Starred"])
        self.assertTrue(mp.is_protected(mk(labels=["\\Starred"]), rules))
        self.assertTrue(mp.is_protected(mk(labels=["Starred"]), rules))

    def test_protected_labels_are_not_substring_matches(self):
        rules = Rules(protected_labels=["Work"])
        self.assertFalse(mp.is_protected(mk(labels=["Homework"]), rules))
        self.assertFalse(mp.is_protected(mk(labels=["Workshop"]), rules))
        self.assertFalse(mp.is_protected(mk(labels=["Other"]), rules))

    def test_label_not_in_protected_list(self):
        rules = Rules(protected_labels=["Work"])
        self.assertFalse(mp.is_protected(mk(labels=["Newsletters", "Bot/Receipts"]), rules))

    def test_allowlisted_sender_is_protected(self):
        rules = Rules(allow_senders=["example.org", "vip@example.com"])
        self.assertTrue(mp.is_protected(mk(addr="vip@example.com"), rules))
        self.assertTrue(mp.is_protected(mk(addr="x@mail.example.org"), rules))
        self.assertFalse(mp.is_protected(mk(addr="x@notexample.org"), rules))
        self.assertFalse(mp.is_protected(mk(addr="other@example.com"), rules))

    def test_protection_overrides_everything_else(self):
        rules = Rules()
        m = mk(flags=["\\Flagged"], unsub="<mailto:u@example.com>", promo=True, date=days_ago(500))
        self.assertTrue(mp.is_protected(m, rules))

    def test_returns_bool(self):
        self.assertIs(mp.is_protected(mk(flags=["\\Flagged"]), Rules()), True)
        self.assertIs(mp.is_protected(mk(), Rules()), False)


# --------------------------------------------------------------------------- plan_labels
class PlanLabelsTests(unittest.TestCase):
    def plan(self, msgs, **rules):
        return mp.plan_labels(msgs, Rules(**rules))

    def labels(self, actions):
        return {a.uid: a.label for a in actions}

    def test_empty(self):
        self.assertEqual(self.plan([]), [])

    def test_builtin_newsletter(self):
        out = self.plan([mk(uid=5, unsub="<mailto:u@example.com>", folder="Box")])
        self.assertEqual(len(out), 1)
        self.assertIsInstance(out[0], LabelAction)
        self.assertEqual((out[0].uid, out[0].folder, out[0].label), (5, "Box", "Bot/Newsletters"))

    def test_builtin_receipts_keywords_case_insensitive(self):
        subjects = ["Your RECEIPT from Shop", "Invoice #1234", "INVOICE", "Your Order has shipped",
                    "Order Confirmation 55", "order confirmation", "Thanks - your order", "Receipts",
                    "Re: your orders"]
        for i, subject in enumerate(subjects, start=1):
            with self.subTest(subject=subject):
                out = self.plan([mk(uid=i, subject=subject)])
                self.assertEqual(self.labels(out), {i: "Bot/Receipts"})

    def test_no_label_when_nothing_matches(self):
        msgs = [mk(uid=1, subject="Lunch tomorrow?"), mk(uid=2, subject="Order status"),
                mk(uid=3, subject=""), mk(uid=4, subject="Recipe ideas")]
        self.assertEqual(self.plan(msgs), [])

    def test_newsletter_beats_receipts(self):
        out = self.plan([mk(uid=1, subject="Your receipt", unsub="<mailto:u@example.com>")])
        self.assertEqual(self.labels(out), {1: "Bot/Newsletters"})

    def test_prefix_is_used(self):
        out = self.plan([mk(uid=1, unsub="<x>"), mk(uid=2, subject="invoice")], label_prefix="My Stuff")
        self.assertEqual(self.labels(out), {1: "My Stuff/Newsletters", 2: "My Stuff/Receipts"})

    def test_custom_rules_use_prefix(self):
        out = self.plan([mk(uid=1, addr="a@example.org")],
                        label_prefix="Zed", label_rules=[{"label": "Work", "from_domain": "example.org"}])
        self.assertEqual(self.labels(out), {1: "Zed/Work"})

    def test_rule_from_domain_matches_domain_and_subdomain(self):
        rules = [{"label": "Work", "from_domain": "example.org"}]
        msgs = [mk(uid=1, addr="a@example.org"), mk(uid=2, addr="a@mail.example.org"),
                mk(uid=3, addr="a@notexample.org"), mk(uid=4, addr="a@example.org.evil.example.com"),
                mk(uid=5, addr="a@example.com")]
        self.assertEqual(self.labels(self.plan(msgs, label_rules=rules)), {1: "Bot/Work", 2: "Bot/Work"})

    def test_rule_from_exact_address(self):
        rules = [{"label": "Boss", "from": "boss@example.com"}]
        msgs = [mk(uid=1, addr="boss@example.com"), mk(uid=2, addr="notboss@example.com"),
                mk(uid=3, addr="boss@mail.example.com"), mk(uid=4, addr="boss@example.com.evil.example.org")]
        self.assertEqual(self.labels(self.plan(msgs, label_rules=rules)), {1: "Bot/Boss"})

    def test_rule_subject_contains_case_insensitive_substring(self):
        rules = [{"label": "Trips", "subject_contains": "Flight"}]
        msgs = [mk(uid=1, subject="my FLIGHT details"), mk(uid=2, subject="flights"),
                mk(uid=3, subject="Fli ght"), mk(uid=4, subject="")]
        self.assertEqual(self.labels(self.plan(msgs, label_rules=rules)), {1: "Bot/Trips", 2: "Bot/Trips"})

    def test_rule_has_list_unsubscribe(self):
        rules = [{"label": "Subs", "has_list_unsubscribe": True}]
        msgs = [mk(uid=1, unsub="<mailto:u@example.com>"), mk(uid=2, unsub=None)]
        self.assertEqual(self.labels(self.plan(msgs, label_rules=rules)), {1: "Bot/Subs"})

    def test_first_matching_rule_wins(self):
        rules = [{"label": "First", "from_domain": "example.org"},
                 {"label": "Second", "from_domain": "example.org"}]
        self.assertEqual(self.labels(self.plan([mk(uid=1, addr="a@example.org")], label_rules=rules)),
                         {1: "Bot/First"})

    def test_later_rule_used_when_earlier_does_not_match(self):
        rules = [{"label": "A", "from_domain": "example.net"},
                 {"label": "B", "subject_contains": "hello"}]
        self.assertEqual(self.labels(self.plan([mk(uid=1, subject="Hello there")], label_rules=rules)),
                         {1: "Bot/B"})

    def test_rules_take_priority_over_builtins(self):
        rules = [{"label": "Work", "subject_contains": "invoice"}]
        out = self.plan([mk(uid=1, subject="Invoice 9"), mk(uid=2, subject="Receipt")], label_rules=rules)
        self.assertEqual(self.labels(out), {1: "Bot/Work", 2: "Bot/Receipts"})

    def test_rule_has_list_unsubscribe_beats_builtin_newsletters(self):
        rules = [{"label": "Subs", "has_list_unsubscribe": True}]
        out = self.plan([mk(uid=1, unsub="<mailto:u@example.com>")], label_rules=rules)
        self.assertEqual(self.labels(out), {1: "Bot/Subs"})

    def test_builtins_apply_when_no_rule_matches(self):
        rules = [{"label": "Work", "from_domain": "example.net"}]
        out = self.plan([mk(uid=1, unsub="<x>", addr="a@example.org")], label_rules=rules)
        self.assertEqual(self.labels(out), {1: "Bot/Newsletters"})

    def test_already_labelled_is_skipped(self):
        msgs = [mk(uid=1, unsub="<x>", labels=["Bot/Newsletters"]),
                mk(uid=2, unsub="<x>", labels=["Bot/Receipts"]),
                mk(uid=3, unsub="<x>", labels=["Newsletters"]),
                mk(uid=4, unsub="<x>")]
        self.assertEqual(set(self.labels(self.plan(msgs))), {2, 3, 4})

    def test_already_labelled_by_rule_is_not_relabelled_by_builtin(self):
        rules = [{"label": "Work", "from_domain": "example.org"}]
        m = mk(uid=1, addr="a@example.org", unsub="<x>", labels=["Bot/Work"])
        self.assertEqual(self.plan([m], label_rules=rules), [])

    def test_newest_first(self):
        msgs = [mk(uid=1, unsub="<x>", date=days_ago(30)), mk(uid=2, unsub="<x>", date=days_ago(1)),
                mk(uid=3, unsub="<x>", date=days_ago(10)), mk(uid=4, unsub="<x>", date=days_ago(100))]
        self.assertEqual([a.uid for a in self.plan(msgs)], [2, 3, 1, 4])

    def test_newest_first_compares_instants_across_offsets(self):
        a = mk(uid=1, unsub="<x>", date=datetime(2024, 1, 1, 10, 0, tzinfo=UTC))
        b = mk(uid=2, unsub="<x>", date=datetime(2024, 1, 1, 11, 0, tzinfo=timezone(timedelta(hours=2))))
        self.assertEqual([x.uid for x in self.plan([b, a])], [1, 2])

    def test_undated_messages_do_not_crash_sorting_and_are_kept(self):
        msgs = [mk(uid=1, unsub="<x>", date=None), mk(uid=2, unsub="<x>", date=days_ago(3)),
                mk(uid=3, unsub="<x>", date=None), mk(uid=4, unsub="<x>", date=days_ago(2))]
        out = self.plan(msgs)
        self.assertEqual({a.uid for a in out}, {1, 2, 3, 4})
        dated = [a.uid for a in out if a.uid in (2, 4)]
        self.assertEqual(dated, [4, 2])

    def test_cap(self):
        msgs = [mk(uid=i, unsub="<x>", date=days_ago(i)) for i in range(1, 8)]
        out = self.plan(msgs, max_per_run=3)
        self.assertEqual([a.uid for a in out], [1, 2, 3])
        self.assertEqual(len(self.plan(msgs, max_per_run=100)), 7)
        self.assertEqual(len(self.plan(msgs, max_per_run=7)), 7)
        self.assertEqual(len(self.plan(msgs, max_per_run=1)), 1)

    def test_already_labelled_do_not_use_up_the_cap(self):
        msgs = [mk(uid=1, unsub="<x>", date=days_ago(1), labels=["Bot/Newsletters"]),
                mk(uid=2, unsub="<x>", date=days_ago(2)),
                mk(uid=3, unsub="<x>", date=days_ago(3))]
        self.assertEqual([a.uid for a in self.plan(msgs, max_per_run=1)], [2])

    def test_each_message_at_most_once_and_input_unchanged(self):
        rules = [{"label": "A", "subject_contains": "invoice"}, {"label": "B", "has_list_unsubscribe": True}]
        msgs = [mk(uid=i, subject="invoice", unsub="<x>", date=days_ago(i)) for i in (3, 1, 2)]
        before = list(msgs)
        out = self.plan(msgs, label_rules=rules)
        self.assertEqual(sorted(a.uid for a in out), [1, 2, 3])
        self.assertEqual(msgs, before)

    def test_accepts_tuple_input(self):
        out = mp.plan_labels((mk(uid=1, unsub="<x>"),), Rules())
        self.assertEqual(len(out), 1)


# --------------------------------------------------------------------------- plan_trash
class PlanTrashTests(unittest.TestCase):
    def plan(self, msgs, now=NOW, **rules):
        return mp.plan_trash(msgs, Rules(**rules), now)

    def test_empty(self):
        self.assertEqual(self.plan([]), ([], 0))

    def test_return_shape(self):
        actions, total = self.plan([mk(uid=1, unsub="<x>", date=days_ago(200))])
        self.assertIsInstance(actions, list)
        self.assertIsInstance(total, int)
        self.assertIsInstance(actions[0], TrashAction)

    def test_old_newsletter_and_promotion_are_eligible_with_reason(self):
        msgs = [mk(uid=1, unsub="<mailto:u@example.com>", date=days_ago(200)),
                mk(uid=2, promo=True, date=days_ago(200))]
        actions, total = self.plan(msgs)
        self.assertEqual(total, 2)
        self.assertEqual({a.uid: a.reason for a in actions}, {1: "newsletter", 2: "promotion"})

    def test_promotion_wins_over_newsletter(self):
        actions, total = self.plan([mk(uid=1, promo=True, unsub="<x>", date=days_ago(200))])
        self.assertEqual((len(actions), total), (1, 1))
        self.assertEqual(actions[0].reason, "promotion")

    def test_action_fields_copied_from_message(self):
        m = mk(uid=9, addr="shop@example.com", subject="Big sale", unsub="<x>", date=days_ago(200),
               msgid="<id9@example.com>", folder="INBOX")
        a = self.plan([m])[0][0]
        self.assertEqual((a.uid, a.folder, a.from_addr, a.subject, a.message_id),
                         (9, "INBOX", "shop@example.com", "Big sale", "<id9@example.com>"))

    def test_ordinary_old_mail_is_never_eligible(self):
        msgs = [mk(uid=1, subject="Hi, lunch?", date=days_ago(900)),
                mk(uid=2, subject="Your receipt", date=days_ago(900)),
                mk(uid=3, subject="Invoice 1", date=days_ago(900), flags=["\\Seen"])]
        self.assertEqual(self.plan(msgs), ([], 0))

    def test_too_new_is_excluded(self):
        msgs = [mk(uid=1, unsub="<x>", date=days_ago(60)), mk(uid=2, promo=True, date=days_ago(1)),
                mk(uid=3, unsub="<x>", date=NOW), mk(uid=4, unsub="<x>", date=NOW + timedelta(days=400))]
        self.assertEqual(self.plan(msgs), ([], 0))

    def test_older_than_days_setting_is_respected(self):
        m = mk(uid=1, unsub="<x>", date=days_ago(40))
        self.assertEqual(self.plan([m], older_than_days=90)[1], 0)
        self.assertEqual(self.plan([m], older_than_days=10)[1], 1)
        self.assertEqual(self.plan([m], older_than_days=1)[1], 1)
        self.assertEqual(self.plan([m], older_than_days=3650)[1], 0)

    def test_now_parameter_is_respected(self):
        m = mk(uid=1, unsub="<x>", date=datetime(2024, 1, 1, tzinfo=UTC))
        self.assertEqual(self.plan([m], now=datetime(2024, 2, 1, tzinfo=UTC))[1], 0)
        self.assertEqual(self.plan([m], now=datetime(2024, 8, 1, tzinfo=UTC))[1], 1)

    def test_default_now_is_current_utc(self):
        real_now = datetime.now(UTC)
        msgs = [mk(uid=1, unsub="<x>", date=real_now - timedelta(days=400)),
                mk(uid=2, unsub="<x>", date=real_now - timedelta(days=1)),
                mk(uid=3, unsub="<x>", date=real_now + timedelta(days=5))]
        actions, total = mp.plan_trash(msgs, Rules())
        self.assertEqual([a.uid for a in actions], [1])
        self.assertEqual(total, 1)

    def test_undated_is_never_eligible(self):
        msgs = [mk(uid=1, unsub="<x>", date=None), mk(uid=2, promo=True, date=None)]
        self.assertEqual(self.plan(msgs), ([], 0))

    def test_protected_never_eligible(self):
        old = days_ago(400)
        msgs = [
            mk(uid=1, unsub="<x>", date=old, flags=["\\Flagged"]),
            mk(uid=2, promo=True, date=old, labels=["\\Important"]),
            mk(uid=3, promo=True, date=old, labels=["Important"]),
            mk(uid=4, unsub="<x>", date=old, labels=["Taxes"]),
            mk(uid=5, unsub="<x>", date=old, labels=["taxes"]),
            mk(uid=6, unsub="<x>", date=old, addr="vip@example.com"),
            mk(uid=7, promo=True, date=old, addr="x@mail.example.org"),
            mk(uid=8, unsub="<x>", date=old, addr="x@example.net"),
        ]
        actions, total = self.plan(msgs, protected_labels=["Taxes"],
                                   allow_senders=["vip@example.com", "example.org"])
        self.assertEqual([a.uid for a in actions], [8])
        self.assertEqual(total, 1)

    def test_lookalike_domain_is_not_allowlisted(self):
        msgs = [mk(uid=1, unsub="<x>", date=days_ago(400), addr="a@notexample.org"),
                mk(uid=2, unsub="<x>", date=days_ago(400), addr="a@example.org.evil.example.net")]
        actions, total = self.plan(msgs, allow_senders=["example.org"])
        self.assertEqual({a.uid for a in actions}, {1, 2})
        self.assertEqual(total, 2)

    def test_read_mail_is_still_eligible(self):
        m = mk(uid=1, unsub="<x>", date=days_ago(400), flags=["\\Seen"])
        self.assertEqual(self.plan([m])[1], 1)

    def test_oldest_first(self):
        msgs = [mk(uid=1, unsub="<x>", date=days_ago(120)), mk(uid=2, unsub="<x>", date=days_ago(400)),
                mk(uid=3, promo=True, date=days_ago(200)), mk(uid=4, promo=True, date=days_ago(950))]
        actions, _ = self.plan(msgs)
        self.assertEqual([a.uid for a in actions], [4, 2, 3, 1])

    def test_oldest_first_compares_instants_across_offsets(self):
        a = mk(uid=1, unsub="<x>", date=datetime(2023, 1, 1, 10, 0, tzinfo=UTC))
        b = mk(uid=2, unsub="<x>", date=datetime(2023, 1, 1, 11, 0, tzinfo=timezone(timedelta(hours=2))))
        self.assertEqual([x.uid for x in self.plan([a, b])[0]], [2, 1])

    def test_cap_keeps_oldest_and_reports_full_total(self):
        msgs = [mk(uid=i, unsub="<x>", date=days_ago(100 + i)) for i in range(1, 11)]
        actions, total = self.plan(msgs, max_per_run=3)
        self.assertEqual([a.uid for a in actions], [10, 9, 8])
        self.assertEqual(total, 10)
        actions, total = self.plan(msgs, max_per_run=10)
        self.assertEqual((len(actions), total), (10, 10))
        actions, total = self.plan(msgs, max_per_run=500)
        self.assertEqual((len(actions), total), (10, 10))
        actions, total = self.plan(msgs, max_per_run=1)
        self.assertEqual(([a.uid for a in actions], total), ([10], 10))

    def test_total_excludes_ineligible(self):
        msgs = ([mk(uid=i, unsub="<x>", date=days_ago(200)) for i in range(1, 6)]
                + [mk(uid=10, unsub="<x>", date=days_ago(5)), mk(uid=11, unsub="<x>", date=None),
                   mk(uid=12, unsub="<x>", date=days_ago(300), flags=["\\Flagged"]),
                   mk(uid=13, subject="plain", date=days_ago(300))])
        actions, total = self.plan(msgs, max_per_run=2)
        self.assertEqual((len(actions), total), (2, 5))

    def test_input_not_mutated(self):
        msgs = [mk(uid=i, unsub="<x>", date=days_ago(200 - i)) for i in range(1, 6)]
        before = list(msgs)
        self.plan(msgs)
        self.assertEqual(msgs, before)

    def test_end_to_end_with_parsed_headers(self):
        m = parse("From: Deals <deals@Shop.Example.com>", "Subject: =?utf-8?Q?50%25_off?=",
                  "Date: Tue, 02 Jan 2024 08:00:00 +0200", "List-Unsubscribe: <https://example.com/u/1>",
                  "Message-ID: <e2e@example.com>", uid=77)
        actions, total = self.plan([m])
        self.assertEqual(total, 1)
        self.assertEqual((actions[0].uid, actions[0].reason, actions[0].from_addr),
                         (77, "newsletter", "deals@shop.example.com"))
        self.assertIn("e2e@example.com", actions[0].message_id)


# --------------------------------------------------------------------------- build_report
class BuildReportTests(unittest.TestCase):
    def report(self, msgs, now=NOW, **rules):
        return mp.build_report(msgs, Rules(**rules), now)

    def test_empty(self):
        r = self.report([])
        self.assertIsInstance(r, Report)
        self.assertEqual(r.total_scanned, 0)
        self.assertEqual(r.top_senders, [])
        self.assertEqual(r.big_attachments, [])
        self.assertEqual(r.never_read_senders, [])
        self.assertEqual((r.would_label, r.would_trash), (0, 0))

    def test_total_and_top_senders_sorted_by_count(self):
        msgs = ([mk(uid=i, addr="a@example.com") for i in range(1, 6)]
                + [mk(uid=i, addr="b@example.com") for i in range(10, 13)]
                + [mk(uid=20, addr="c@example.org")])
        r = self.report(msgs)
        self.assertEqual(r.total_scanned, 9)
        self.assertEqual(r.top_senders, [("a@example.com", 5), ("b@example.com", 3), ("c@example.org", 1)])

    def test_top_senders_capped_at_25(self):
        msgs = []
        uid = 0
        for n in range(1, 31):
            for _ in range(n):
                uid += 1
                msgs.append(mk(uid=uid, addr="s%02d@example.com" % n))
        r = self.report(msgs)
        self.assertEqual(len(r.top_senders), 25)
        self.assertEqual(r.top_senders[0], ("s30@example.com", 30))
        self.assertEqual(r.top_senders[-1], ("s06@example.com", 6))
        counts = [c for _, c in r.top_senders]
        self.assertEqual(counts, sorted(counts, reverse=True))

    def test_big_attachment_threshold_is_mebibytes(self):
        msgs = [mk(uid=1, size=5 * MIB, subject="exact"), mk(uid=2, size=5 * MIB - 1, subject="just under"),
                mk(uid=3, size=5_100_000, subject="decimal MB trap"), mk(uid=4, size=6 * MIB, subject="over"),
                mk(uid=5, size=100, subject="tiny")]
        r = self.report(msgs, big_attachment_mb=5)
        self.assertEqual([(s, n) for _, s, n in r.big_attachments], [("over", 6 * MIB), ("exact", 5 * MIB)])

    def test_big_attachment_threshold_follows_setting(self):
        msgs = [mk(uid=1, size=MIB), mk(uid=2, size=MIB - 1), mk(uid=3, size=3 * MIB)]
        r = self.report(msgs, big_attachment_mb=1)
        self.assertEqual([n for _, _, n in r.big_attachments], [3 * MIB, MIB])
        r = self.report(msgs, big_attachment_mb=4)
        self.assertEqual(r.big_attachments, [])

    def test_big_attachment_tuple_shape_and_cap(self):
        msgs = [mk(uid=i, addr="big%d@example.com" % i, subject="subj %d" % i, size=5 * MIB + i)
                for i in range(1, 31)]
        r = self.report(msgs)
        self.assertEqual(len(r.big_attachments), 25)
        self.assertEqual(r.big_attachments[0], ("big30@example.com", "subj 30", 5 * MIB + 30))
        sizes = [n for _, _, n in r.big_attachments]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual(sizes[-1], 5 * MIB + 6)

    def test_never_read_senders_rules(self):
        msgs = []
        uid = 0

        def add(addr, n, flags=(), unsub=None):
            nonlocal uid
            for _ in range(n):
                uid += 1
                msgs.append(mk(uid=uid, addr=addr, flags=flags, unsub=unsub))

        add("three@example.com", 3)
        add("five@example.com", 5, unsub="<https://example.com/unsub/five>")
        add("two@example.com", 2)
        add("onesen@example.com", 1)
        add("mixed@example.com", 4)
        msgs.append(mk(uid=999, addr="mixed@example.com", flags=["\\Seen"]))
        add("allseen@example.com", 4, flags=["\\Seen"])
        add("flagged@example.com", 3, flags=["\\Flagged"])
        r = self.report(msgs)
        got = {a: (n, u) for a, n, u in r.never_read_senders}
        self.assertEqual(set(got), {"three@example.com", "five@example.com", "flagged@example.com"})
        self.assertEqual(got["three@example.com"], (3, None))
        self.assertEqual(got["five@example.com"], (5, "<https://example.com/unsub/five>"))
        self.assertEqual(r.never_read_senders[0][0], "five@example.com")

    def test_never_read_unsubscribe_from_any_message(self):
        msgs = [mk(uid=1, addr="n@example.com"), mk(uid=2, addr="n@example.com"),
                mk(uid=3, addr="n@example.com", unsub="<https://example.com/u/z>"),
                mk(uid=4, addr="n@example.com")]
        r = self.report(msgs)
        self.assertEqual(r.never_read_senders, [("n@example.com", 4, "<https://example.com/u/z>")])

    def test_never_read_sorted_desc_and_capped(self):
        msgs = []
        uid = 0
        for n in range(3, 33):
            for _ in range(n):
                uid += 1
                msgs.append(mk(uid=uid, addr="s%02d@example.com" % n))
        r = self.report(msgs)
        self.assertEqual(len(r.never_read_senders), 25)
        counts = [c for _, c, _ in r.never_read_senders]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(r.never_read_senders[0][:2], ("s32@example.com", 32))
        self.assertEqual(r.never_read_senders[-1][:2], ("s08@example.com", 8))

    def test_would_label_ignores_cap_and_skips_labelled(self):
        msgs = [mk(uid=i, unsub="<x>") for i in range(1, 6)]
        msgs.append(mk(uid=6, unsub="<x>", labels=["Bot/Newsletters"]))
        msgs.append(mk(uid=7, subject="nothing"))
        r = self.report(msgs, max_per_run=2)
        self.assertEqual(r.would_label, 5)
        self.assertEqual(len(mp.plan_labels(msgs, Rules(max_per_run=2))), 2)
        self.assertEqual(r.would_label, len(mp.plan_labels(msgs, Rules(max_per_run=1000))))

    def test_would_trash_is_total_before_cap(self):
        msgs = [mk(uid=i, unsub="<x>", date=days_ago(200 + i)) for i in range(1, 8)]
        msgs.append(mk(uid=20, unsub="<x>", date=days_ago(3)))
        msgs.append(mk(uid=21, unsub="<x>", date=days_ago(300), flags=["\\Flagged"]))
        r = self.report(msgs, max_per_run=2)
        self.assertEqual(r.would_trash, 7)
        self.assertEqual(r.would_trash, mp.plan_trash(msgs, Rules(max_per_run=2), NOW)[1])

    def test_now_is_used_for_would_trash(self):
        m = mk(uid=1, unsub="<x>", date=datetime(2024, 1, 1, tzinfo=UTC))
        self.assertEqual(mp.build_report([m], Rules(), datetime(2024, 1, 20, tzinfo=UTC)).would_trash, 0)
        self.assertEqual(mp.build_report([m], Rules(), datetime(2024, 9, 1, tzinfo=UTC)).would_trash, 1)

    def test_default_now_works(self):
        m = mk(uid=1, unsub="<x>", date=datetime.now(UTC) - timedelta(days=500))
        self.assertEqual(mp.build_report([m], Rules()).would_trash, 1)

    def test_report_contains_no_bodies_or_headers_dump(self):
        data = (b"From: a@example.com\r\nSubject: s\r\n\r\nTOP SECRET BODY TEXT\r\n")
        info = mp.parse_message_info(1, "INBOX", data, 5 * MIB, [], [])
        r = self.report([info])
        self.assertNotIn("SECRET", repr(r))
        self.assertNotIn("SECRET", mp.format_report(r))


# --------------------------------------------------------------------------- format_report
def full_report():
    return Report(
        total_scanned=4321,
        top_senders=[("news@example.com", 1234), ("shop@example.org", 77)],
        big_attachments=[("photos@example.com", "Holiday photos", 9 * MIB)],
        never_read_senders=[("promo@example.com", 55, "<https://example.com/unsub/promo>"),
                            ("quiet@example.org", 3, None)],
        would_label=321,
        would_trash=4567,
    )


class FormatReportTests(unittest.TestCase):
    def test_returns_text_with_expected_content(self):
        text = mp.format_report(full_report())
        self.assertIsInstance(text, str)
        for needle in ("news@example.com", "shop@example.org", "photos@example.com", "Holiday photos",
                       "promo@example.com", "quiet@example.org", "https://example.com/unsub/promo"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        for n in (4321, 1234, 77, 55, 321, 4567):
            with self.subTest(n=n):
                self.assertTrue(has_number(text, n), n)

    def test_empty_report(self):
        text = mp.format_report(Report(0, [], [], [], 0, 0))
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_huge_numbers(self):
        big = 10 ** 18
        r = Report(big, [("a@example.com", big)], [("b@example.com", "x", big)],
                   [("c@example.com", big, None)], big, big)
        self.assertIsInstance(mp.format_report(r), str)

    def test_never_raises_on_odd_content(self):
        weird = [
            Report(1, [("", 1)], [("", "", 0)], [("", 3, "")], 0, 0),
            Report(1, [("\u00fc\u2603@example.com", 2)], [("a@example.com", "\U0001f600 \u65e5\u672c\u8a9e", 1)],
                   [("a@example.com", 3, "<mailto:\u00fc@example.com>")], 1, 1),
            Report(1, [("a@example.com", 1)], [("a@example.com", "line1\r\nline2\nline3\t\x00\x1b[31m", 1)],
                   [], 0, 0),
            Report(1, [("a" * 300 + "@example.com", 1)], [("a@example.com", "w " * 2000, 1)],
                   [("a@example.com", 3, "<https://example.com/" + "x" * 500 + ">")], 0, 0),
            Report(-1, [("a@example.com", -5)], [("a@example.com", "s", -1)], [("a@example.com", 0, None)], -1, -1),
            Report(10, [("a@example.com", 1)] * 200, [("a@example.com", "s", 1)] * 200,
                   [("a@example.com", 3, None)] * 200, 1, 1),
        ]
        for i, r in enumerate(weird):
            with self.subTest(i=i):
                self.assertIsInstance(mp.format_report(r), str)

    def test_lines_wrapped_at_100_columns(self):
        subject = " ".join("segment%d" % i for i in range(300))
        r = Report(10, [("a@example.com", 4)], [("big@example.com", subject, 9 * MIB)],
                   [("a@example.com", 3, None)], 1, 1)
        text = mp.format_report(r)
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_normal_report_lines_within_100_columns(self):
        for line in mp.format_report(full_report()).splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_does_not_mutate_report_and_is_deterministic(self):
        r = full_report()
        before = copy.deepcopy(r)
        a = mp.format_report(r)
        b = mp.format_report(r)
        self.assertEqual(r, before)
        self.assertEqual(a, b)

    def test_never_prints_bodies_end_to_end(self):
        data = (b"From: Sender <s@example.com>\r\nSubject: Quarterly numbers\r\n"
                b"List-Unsubscribe: <https://example.com/u/q>\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
                b"\r\nTOP SECRET BODY: password is hunter2\r\n")
        msgs = [mp.parse_message_info(i, "INBOX", data, 8 * MIB, [], []) for i in range(1, 5)]
        text = mp.format_report(mp.build_report(msgs, Rules(), NOW))
        self.assertIn("s@example.com", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("hunter2", text)


if __name__ == "__main__":
    unittest.main()
