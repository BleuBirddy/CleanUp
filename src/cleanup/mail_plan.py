# SPDX-License-Identifier: GPL-3.0-or-later
"""Mail planning: parse headers, decide what to label or trash, and build the report.

Everything here is a pure function. It never talks to a mail server, so the same code
serves the dry run and the real run, and it can be tested without any mailbox.
"""
from __future__ import annotations

import re
import textwrap
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from email import errors, policy
from email.parser import HeaderParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from .models import (PRIMARY_CATEGORY, PRIMARY_MIN_AGE_DAYS, SENDER_DEFAULT_AGE_DAYS, SENDER_REASON,
                     TRASH_CATEGORIES, UPDATES_MIN_AGE_DAYS, LabelAction, MessageInfo, Report, Rules, TrashAction)

TOP_N = 25
MIN_NEVER_READ = 3
WIDTH = 100
MIB = 1024 * 1024

# Built-in labelling: used when no rule in rules.label_rules matched.
RECEIPT_WORDS = ("receipt", "invoice", "your order", "order confirmation")

# Gmail's Updates tab is where receipts, bills, bank and tax notices, shipping and booking confirmations and
# sign-in / security codes land, and Gmail's own sorting is not precise enough to trust. So an Updates message
# whose subject contains ANY of these words (case-insensitive, anywhere in the subject, so "order" also catches
# "reorder" and "code" also catches "decode") is never trashed. The list is deliberately broad: a few harmless
# Updates messages are kept too, which costs nothing, while trashing one document someone needs later would.
# It applies to the `updates` category only; the narrower RECEIPT_WORDS rule above applies to every category.
UPDATES_PROTECTED_WORDS = (
    "receipt", "invoice", "order", "statement", "bill", "payment", "paid", "confirmation", "confirm",
    "booking", "reservation", "ticket", "itinerary", "shipped", "shipping", "delivery", "delivered",
    "tracking", "security", "password", "verification", "verify", "sign-in", "sign in", "login", "code",
    "tax", "1099", "w-2", "policy", "renewal", "subscription", "appointment", "refund", "return", "account",
)

# Primary is where personal mail, bank alerts and order records live. When it is cleaned at all (bulk mail only,
# see plan_trash) a message is kept if its subject contains any word of UPDATES_PROTECTED_WORDS or any of these.
# They cover money, health, school, legal, housing and travel mail, which companies often send with an unsubscribe
# header too and which people need later. Matching is a case-insensitive substring test on purpose, so the list is
# very broad ("rent" also catches "current", "grade" catches "upgrade", "due" catches "residue"): keeping a
# harmless message costs nothing, trashing one document someone needs later does.
PRIMARY_EXTRA_PROTECTED_WORDS = (
    "transaction", "alert", "balance", "deposit", "charge", "fraud", "overdue", "due", "loan", "mortgage",
    "insurance", "claim", "benefits", "enrollment", "application", "admission", "scholarship", "interview",
    "school", "tuition", "grade", "transcript", "lease", "rent", "utility", "medical", "health", "doctor",
    "prescription", "pharmacy", "vaccine", "vaccination", "legal", "court", "ticket", "warranty", "travel",
    "flight", "hotel", "reservation", "visa", "passport",
)

# Large public mail providers. Having written to someone@gmail.com says nothing about other gmail.com senders, so
# for these only the exact address counts as "someone you have written to"; for any other domain the whole domain
# does (see Correspondents).
PUBLIC_MAIL_DOMAINS = frozenset({
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "aol.com", "proton.me", "protonmail.com",
})


def _utc(value: datetime) -> datetime:
    """Treat a naive time as UTC so naive and aware values can be compared."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_date(value: Any) -> Optional[datetime]:
    try:
        return _utc(parsedate_to_datetime(str(value)))
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _key(text: str) -> str:
    """Comparison form of any name: NFC, then casefold ("Straße" == "STRASSE", composed == decomposed é)."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _domain_key(domain: str) -> str:
    """Comparison form of a domain. Punycode labels ("xn--bcher-kva") are turned into their Unicode
    form first, so "xn--bcher-kva.example" and "bücher.example" are the same domain."""
    labels = []
    for label in domain.strip().strip(".").split("."):
        if label.lower().startswith("xn--"):
            try:
                label = label[4:].encode("ascii").decode("punycode")
            except (UnicodeError, ValueError):
                pass  # not valid punycode: compare it as written
        labels.append(label)
    return _key(".".join(labels))


def _addr_key(addr: str) -> str:
    local, _at, domain = addr.strip().rpartition("@")
    return _key(local) + "@" + _domain_key(domain)


