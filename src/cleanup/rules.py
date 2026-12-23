# SPDX-License-Identifier: GPL-3.0-or-later
"""Load and check the user's rules file (JSON). Every problem names the field at fault."""
from __future__ import annotations

import json
import re
from dataclasses import fields
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .models import SENDER_MAX_ENTRIES, SENDER_MIN_AGE_DAYS, TRASH_CATEGORIES, Rules


class RulesError(Exception):
    """The rules file is missing, unreadable or has an invalid value."""


_INT_RANGES = {
    "scan_limit": (1, 20000),
    "older_than_days": (1, 3650),
    "max_per_run": (1, 5000),
    "big_attachment_mb": (1, 1000),
    "recent_minutes": (0, 1440),
}
_CONDITION_KEYS = ("from_domain", "from", "subject_contains", "has_list_unsubscribe")
_EXTENSION = re.compile(r"[^\s./\\]+")
# Folder names are checked for Windows too, whatever the OS here: rules files get shared.
_WINDOWS_BAD_CHARS = re.compile(r'[:<>"|?*\x00-\x1f\x7f]')
_WINDOWS_DEVICE = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)


class CategoryError(RulesError):
    """A Gmail category that may not be cleaned (unknown names), or asked for on a server that is not Gmail."""


_CATEGORY_HELP = "allowed: " + ", ".join(TRASH_CATEGORIES)


def check_category(name: Any, where: str = "category") -> str:
    """One category name in its canonical (lower-case) form, or CategoryError. "primary" is allowed, but it only
    ever means bulk mail (see models.PRIMARY_CATEGORY); it must be named explicitly."""
    if not isinstance(name, str) or not name.strip():
        raise CategoryError("%s must be a Gmail category name (%s)." % (where, _CATEGORY_HELP))
    key = name.strip().lower()
    if key not in TRASH_CATEGORIES:
        shown = "".join(c for c in name.strip()[:40] if c.isprintable())
        raise CategoryError("%s: unknown Gmail category %r (%s)." % (where, shown, _CATEGORY_HELP))
    return key


def parse_categories(values: Any, where: str = "category") -> List[str]:
    """Category names from a list of texts; each text may hold several names separated by commas
    (`--category social,updates`). Lower-cased, duplicates dropped, order kept. At least one is required."""
    out: List[str] = []
    for value in values:
        for part in (value.split(",") if isinstance(value, str) else [value]):
            name = check_category(part, where)
            if name not in out:
                out.append(name)
    if not out:
        raise CategoryError("%s: name at least one Gmail category (%s)." % (where, _CATEGORY_HELP))
    return out


def check_server_categories(categories: Sequence[str], gmail: bool) -> None:
    """Categories are a Gmail feature: any category other than promotions on another server is an error."""
    if not gmail and any(c != "promotions" for c in categories):
        raise CategoryError("Gmail categories (%s) are a Gmail feature and this server is not Gmail; only the "
                            "default promotions and newsletter search works here." %
                            ", ".join(c for c in categories if c != "promotions"))


def check_markread_category(category: Optional[str], gmail: bool) -> None:
    """`cleanup markread --category` is a Gmail feature, for every category (promotions included, unlike `trash`,
    where promotions have an ordinary non-Gmail search): on another server it is a CategoryError."""
    if category and not gmail:
        raise CategoryError("Gmail categories (%s) are a Gmail feature and this server is not Gmail; leave out "
                            "--category to mark all unread mail in the folder." % category)


class SenderError(RulesError):
    """A sender entry that may not be used for sender cleanup (`--sender`, `trash_senders`), or a sender run that is
    not allowed (mixed with categories, an age below the minimum)."""


# Wholesale public mail providers: naming "gmail.com" as a DOMAIN would mean every Gmail user, so only exact
# addresses at these domains are accepted (the same idea as mail_plan.PUBLIC_MAIL_DOMAINS, a longer list).
SENDER_PUBLIC_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "icloud.com", "me.com",
    "aol.com", "proton.me", "protonmail.com",
})
_SENDER_LOCAL = re.compile(r"[a-z0-9._+=-]+")
_SENDER_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_SENDER_HELP = "an address (name@example.com) or a domain (example.com)"


def _shown(text: str) -> str:
    return "".join(c for c in text.strip()[:60] if c.isprintable())


