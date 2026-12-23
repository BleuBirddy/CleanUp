# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared data types for CleanUp.

Every other module codes against these types.
Compatible with Python 3.9+ (no match statements, no runtime `X | Y` unions).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

DEFAULT_DESKTOP_CATEGORIES: Dict[str, List[str]] = {
    "Images": ["jpg", "jpeg", "png", "gif", "heic", "webp", "bmp", "tiff", "tif", "svg"],
    "Documents": ["pdf", "doc", "docx", "txt", "rtf", "odt", "pages", "md"],
    "Spreadsheets": ["xls", "xlsx", "csv", "numbers", "ods"],
    "Presentations": ["ppt", "pptx", "key", "odp"],
    "Archives": ["zip", "rar", "7z", "tar", "gz", "tgz"],
    "Installers": ["dmg", "pkg", "exe", "msi", "deb", "iso"],
    "Audio": ["mp3", "wav", "flac", "m4a", "aac", "ogg"],
    "Video": ["mp4", "mov", "mkv", "avi", "webm"],
    "Code": ["py", "js", "ts", "html", "css", "json", "sh"],
}

# Gmail's inbox tabs that `trash` cleans as a whole (subject to the protections in mail_plan).
GMAIL_CATEGORIES: Tuple[str, ...] = ("promotions", "social", "updates", "forums")
# "primary" (personal mail) is the odd one out: it is allowed only in a narrow mode, bulk mail only. Selecting it
# NEVER means "all of Primary": a Primary message must carry a List-Unsubscribe header, have a harmless subject
# and come from someone the user has never written to (see mail_plan.plan_trash). It is opt-in by name.
PRIMARY_CATEGORY = "primary"
# Every value `trash_categories`, `category_age_days` and `--category` accept.
TRASH_CATEGORIES: Tuple[str, ...] = GMAIL_CATEGORIES + (PRIMARY_CATEGORY,)
DEFAULT_TRASH_CATEGORIES: Tuple[str, ...] = ("promotions",)
# Updates hold receipts, bills and confirmations, and Primary holds personal mail, so their minimum age is at
# least a year unless a `category_age_days` entry (or `--older-than`) says otherwise.
UPDATES_MIN_AGE_DAYS = 365
PRIMARY_MIN_AGE_DAYS = 365

# SENDER-BASED cleanup (`cleanup trash --sender ...`): a separate, explicit, narrow mode. The user names the senders,
# so mail from them is moved even when Gmail marked it Important (see mail_plan.plan_sender_trash). The age is a
# safeguard instead: 2 years by default, and never less than half a year, whatever the settings say.
SENDER_DEFAULT_AGE_DAYS = 730
SENDER_MIN_AGE_DAYS = 180
SENDER_MAX_ENTRIES = 100          # most senders named in one run
SENDER_REASON = "sender"          # TrashAction.reason of a sender-mode action (also what the plan lines show)

# MARK AS READ (`cleanup markread`): nothing is deleted or moved, so every Gmail category (primary included) is allowed
# and there are no protection rules. The caps are command-line ranges, not rules-file settings.
MARKREAD_CATEGORIES: Tuple[str, ...] = TRASH_CATEGORIES
MARKREAD_MAX_AGE_DAYS = 3650     # --older-than 0..3650 (0 = no age limit)
MARKREAD_MAX_DEFAULT = 20000     # --max default: most messages marked in one run
MARKREAD_MAX_LIMIT = 50000       # --max 1..50000


@dataclass
class Rules:
    """User settings. Defaults are conservative. `rules.load_rules` fills this in."""

    # --- mail ---
    scan_folder: str = "INBOX"
    scan_limit: int = 2000          # newest messages examined per run
    older_than_days: int = 90       # min age (days) before mail may be trashed
    max_per_run: int = 200          # cap on messages changed in one run
    big_attachment_mb: int = 5      # "large message" threshold for the report
    label_prefix: str = "Bot"       # labels/folders are created as "<prefix>/<name>"
    protected_labels: List[str] = field(default_factory=list)  # never trash mail carrying these
    # Sender allowlist: an entry containing "@" is an exact address; otherwise it is a
    # domain and matches that domain and its subdomains. Case-insensitive.
    allow_senders: List[str] = field(default_factory=list)
    # Each rule: {"label": "Work", <exactly one condition>} where the condition key is one of
    # "from_domain", "from", "subject_contains" (strings) or "has_list_unsubscribe" (true).
    # First matching rule wins, then the built-ins in `mail_plan` apply.
    label_rules: List[Dict[str, Any]] = field(default_factory=list)
    # Gmail only: which inbox tabs `trash` cleans (allowed: promotions, social, updates, forums, and primary, which
    # means bulk mail only: see PRIMARY_CATEGORY).
    trash_categories: List[str] = field(default_factory=lambda: list(DEFAULT_TRASH_CATEGORIES))
    # Per-category override of the minimum age in days (1-3650); keys must be allowed categories. Without an
    # entry: updates and primary use max(older_than_days, 365), the others use older_than_days.
    category_age_days: Dict[str, int] = field(default_factory=dict)
    # Sender mode (`cleanup trash`): the senders to clean, used when no --sender option is given. An entry containing
    # "@" is an exact address, otherwise a domain (and its subdomains). Empty = ordinary (category) mode. Names mail
    # to be moved even when Gmail marked it Important: see SENDER_DEFAULT_AGE_DAYS and rules.check_sender_entry.
    trash_senders: List[str] = field(default_factory=list)
    # --- desktop ---
    desktop_categories: Dict[str, List[str]] = field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_DESKTOP_CATEGORIES.items()}
    )
    sorted_dir_name: str = "Sorted"  # files go to <folder>/<sorted_dir_name>/<Category>/
    recent_minutes: int = 10         # files modified more recently than this are left alone