# Characters that can never be part of a usable bare address. If one is left after parsing,
# the header was malformed (an unbalanced quote, a stray angle bracket).
_BAD_ADDRESS_CHARS = set('<>"()[]\\,;:') | set(" \t\r\n")


_ENCODED_WORD = re.compile(r"=\?[^?\s]+\?[bBqQ]\?[^?\s]*\?=")
_FOLD = re.compile(r"\r?\n(?=[ \t])")


def _scan_from(raw: str) -> Optional[str]:
    """The addr-spec of a raw From header value, found WITHOUT decoding anything, or None if the value does
    not have the plain shape `[phrase] <addr-spec>` (or a bare addr-spec).

    The phrase (display name) may hold quoted strings, RFC 2047 encoded words (also inside quotes, which RFC
    2047 forbids but real senders do), atoms and comments; none of it is read, so what an encoded word would
    decode to ('@', ',', quotes, angle brackets, any charset) cannot matter. Everything else is refused: an
    unterminated quote or comment, a second '<', a stray '>', a list separator outside a quoted string,
    anything after the closing '>'. The address itself is checked by the caller."""
    text = _FOLD.sub("", raw)
    if "\r" in text or "\n" in text:
        return None
    angle: Optional[str] = None
    outside: List[str] = []   # what is outside quotes, comments and the angle address (the phrase, or a bare address)
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        if char == '"':
            if angle is not None:
                return None
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                return None   # unterminated quote
            outside.append("\x00")   # a quoted string: opaque, and not a bare address
            i = j + 1
        elif char == "(":
            depth, j = 1, i + 1
            while j < n and depth:
                if text[j] == "\\":
                    j += 1
                elif text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                j += 1
            if depth:
                return None   # unterminated comment
            i = j
        elif char == "<":
            if angle is not None:
                return None
            end = text.find(">", i)
            if end < 0:
                return None
            angle = text[i + 1:end]
            if "<" in angle:
                return None
            i = end + 1
        elif char == ">" or char in ",;:":
            return None   # a stray '>', a list or a group
        elif char == "=" and text.startswith("=?", i) and _ENCODED_WORD.match(text, i):
            if angle is not None:
                return None
            outside.append("\x00")
            i = _ENCODED_WORD.match(text, i).end()   # type: ignore[union-attr]
        else:
            if angle is not None and not char.isspace():
                return None   # something after the closing '>'
            outside.append(char)
            i += 1
    if angle is not None:
        return angle.strip()
    bare = "".join(outside).strip()
    return bare if bare and "\x00" not in bare and not any(c.isspace() for c in bare) else None


def _check_addr(addr: str) -> Optional[str]:
    """A bare address in lower case, "" for none, None when it is not a single plain address."""
    addr = addr.strip().lower()
    if not addr:
        return ""
    local, at, domain = addr.partition("@")
    if not at or not local or not domain or "@" in domain or _BAD_ADDRESS_CHARS & set(addr):
        return None
    return addr


def _parse_address(header: Any, raw: Optional[str] = None) -> Optional[str]:
    """The lower-case bare address, "" when the header names no sender at all, and None when it
    does name one but it cannot be read reliably (unbalanced quote, several '@', several senders).
    Guessing there could put a message under the wrong sender, so the caller treats None as unknown.

    The address always comes from the addr-spec, never from the display name. The standard parser flags an
    encoded word inside a quoted display name (`"=?utf-8?B?...?=" <a@b.example>`, common in real mail) as a
    defect even though the address is fine. When there is a defect, the address is therefore read a second
    way from the raw header text (`_scan_from`, which ignores the display name) and accepted only if the
    standard parser found exactly one address and it is the same one."""
    addresses = getattr(header, "addresses", None)
    if addresses is None:
        return _check_addr(parseaddr(str(header))[1])
    if any(isinstance(d, errors.InvalidHeaderDefect) for d in getattr(header, "defects", ())):
        if raw is None or len(addresses) != 1:
            return None
        scanned = _check_addr(_scan_from(raw) or "")
        if not scanned or scanned != _check_addr(addresses[0].addr_spec):
            return None
        return scanned
    if not addresses:
        return ""
    if len(addresses) > 1:
        return None
    return _check_addr(addresses[0].addr_spec)