def check_sender_entry(entry: Any, where: str = "sender") -> str:
    """One sender entry in its canonical (lower-case) form, or SenderError.

    An entry with "@" is an exact address; one without is a domain that matches itself and its subdomains. Refused:
    an empty entry, spaces, quotes, angle brackets and every other character that is not plain ASCII letters,
    digits and `. _ + = -` (so nothing can alter the search sent to the server), a domain without a dot, a
    wholesale public provider as a domain (SENDER_PUBLIC_DOMAINS; exact addresses there are fine)."""
    if not isinstance(entry, str) or not entry.strip():
        raise SenderError("%s: an empty sender entry; name %s." % (where, _SENDER_HELP))
    text = entry.strip().lower()
    shown = _shown(text)
    if not text.isascii():
        raise SenderError("%s: %r is not plain ASCII (write an international domain in its xn-- form)." % (where, shown))
    if any(c.isspace() for c in text) or any(c in text for c in "\\\"'`<>"):
        raise SenderError("%s: %r must not contain spaces, quotes or angle brackets; name %s."
                          % (where, shown, _SENDER_HELP))
    local, at, domain = text.rpartition("@")
    if at:
        if not local or "@" in local or not _SENDER_LOCAL.fullmatch(local):
            raise SenderError("%s: %r is not a plain address (letters, digits and . _ + = - before the @)."
                              % (where, shown))
    else:
        domain = text
    if "." not in domain:
        raise SenderError("%s: %r has a domain with no dot; name %s." % (where, shown, _SENDER_HELP))
    labels = domain.split(".")
    if not all(_SENDER_LABEL.fullmatch(label) for label in labels):
        raise SenderError("%s: %r is not a valid domain name." % (where, shown))
    if not at and domain in SENDER_PUBLIC_DOMAINS:
        raise SenderError("%s: %r is a public mail provider, which would mean everyone who uses it; name exact "
                          "addresses there (name@%s) instead." % (where, shown, domain))
    return text


def parse_senders(values: Any, where: str = "--sender", split_commas: bool = True) -> List[str]:
    """Sender entries from a list of texts (each may hold several separated by commas when `split_commas`, as on
    the command line). Lower-cased, duplicates dropped, order kept; at least one is required and at most
    SENDER_MAX_ENTRIES distinct ones."""
    out: List[str] = []
    for value in values:
        for part in (value.split(",") if split_commas and isinstance(value, str) else [value]):
            entry = check_sender_entry(part, where)
            if entry not in out:
                out.append(entry)
    if not out:
        raise SenderError("%s: name at least one sender, %s." % (where, _SENDER_HELP))
    if len(out) > SENDER_MAX_ENTRIES:
        raise SenderError("%s: %d senders named; at most %d are allowed in one run."
                          % (where, len(out), SENDER_MAX_ENTRIES))
    return out


def check_sender_not_own(entries: Sequence[str], own_address: str, where: str = "--sender") -> None:
    """The signed-in account may not be named: not its own address, and not its own domain (or a parent of it),
    which would sweep up the account's own mail. SenderError otherwise."""
    own = own_address.strip().lower()
    own_domain = own.rpartition("@")[2]
    for entry in (e.strip().lower() for e in entries):
        if "@" in entry:
            clash = entry == own
        else:
            clash = bool(own_domain) and (own_domain == entry or own_domain.endswith("." + entry))
        if clash:
            raise SenderError("%s: %s is your own account; sender cleanup never touches mail from the account "
                              "you are signed in to." % (where, _shown(entry)))


def check_sender_age(days: int, where: str = "--older-than") -> int:
    """The explicit age of a sender run: at least SENDER_MIN_AGE_DAYS, or SenderError."""
    if days < SENDER_MIN_AGE_DAYS:
        raise SenderError("%s: with --sender, mail must be at least %d days old (you said %d); mail from named "
                          "senders is moved even when Gmail marked it Important." % (where, SENDER_MIN_AGE_DAYS, days))
    return days


def default_rules() -> Rules:
    return Rules()


def _int(name: str, value: Any) -> int:
    low, high = _INT_RANGES[name]
    # bool is a subclass of int, but "true" is not a number of days.
    if type(value) is not int or not low <= value <= high:
        raise RulesError("%s must be a whole number from %d to %d." % (name, low, high))
    return value


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RulesError("%s must be a non-empty text value." % name)
    return value


def _plain_name(name: str, value: Any) -> str:
    """A single folder name that is valid on every system: no separators, not '.' or '..', no characters
    Windows forbids, no trailing dot or space, not a Windows device name such as CON or NUL."""
    if not isinstance(value, str) or not value.strip(" .") or "/" in value or "\\" in value or "\0" in value:
        raise RulesError("%s must be a plain folder name (no slashes, not empty, not '.' or '..')." % name)
    if _WINDOWS_BAD_CHARS.search(value):
        raise RulesError('%s must not contain any of : < > " | ? * or control characters.' % name)
    if value.endswith((".", " ")):
        raise RulesError("%s must not end with a dot or a space." % name)
    if _WINDOWS_DEVICE.fullmatch(value.split(".", 1)[0].rstrip(" ")):
        raise RulesError("%s must not be a reserved Windows name such as CON, NUL, COM1 or LPT1." % name)
    return value


def _text_list(name: str, value: Any) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise RulesError("%s must be a list of non-empty text values." % name)
    return list(value)