@dataclass
class Credentials:
    host: str
    username: str
    password: str = field(repr=False)   # never shown in repr/str, logs or errors
    port: int = 993


@dataclass(frozen=True)
class Move:
    """One planned desktop file move."""

    src: Path
    dst: Path
    category: str


@dataclass
class ApplyResult:
    done: int = 0
    skipped: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)  # (what, why) - why is scrubbed text
    notes: List[str] = field(default_factory=list)  # things worth saying that are not failures


@dataclass(frozen=True)
class MessageInfo:
    uid: int
    folder: str
    from_addr: str                  # lower-case address only, e.g. "news@example.com" ("" if unknown)
    from_domain: str                # lower-case, e.g. "example.com" ("" if unknown)
    subject: str                    # decoded to plain text ("" if missing)
    date: Optional[datetime]        # timezone-aware when parseable, else None
    list_unsubscribe: Optional[str]  # raw List-Unsubscribe header value, if present
    size: int                       # bytes (RFC822.SIZE)
    flags: FrozenSet[str]           # e.g. frozenset({"\\Seen", "\\Flagged"})
    labels: FrozenSet[str]          # Gmail labels (X-GM-LABELS); empty on other providers
    message_id: str                 # Message-ID header, "" if missing
    is_promotion: bool = False      # Gmail only: matched category:promotions
    uidvalidity: int = 0            # UIDVALIDITY of `folder` when scanned (0 = unknown)
    internal_date: Optional[datetime] = None  # server's arrival time (INTERNALDATE), tz-aware
    protected_unknown: bool = False  # flags/labels could not be read: treat as protected
    category: str = ""              # Gmail only: the category the trash search found it in ("" = none/unknown)


@dataclass(frozen=True)
class LabelAction:
    uid: int
    folder: str
    label: str                      # full name including prefix, e.g. "Bot/Receipts"
    from_addr: str = ""
    subject: str = ""
    uidvalidity: int = 0            # copied from MessageInfo


@dataclass(frozen=True)
class TrashAction:
    uid: int
    folder: str
    from_addr: str
    subject: str
    reason: str                     # "promotion", "newsletter", "primary-bulk", "sender", or the Gmail category: "social", "updates", "forums"
    message_id: str = ""
    uidvalidity: int = 0            # copied from MessageInfo
    category: str = ""              # Gmail category it was planned from ("" = none); checked again at apply time
    sender: str = ""                # sender mode only: the named entry (address or domain) the From matched; the
                                    # From header is checked against it again at apply time


@dataclass(frozen=True)
class MarkReadSearch:
    """What the server said is unread: the messages of `folder` (at UIDVALIDITY `uidvalidity`) that `cleanup markread`
    would mark as read, oldest first (ascending UID). Nothing has been fetched or changed."""

    folder: str
    uidvalidity: int                # UIDVALIDITY of `folder` when it was searched (0 = unknown)
    uids: Tuple[int, ...]


@dataclass
class Report:
    total_scanned: int
    top_senders: List[Tuple[str, int]]                        # (from_addr, count), count desc, top 25
    big_attachments: List[Tuple[str, str, int]]               # (from_addr, subject, size_bytes), size desc, top 25
    never_read_senders: List[Tuple[str, int, Optional[str]]]  # (from_addr, count, list_unsubscribe), 3+ msgs, none seen
    would_label: int
    would_trash: int                                          # eligible for trash BEFORE the per-run cap
    # Set by the command line / window after build_report (they need the server, build_report does not):
    inbox_total: int = 0                    # messages in the scanned folder (0 = not known)
    trash_candidates: Optional[int] = None  # server-side count of messages matching the trash search,
                                            # BEFORE the local protection checks (None = not computed)
    # Gmail only, set by the command line after build_report: (category, searched age in days, number of messages
    # on the server older than that) for each category, in order. None = not computed.
    category_counts: Optional[List[Tuple[str, int, int]]] = None
    # Gmail only: the categories the trash search used (rules.trash_categories); None = not known / not Gmail.
    trash_categories: Optional[List[str]] = None