def parse_message_info(uid: int, folder: str, raw_headers: bytes, size: int,
                       flags: Iterable[str], labels: Iterable[str],
                       is_promotion: bool = False, *, uidvalidity: int = 0,
                       internal_date: Optional[datetime] = None,
                       protected_unknown: bool = False, category: str = "") -> MessageInfo:
    """Build a MessageInfo from raw header bytes. Bad or missing headers never raise.

    Headers are decoded as UTF-8 with replacement characters: a sender such as info@bücher.example
    must stay a real string (the standard parser would otherwise return lone surrogates that
    never match anything and crash on print). A From header that exists but cannot be read
    reliably gives an unknown sender ("") and marks the message protected_unknown, so it is
    never trashed on a guess.
    """
    text = (raw_headers or b"").decode("utf-8", "replace")
    try:
        msg = HeaderParser(policy=policy.default).parsestr(text)
    except Exception:  # a hostile or garbled message must not stop the whole scan
        msg = None

    def field(name: str) -> Any:
        if msg is None:
            return None
        try:
            return msg[name]
        except Exception:  # same reason: policy.default can raise on broken headers
            return None

    raw_from: Optional[str] = None   # the first From header exactly as it arrived (not decoded)
    if msg is not None:
        try:
            raw_from = next((str(value) for name, value in msg.raw_items() if name.lower() == "from"), None)
        except Exception:
            raw_from = None
    from_addr = ""
    header = field("From")
    if header is None and raw_from is not None:
        protected_unknown = True   # there is a From header but the parser could not even give it to us
    elif header is not None:
        try:
            parsed = _parse_address(header, raw_from)
        except Exception:
            parsed = None
        if parsed is None:
            protected_unknown = True
        else:
            from_addr = parsed

    subject = ""
    header = field("Subject")
    if header is not None:
        try:
            subject = str(header).strip()
        except Exception:
            subject = ""

    date_header = field("Date")
    date = _parse_date(date_header) if date_header is not None else None

    unsubscribe = None
    header = field("List-Unsubscribe")
    if header is not None:
        try:
            unsubscribe = str(header).strip() or None
        except Exception:
            unsubscribe = None

    message_id = ""
    header = field("Message-ID")
    if header is not None:
        try:
            message_id = str(header).strip()
        except Exception:
            message_id = ""

    return MessageInfo(
        uid=uid,
        folder=folder,
        from_addr=from_addr,
        from_domain=from_addr.rpartition("@")[2],
        subject=subject,
        date=date,
        list_unsubscribe=unsubscribe,
        size=size,
        flags=frozenset(str(f) for f in flags),
        labels=frozenset(str(label) for label in labels),
        message_id=message_id,
        is_promotion=is_promotion,
        uidvalidity=uidvalidity,
        internal_date=internal_date,
        protected_unknown=protected_unknown,
        category=category,
    )


class Correspondents:
    """The people the user has written to, from the To and Cc headers of the Sent folder.

    `addresses` holds every address (comparison form); `domains` holds every domain except those of the large
    public mail providers (PUBLIC_MAIL_DOMAINS). `knows(addr)` is True for an address that was written to, and for
    an address whose domain (or a parent domain: news.example.com when example.com was written to) is in `domains`.
    """

    def __init__(self, addresses: Iterable[str] = (), domains: Iterable[str] = ()) -> None:
        self.addresses: FrozenSet[str] = frozenset(addresses)
        self.domains: FrozenSet[str] = frozenset(domains)

    @classmethod
    def from_headers(cls, headers: Iterable[bytes]) -> "Correspondents":
        """Build the sets from raw header blocks (each one holding the To and Cc lines of one sent message).
        An unreadable header block is skipped; it never raises."""
        addresses = set()
        for raw in headers:
            for addr in _recipient_addresses(raw):
                addresses.add(_addr_key(addr))
        return cls.from_addresses(addresses)

    @classmethod
    def from_addresses(cls, addresses: Iterable[str]) -> "Correspondents":
        keys = {_addr_key(a) for a in addresses if a and "@" in a}
        domains = set()
        for key in keys:
            domain = key.rpartition("@")[2]
            if domain and domain not in PUBLIC_MAIL_DOMAINS:
                domains.add(domain)
        return cls(keys, domains)

    def knows(self, addr: str) -> bool:
        if not addr or "@" not in addr:
            return False
        if _addr_key(addr) in self.addresses:
            return True
        labels = _domain_key(addr.rpartition("@")[2]).split(".")
        return any(".".join(labels[i:]) in self.domains for i in range(len(labels)))

    def __len__(self) -> int:
        return len(self.addresses)