def _label_rules(name: str, value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        raise RulesError("%s must be a list of rules." % name)
    checked = []
    for index, rule in enumerate(value):
        where = "%s[%d]" % (name, index)
        if not isinstance(rule, dict):
            raise RulesError("%s must be an object with a label and one condition." % where)
        unknown = sorted(set(rule) - set(_CONDITION_KEYS) - {"label"})
        if unknown:
            raise RulesError("%s has an unknown key: %s." % (where, ", ".join(unknown)))
        _text(where + ".label", rule.get("label"))
        present = [key for key in _CONDITION_KEYS if key in rule]
        if len(present) != 1:
            raise RulesError("%s needs exactly one condition (%s)." % (where, ", ".join(_CONDITION_KEYS)))
        key = present[0]
        if key == "has_list_unsubscribe":
            if rule[key] is not True:
                raise RulesError("%s.has_list_unsubscribe must be true." % where)
        else:
            _text("%s.%s" % (where, key), rule[key])
        checked.append(dict(rule))
    return checked


def _categories(name: str, value: Any) -> Dict[str, List[str]]:
    if not isinstance(value, dict):
        raise RulesError("%s must be an object mapping folder names to lists of extensions." % name)
    checked: Dict[str, List[str]] = {}
    owner: Dict[str, str] = {}
    for category, extensions in value.items():
        _plain_name("%s category %r" % (name, category), category)
        if not isinstance(extensions, list):
            raise RulesError("%s[%r] must be a list of extensions." % (name, category))
        cleaned: List[str] = []
        for ext in extensions:
            if not isinstance(ext, str) or not _EXTENSION.fullmatch(ext) or _WINDOWS_BAD_CHARS.search(ext):
                raise RulesError("%s[%r] has an invalid extension %r (write 'jpg', not '.jpg')." % (name, category, ext))
            ext = ext.lower()
            if owner.setdefault(ext, category) != category:
                raise RulesError("%s: extension %r is in both %r and %r." % (name, ext, owner[ext], category))
            if ext not in cleaned:
                cleaned.append(ext)
        checked[category] = cleaned
    return checked


def _trash_categories(name: str, value: Any) -> List[str]:
    if not isinstance(value, list):
        raise CategoryError("%s must be a list of Gmail categories (%s)." % (name, _CATEGORY_HELP))
    if any(isinstance(v, str) and "," in v for v in value):   # only the command line takes "social,updates"
        raise CategoryError("%s must list one category per entry, not several separated by commas (%s)."
                            % (name, _CATEGORY_HELP))
    return parse_categories(value, name)


def _trash_senders(name: str, value: Any) -> List[str]:
    if not isinstance(value, list):
        raise SenderError("%s must be a list of sender addresses or domains." % name)
    out: List[str] = []
    for index, entry in enumerate(value):
        checked = check_sender_entry(entry, "%s[%d]" % (name, index))
        if checked not in out:
            out.append(checked)
    if len(out) > SENDER_MAX_ENTRIES:
        raise SenderError("%s names %d senders; at most %d are allowed." % (name, len(out), SENDER_MAX_ENTRIES))
    return out


def _category_ages(name: str, value: Any) -> Dict[str, int]:
    if not isinstance(value, dict):
        raise RulesError("%s must be an object mapping a Gmail category to a number of days." % name)
    checked: Dict[str, int] = {}
    for category, days in value.items():
        key = check_category(category, "%s key %r" % (name, category if isinstance(category, str) else "?"))
        low, high = _INT_RANGES["older_than_days"]
        if type(days) is not int or not low <= days <= high:
            raise RulesError("%s[%r] must be a whole number from %d to %d." % (name, key, low, high))
        if key in checked:
            raise RulesError("%s names %r twice." % (name, key))
        checked[key] = days
    return checked


_CHECKS: Dict[str, Callable[[str, Any], Any]] = {
    "scan_folder": _text,
    "label_prefix": _text,
    "protected_labels": _text_list,
    "allow_senders": _text_list,
    "label_rules": _label_rules,
    "trash_categories": _trash_categories,
    "category_age_days": _category_ages,
    "trash_senders": _trash_senders,
    "desktop_categories": _categories,
    "sorted_dir_name": _plain_name,
}
for _name in _INT_RANGES:
    _CHECKS[_name] = _int


def load_rules(path: Optional[Path]) -> Rules:
    """Read a rules file. Fields left out keep their defaults. None gives the defaults."""
    if path is None:
        return default_rules()
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RulesError("Cannot read the rules file %s: %s" % (path, exc.strerror or exc)) from None
    except (ValueError, RecursionError) as exc:
        raise RulesError("The rules file %s is not valid JSON: %s" % (path, exc)) from None
    if not isinstance(data, dict):
        raise RulesError("The rules file %s must contain a JSON object." % path)
    known = {f.name for f in fields(Rules)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise RulesError("Unknown setting in the rules file: %s." % ", ".join(unknown))
    rules = default_rules()
    for key, value in data.items():
        setattr(rules, key, _CHECKS[key](key, value))
    return rules