def _recipient_addresses(raw: bytes) -> List[str]:
    """Every address in the To and Cc headers of one raw header block (lower case), unreadable ones left out."""
    try:
        msg = HeaderParser().parsestr((raw or b"").decode("utf-8", "replace"))
        values = [str(v) for name in ("To", "Cc") for v in (msg.get_all(name) or [])]
        found = getaddresses(values)
    except Exception:  # a garbled header must not stop the whole Sent scan
        return []
    out = []
    for _name, addr in found:
        checked = _check_addr(addr)
        if checked:
            out.append(checked)
    return out


def _domain_matches(domain: str, wanted: str) -> bool:
    """True for the domain itself or any subdomain ("notexample.com" is not one).
    Both sides are normalised, punycode and Unicode forms included."""
    domain = _domain_key(domain)
    wanted = _domain_key(wanted)
    if not domain or not wanted:
        return False
    return domain == wanted or domain.endswith("." + wanted)


def is_allowed_sender(msg: MessageInfo, allow_senders: Sequence[str]) -> bool:
    addr = msg.from_addr
    if not addr:
        return False
    for entry in allow_senders:
        entry = entry.strip()
        if not entry:
            continue
        if "@" in entry:
            if _addr_key(addr) == _addr_key(entry):
                return True
        elif _domain_matches(msg.from_domain, entry):
            return True
    return False


def _label_key(label: str) -> str:
    """Gmail reports system labels with a backslash ("\\Important"); compare without it."""
    return _key(label.strip().lstrip("\\"))


# Flags that make a message off limits (casefolded). \Draft and \Deleted are somebody else's
# work in progress; the keywords are what other mail programs use for "important".
_PROTECTED_FLAGS = frozenset({"\\flagged", "\\draft", "\\deleted", "$important", "important"})


def is_protected_state(flags: Iterable[str], labels: Iterable[str], rules: Rules,
                       for_trash: bool = False, ignore_gmail_important: bool = False) -> bool:
    """The part of is_protected that depends only on flags and labels, so the mail layer can
    run it again on freshly fetched values just before it changes a message.

    Protected: starred, draft, deleted, an "important" keyword, a Thunderbird tag ($label1...),
    the Gmail label Important, or any label in rules.protected_labels. With for_trash, any
    Gmail user label also protects: a label NOT starting with a backslash (those are system
    labels) and NOT under "<label_prefix>/" (the labels this tool made itself). Providers
    other than Gmail report no labels, so that last rule never applies there.

    `ignore_gmail_important` is for SENDER cleanup only (see is_sender_protected): the Gmail label Important does not
    protect then. Everything else, the `important` keywords of other mail programs included, still does."""
    flag_keys = {_key(f) for f in flags}
    if flag_keys & _PROTECTED_FLAGS or any(k.startswith("$label") for k in flag_keys):
        return True
    label_list = list(labels)
    keys = {_label_key(label) for label in label_list}
    if "important" in keys and not ignore_gmail_important:
        return True
    if keys & {_label_key(label) for label in rules.protected_labels}:
        return True
    if for_trash:
        own = _key(rules.label_prefix) + "/"
        for label in label_list:
            if not label.strip().startswith("\\") and not _key(label.strip()).startswith(own):
                return True
    return False


def is_protected(msg: MessageInfo, rules: Rules) -> bool:
    """Off limits for anything that moves the message. Unreadable flags or labels count as protected."""
    return (msg.protected_unknown or is_protected_state(msg.flags, msg.labels, rules)
            or is_allowed_sender(msg, rules.allow_senders))


def is_trash_protected(msg: MessageInfo, rules: Rules) -> bool:
    """is_protected plus the stricter Gmail user-label rule that only applies to trashing."""
    return (msg.protected_unknown or is_protected_state(msg.flags, msg.labels, rules, for_trash=True)
            or is_allowed_sender(msg, rules.allow_senders))


# ---------------------------------------------------------------- sender cleanup (`cleanup trash --sender`)
#
# SENDER MODE IS DELIBERATELY DIFFERENT FROM EVERY OTHER CLEANUP. The user NAMES the senders (an address, or a
# domain with its subdomains), after reviewing a preview, and asks for mail older than 2 years (at least half a
# year) to go to Trash from them EVEN WHEN GMAIL MARKED IT IMPORTANT. Gmail marks most automated mail from banks,
# shops and shippers Important, so without that choice the mode would do nothing. Therefore, in sender mode ONLY:
#   * the Gmail Important protection is NOT applied,
#   * the receipt-subject rule (receipt, invoice, your order, order confirmation) is NOT applied,
#   * the Updates / Primary subject word lists are NOT applied.
# Still applied, with no exception: starred, \Draft/\Deleted, any Gmail label the user made (or listed in
# protected_labels), the `important` KEYWORDS of other mail programs, allow_senders, an unreadable From header,
# and anyone the user has written to (the Sent folder; if it cannot be read nothing is planned).
# The age is a safeguard (SENDER_DEFAULT_AGE_DAYS, never below SENDER_MIN_AGE_DAYS); the From address is matched
# locally every time, never taken from the server's search alone.

def match_sender_entry(addr: str, entries: Sequence[str]) -> Optional[str]:
    """The entry of `entries` that the address matches, or None. An entry with "@" is an exact address (case
    insensitive); any other entry is a domain, matched by the address's own domain and by its subdomains
    ("shop.example.com" matches example.com, "notexample.com" does not). When several match the exact address wins,
    then the longest domain, so the answer does not depend on the order of the entries."""
    if not addr or "@" not in addr:
        return None
    domain = addr.rpartition("@")[2]
    best: Optional[str] = None
    best_rank = (-1, -1)
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        if "@" in entry:
            rank, hit = (2, 0), _addr_key(addr) == _addr_key(entry)
        else:
            rank, hit = (1, len(entry)), _domain_matches(domain, entry)
        if hit and rank > best_rank:
            best, best_rank = entry, rank
    return best


def is_sender_protected(msg: MessageInfo, rules: Rules) -> bool:
    """Off limits in SENDER mode: is_trash_protected WITHOUT the Gmail Important label (see the comment above)."""
    return (msg.protected_unknown
            or is_protected_state(msg.flags, msg.labels, rules, for_trash=True, ignore_gmail_important=True)
            or is_allowed_sender(msg, rules.allow_senders))


def is_marked_important(msg: MessageInfo) -> bool:
    """True when Gmail's Important label is on the message (what the sender preview table counts)."""
    return any(_label_key(label) == "important" for label in msg.labels)


def sender_age_days(rules: Rules, explicit: Optional[int] = None) -> int:
    """The minimum age of a sender run: the explicit `--older-than` if there is one (the caller has checked it is
    at least SENDER_MIN_AGE_DAYS), else max(older_than_days, SENDER_DEFAULT_AGE_DAYS): a rules file can lengthen
    the default but never shorten it."""
    return explicit if explicit is not None else max(rules.older_than_days, SENDER_DEFAULT_AGE_DAYS)


def plan_sender_trash(msgs: Sequence[MessageInfo], rules: Rules, entries: Sequence[str], age_days: int,
                      now: Optional[datetime] = None,
                      correspondents: Optional[Correspondents] = None) -> Tuple[List[TrashAction], int]:
    """SENDER mode: (actions oldest first, capped at max_per_run; how many were eligible before the cap).

    Eligible: the From address matches one of `entries` (checked here, whatever the server's search returned), the
    message is older than `age_days` by its effective date (later of Date and INTERNALDATE; neither known: not
    eligible; strict), it is not is_sender_protected, and the sender is not someone the user has written to
    (`correspondents`; None = the Sent folder was not read: nothing is planned). The Gmail Important label, the
    receipt-subject rule and the subject word lists do NOT apply: read the comment above. Reason "sender"."""
    now = _utc(now) if now is not None else datetime.now(timezone.utc)
    limit = timedelta(days=age_days)
    eligible = []
    for msg in msgs:
        if correspondents is None or not msg.from_addr:
            continue
        entry = match_sender_entry(msg.from_addr, entries)
        when = _effective_date(msg)
        if entry is None or when is None or now - when <= limit:
            continue
        if is_sender_protected(msg, rules) or correspondents.knows(msg.from_addr):
            continue
        eligible.append((msg, entry))
    eligible.sort(key=lambda item: (_effective_date(item[0]), item[0].uid))
    actions = [
        TrashAction(uid=msg.uid, folder=msg.folder, from_addr=msg.from_addr, subject=msg.subject,
                    reason=SENDER_REASON, message_id=msg.message_id, uidvalidity=msg.uidvalidity, sender=entry)
        for msg, entry in eligible[:rules.max_per_run]
    ]
    return actions, len(eligible)


def sender_table(actions: Sequence[TrashAction], msgs: Sequence[MessageInfo]) -> List[Tuple[str, int, int]]:
    """(sender address, messages, how many of those carry Gmail's Important label) for each sender among `actions`,
    most messages first, then by address. `msgs` are the scanned messages the actions were planned from."""
    by_uid = {(m.folder, m.uid): m for m in msgs}
    counts: Dict[str, List[int]] = {}
    for action in actions:
        msg = by_uid.get((action.folder, action.uid))
        row = counts.setdefault(action.from_addr, [0, 0])
        row[0] += 1
        if msg is not None and is_marked_important(msg):
            row[1] += 1
    return sorted(((addr, n, imp) for addr, (n, imp) in counts.items()), key=lambda r: (-r[1], r[0]))


def _rule_matches(rule: Dict[str, Any], msg: MessageInfo) -> bool:
    """A rule matches when every condition it names holds; a rule with none matches nothing."""
    tested = False
    if "from_domain" in rule:
        tested = True
        if not _domain_matches(msg.from_domain, str(rule["from_domain"])):
            return False
    if "from" in rule:
        tested = True
        if not msg.from_addr or _addr_key(msg.from_addr) != _addr_key(str(rule["from"])):
            return False
    if "subject_contains" in rule:
        tested = True
        needle = _key(str(rule["subject_contains"]))
        if not needle or needle not in _key(msg.subject):
            return False
    if rule.get("has_list_unsubscribe"):
        tested = True
        if msg.list_unsubscribe is None:
            return False
    return tested


def _is_receipt(msg: MessageInfo) -> bool:
    subject = _key(msg.subject)
    return any(word in subject for word in RECEIPT_WORDS)


def _label_name(msg: MessageInfo, rules: Rules) -> Optional[str]:
    for rule in rules.label_rules:
        if _rule_matches(rule, msg):
            return str(rule["label"])
    if msg.list_unsubscribe is not None:
        return "Newsletters"
    if _is_receipt(msg):
        return "Receipts"
    return None


def _newest_first_key(msg: MessageInfo) -> Tuple[datetime, int]:
    # Messages with no date sort as the oldest.
    return (_utc(msg.date) if msg.date else datetime.min.replace(tzinfo=timezone.utc), msg.uid)


def _label_candidates(msgs: Sequence[MessageInfo], rules: Rules,
                      move_mode: bool = False) -> List[LabelAction]:
    """Every message that should get a label, newest first, with no cap applied."""
    actions = []
    for msg in sorted(msgs, key=_newest_first_key, reverse=True):
        if move_mode and is_protected(msg, rules):
            continue
        name = _label_name(msg, rules)
        if name is None:
            continue
        label = f"{rules.label_prefix}/{name}"
        if _key(label) in {_key(existing.strip()) for existing in msg.labels}:
            continue
        actions.append(LabelAction(uid=msg.uid, folder=msg.folder, label=label,
                                   from_addr=msg.from_addr, subject=msg.subject,
                                   uidvalidity=msg.uidvalidity))
    return actions


def plan_labels(msgs: Sequence[MessageInfo], rules: Rules, move_mode: bool = False) -> List[LabelAction]:
    """Labels to add, newest first, capped at rules.max_per_run.

    On Gmail a label is only a label, so even starred mail may get one. On other providers the
    "label" is a folder and labelling MOVES the message: pass move_mode=True there and protected
    messages (starred, important, allowlisted, unreadable flags...) are left out. The mail layer
    checks again at apply time either way."""
    return _label_candidates(msgs, rules, move_mode)[:rules.max_per_run]


def _effective_date(msg: MessageInfo) -> Optional[datetime]:
    """The LATER of the Date header and the server's arrival time. A sender controls the Date
    header, so an old date on fresh mail must not make it look old; INTERNALDATE alone could be
    wrong after a mailbox import, so neither is trusted alone. None if neither is known."""
    known = [_utc(d) for d in (msg.date, msg.internal_date) if d is not None]
    return max(known) if known else None


def category_age_days(rules: Rules, category: str) -> int:
    """The minimum age in days for a Gmail category: its `category_age_days` entry if there is one, else
    max(older_than_days, 365) for updates (receipts and bills live there) and primary (personal mail), and
    older_than_days for the others."""
    explicit = rules.category_age_days.get(category)
    if explicit is not None:
        return explicit
    if category == "updates":
        return max(rules.older_than_days, UPDATES_MIN_AGE_DAYS)
    if category == PRIMARY_CATEGORY:
        return max(rules.older_than_days, PRIMARY_MIN_AGE_DAYS)
    return rules.older_than_days


def message_category(msg: MessageInfo) -> str:
    """The Gmail category a message was found in ("" when none). `is_promotion` alone means promotions."""
    return msg.category or ("promotions" if msg.is_promotion else "")


def _updates_protected(msg: MessageInfo) -> bool:
    subject = _key(msg.subject)
    return any(word in subject for word in UPDATES_PROTECTED_WORDS)


def _primary_protected(msg: MessageInfo) -> bool:
    subject = _key(msg.subject)
    return any(word in subject for word in UPDATES_PROTECTED_WORDS + PRIMARY_EXTRA_PROTECTED_WORDS)


def plan_trash(msgs: Sequence[MessageInfo], rules: Rules, now: Optional[datetime] = None,
               correspondents: Optional[Correspondents] = None) -> Tuple[List[TrashAction], int]:
    """Return (actions oldest first, capped at max_per_run; how many were eligible before the cap).

    A message found in a Gmail category (`category`, or `is_promotion` for promotions) is eligible when that
    category is in rules.trash_categories (and is one of the allowed ones), and
    - it is not protected (see is_trash_protected: starred, draft, deleted, important keywords,
      protected labels, allowlisted senders, any Gmail user label, unreadable flags),
    - it is older than THAT category's minimum age (category_age_days) by its effective date (later of Date and
      INTERNALDATE; neither known: not eligible),
    - it does not look like a receipt (subject has receipt, invoice, your order or order confirmation), and
    - for updates only: its subject has none of UPDATES_PROTECTED_WORDS.
    - for primary only (bulk mail only, never "all of Primary"): it has a List-Unsubscribe header, a sender, a
      subject with none of UPDATES_PROTECTED_WORDS or PRIMARY_EXTRA_PROTECTED_WORDS, and the sender is not someone
      the user has written to (`correspondents`, see Correspondents). Without `correspondents` (the Sent folder
      was not read) nothing from primary is planned: this fails closed.
    A message with no category is eligible when it has List-Unsubscribe (a newsletter) and passes the same
    protection, age (older_than_days) and receipt checks; that is what other servers use.
    The reason is "promotion" for promotions (as always), "primary-bulk" for primary and the category name for
    the others.
    "Older than N days" is strict: a message exactly N days old is kept for one more run.
    """
    now = _utc(now) if now is not None else datetime.now(timezone.utc)
    selected = {c for c in rules.trash_categories if c in TRASH_CATEGORIES}
    eligible = []
    for msg in msgs:
        when = _effective_date(msg)
        if when is None or is_trash_protected(msg, rules) or _is_receipt(msg):
            continue
        category = message_category(msg)
        if category:
            if category not in selected:
                continue   # not a category the user asked for (or an unknown one)
            if category == "updates" and _updates_protected(msg):
                continue
            if category == PRIMARY_CATEGORY and (
                    correspondents is None or msg.list_unsubscribe is None or not msg.from_addr
                    or _primary_protected(msg) or correspondents.knows(msg.from_addr)):
                continue
            limit = timedelta(days=category_age_days(rules, category))
            reason = {"promotions": "promotion", PRIMARY_CATEGORY: "primary-bulk"}.get(category, category)
        elif msg.list_unsubscribe is not None:
            limit = timedelta(days=rules.older_than_days)
            reason = "newsletter"
        else:
            continue
        if now - when <= limit:
            continue
        eligible.append((msg, reason, category))
    eligible.sort(key=lambda item: (_effective_date(item[0]), item[0].uid))
    actions = [
        TrashAction(uid=msg.uid, folder=msg.folder, from_addr=msg.from_addr,
                    subject=msg.subject, reason=reason, message_id=msg.message_id,
                    uidvalidity=msg.uidvalidity, category=category)
        for msg, reason, category in eligible[:rules.max_per_run]
    ]
    return actions, len(eligible)


def _is_seen(flags: FrozenSet[str]) -> bool:
    return "\\seen" in {f.lower() for f in flags}


def build_report(msgs: Sequence[MessageInfo], rules: Rules,
                 now: Optional[datetime] = None) -> Report:
    senders = Counter(m.from_addr for m in msgs if m.from_addr)
    # Count descending, then address, so equal counts always print in the same order.
    top_senders = sorted(senders.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]

    threshold = rules.big_attachment_mb * MIB
    big = sorted((m for m in msgs if m.size >= threshold),
                 key=lambda m: (-m.size, m.from_addr, m.subject))[:TOP_N]
    big_attachments = [(m.from_addr, m.subject, m.size) for m in big]

    by_sender: Dict[str, List[MessageInfo]] = {}
    for msg in sorted(msgs, key=_newest_first_key, reverse=True):
        if msg.from_addr:
            by_sender.setdefault(msg.from_addr, []).append(msg)
    never_read = []
    for addr, group in by_sender.items():
        if len(group) < MIN_NEVER_READ or any(_is_seen(m.flags) for m in group):
            continue
        link = next((m.list_unsubscribe for m in group if m.list_unsubscribe), None)
        never_read.append((addr, len(group), link))
    never_read.sort(key=lambda item: (-item[1], item[0]))

    return Report(
        total_scanned=len(msgs),
        top_senders=top_senders,
        big_attachments=big_attachments,
        never_read_senders=never_read[:TOP_N],
        would_label=len(_label_candidates(msgs, rules)),
        would_trash=plan_trash(msgs, rules, now)[1],
    )


def _clean(text: str) -> str:
    """Make untrusted header text safe to print: no control or invisible characters."""
    out = []
    for ch in text:
        category = unicodedata.category(ch)
        if category == "Cc":
            out.append(" ")
        elif not category.startswith("C"):
            out.append(ch)
    return " ".join("".join(out).split())


def _size_text(size: int) -> str:
    if size >= MIB:
        return f"{size / MIB:.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.0f} KiB"
    return f"{size} B"


def _wrap(text: str, indent: str = "  ") -> List[str]:
    # Never split a word: a link broken across lines is no use to the reader.
    return textwrap.wrap(text, width=WIDTH, initial_indent=indent, subsequent_indent=indent + "  ",
                         break_long_words=False, break_on_hyphens=False) or [indent]


def _count(count: int, word: str) -> str:
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def _category_label(category: str) -> str:
    """The category as the report names it: Primary says that only bulk mail of it is ever moved."""
    return "primary (bulk mail only is moved)" if category == PRIMARY_CATEGORY else category


def format_report(report: Report, older_than_days: Optional[int] = None) -> str:
    """Plain text for the screen and the report file: only senders, subjects, sizes,
    counts and unsubscribe links. Message bodies are never fetched, so never shown.

    `older_than_days` (the rule in force) is only used in the sentence about the trash search on the server."""
    lines = [
        "CleanUp mail report",
        "=" * 19,
        f"Messages scanned: {report.total_scanned}",
    ]
    if report.inbox_total:
        lines.append(f"Inbox size: {_count(report.inbox_total, 'message')}; "
                     f"the lists below use the newest {report.total_scanned}.")
    lines.append(f"Would label: {report.would_label}")
    lines.append(f"Among the newest {report.total_scanned} scanned, eligible to move to Trash: {report.would_trash}")
    if report.trash_candidates is not None:
        age = "older than %d days" % older_than_days if older_than_days is not None else "older than the age limit"
        # Wrapped like the rest of the report; the words are the same on one line or several.
        chosen = report.trash_categories
        where = "category Promotions" if not chosen or list(chosen) == ["promotions"] else (
            "categories %s" % ", ".join(chosen))
        lines.extend(_wrap(f"On the server: {_count(report.trash_candidates, 'message')} {age} match the trash "
                           f"search (Gmail: {where}; other servers: any message, of which only "
                           "newsletters with an unsubscribe header qualify). Run 'cleanup trash' to see what "
                           "would move.", indent=""))
    if report.category_counts:
        lines += ["", "Older mail by Gmail category (counts only)", "------------------------------------------"]
        for category, days, count in report.category_counts:
            lines.append(f"  {_category_label(category):<11} {_count(count, 'message')} older than {days} days")
        lines.extend(_wrap("These are the server's counts for each category's minimum age, before any protection "
                           "check, and nothing is moved. Pick categories with 'cleanup trash --category NAME'.",
                           indent="  "))
    lines += [
        "",
        "Top senders",
        "-----------",
    ]
    if not report.top_senders:
        lines.append("  (none)")
    for addr, count in report.top_senders:
        lines.extend(_wrap(f"{count:>5}  {_clean(addr) or '(unknown sender)'}"))

    lines += ["", "Large messages", "--------------"]
    if not report.big_attachments:
        lines.append("  (none)")
    for addr, subject, size in report.big_attachments:
        lines.extend(_wrap(f"{_size_text(size):>9}  {_clean(addr) or '(unknown sender)'}"
                           f" - {_clean(subject) or '(no subject)'}"))

    lines += ["", "Senders whose mail you never opened (3 or more messages)",
              "--------------------------------------------------------"]
    if not report.never_read_senders:
        lines.append("  (none)")
    for addr, count, link in report.never_read_senders:
        lines.extend(_wrap(f"{count:>5}  {_clean(addr)}"))
        if link:
            lines.extend(_wrap(f"Unsubscribe: {_clean(link)}", indent="         "))
    return "\n".join(lines) + "\n"
