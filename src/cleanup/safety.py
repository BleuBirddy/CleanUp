# SPDX-License-Identifier: GPL-3.0-or-later
"""Safety checks: secret scrubbing, folder guards and credential loading.

Nothing here ever puts a password in an error message or a repr.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from .models import Credentials


class SafetyError(Exception):
    """A request was refused because it could be unsafe or is incomplete."""


# Folders that must never be sorted, nor anything inside them (except in the user's home, the
# temp folder and mounted drives; see assert_safe_folder). Compared after resolving symlinks, so
# on macOS "/var" and "/private/var" both match.
_SYSTEM_FOLDERS = (
    "/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot",
    "/dev", "/proc", "/sys", "/root", "/srv", "/run", "/etc", "/var", "/opt", "/private",
    "C:\\Windows", "C:\\Program Files", "C:\\Program Files (x86)", "C:\\ProgramData", "C:\\Users\\Default",
)
# Windows systems may live on another drive: these variables say where.
_SYSTEM_ENV_VARS = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")

# Containers of other things: the folder itself is refused, folders inside are fine.
_CONTAINER_FOLDERS = ("/Volumes", "/mnt", "/media", "/run/media", "/home", "/Users", "C:\\Users")
# Mounted drives: anything inside is allowed even where a system rule would otherwise apply.
_MOUNT_PARENTS = ("/Volumes", "/mnt", "/media", "/run/media")

# Inside the home folder these hold settings, keys and app data, not loose files.
_HOME_HIDDEN_NAMES = frozenset({".git", ".ssh", ".gnupg"})
_HOME_APP_DIRS = frozenset({"library", "appdata"})

# IMAP hosts by mail domain. Written from memory and not checked against the providers.
_IMAP_HOSTS = {
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "yahoo.com": "imap.mail.yahoo.com",
    "icloud.com": "imap.mail.me.com",
    "me.com": "imap.mail.me.com",
    "mac.com": "imap.mail.me.com",
    "fastmail.com": "imap.fastmail.com",
    "aol.com": "imap.aol.com",
}

_ENV_HOST = "CLEANUP_IMAP_HOST"
_ENV_PORT = "CLEANUP_IMAP_PORT"
_ENV_USER = "CLEANUP_IMAP_USER"
_ENV_PASSWORD = "CLEANUP_IMAP_PASSWORD"
_DEFAULT_PORT = 993


def scrub(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of every non-empty secret with "***".

    Overlapping matches are merged into one mask, so no fragment of a secret is left
    behind when two secrets share characters.
    """
    spans: List[Tuple[int, int]] = []
    for secret in set(secrets):
        if not secret:
            continue
        start = text.find(secret)
        while start != -1:
            spans.append((start, start + len(secret)))
            start = text.find(secret, start + 1)
    if not spans:
        return text
    spans.sort()
    out: List[str] = []
    pos = 0
    cur_start, cur_end = spans[0]
    for start, end in spans[1:]:
        if start < cur_end:
            cur_end = max(cur_end, end)
            continue
        out.append(text[pos:cur_start])
        out.append("***")
        pos = cur_end
        cur_start, cur_end = start, end
    out.append(text[pos:cur_start])
    out.append("***")
    out.append(text[cur_end:])
    return "".join(out)


def _same(a: Path, b: Path) -> bool:
    """Same folder? Uses the file system where both exist, because macOS and Windows ignore case."""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _system_folders() -> List[Path]:
    names = list(_SYSTEM_FOLDERS)
    names.extend(os.environ[var] for var in _SYSTEM_ENV_VARS if os.environ.get(var))
    return [Path(name) for name in names]


def _inside(path: Path, folder: Path) -> Optional[Path]:
    """The part of `path` below `folder` (empty Path if equal), or None if it is not inside."""
    chain = [path] + list(path.parents)
    for ancestor in chain:
        if _same(ancestor, folder):
            return Path(*path.parts[len(ancestor.parts):])
    return None


def assert_safe_folder(path: Path) -> Path:
    """Return the resolved folder, or raise SafetyError if it is not safe to tidy."""
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise SafetyError("Folder does not exist or cannot be read: %s" % path) from None
    if not resolved.is_dir():
        raise SafetyError("Not a folder: %s" % path)
    if resolved.parent == resolved:
        raise SafetyError("Refusing to use the top of the file system: %s" % resolved)
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        raise SafetyError("Cannot tell where your home folder is, so cannot check this folder is safe.") from None
    if _same(resolved, home):
        raise SafetyError("Refusing to use your home folder. Pick a subfolder such as Desktop.")
    if any(_same(resolved, parent) for parent in home.parents):
        raise SafetyError("Refusing to use a folder that contains your home folder: %s" % resolved)
    if os.path.ismount(resolved):
        raise SafetyError("Refusing to use a whole drive or mount point: %s. Pick a folder on it." % resolved)
    temp = _temp_dir()
    if any(_same(resolved, Path(name)) for name in _CONTAINER_FOLDERS) or (temp and _same(resolved, temp)):
        raise SafetyError("Refusing to use a folder that holds drives, other users' folders or temp files: %s"
                          % resolved)

    below_home = _inside(resolved, home)
    shelter = _temp_shelter()
    below_temp = _inside(resolved, shelter) if shelter is not None else None
    # Both can apply (Windows keeps the temp folder inside the home folder, in AppData): the
    # deeper of the two is the one that describes where this folder really is.
    if below_temp is not None and (below_home is None or len(shelter.parts) > len(home.parts)):
        if _HOME_HIDDEN_NAMES & {part.casefold() for part in below_temp.parts}:
            raise SafetyError("Refusing to use a folder holding keys or repositories: %s" % resolved)
        return resolved
    if below_home is not None:
        parts = [part.casefold() for part in below_home.parts]
        if parts[0] in _HOME_APP_DIRS or parts[0].startswith("."):
            raise SafetyError("Refusing to use a settings or app-data folder: %s" % resolved)
        if _HOME_HIDDEN_NAMES & set(parts):
            raise SafetyError("Refusing to use a folder holding keys or repositories: %s" % resolved)
        return resolved

    if _HOME_HIDDEN_NAMES & {part.casefold() for part in resolved.parts}:
        raise SafetyError("Refusing to use a folder holding keys or repositories: %s" % resolved)
    if any(_inside(resolved, Path(name)) is not None for name in _MOUNT_PARENTS):
        return resolved
    for folder in _system_folders():
        if _inside(resolved, folder) is not None:
            raise SafetyError("Refusing to use a system folder or anything inside it: %s" % resolved)
    return resolved


def _temp_dir() -> Optional[Path]:
    try:
        return Path(tempfile.gettempdir()).resolve()
    except (OSError, RuntimeError):
        return None


def _temp_shelter() -> Optional[Path]:
    """The temp folder if folders inside it may be used (macOS keeps it under /private/var, which is otherwise refused)."""
    temp = _temp_dir()
    # A temp variable pointing at /usr or the like must not unlock a system folder.
    if temp is None or len(temp.parts) < 4 or any(_same(temp, folder) for folder in _system_folders()):
        return None
    return temp


def account_fingerprint(host: str, user: str) -> str:
    """Short stable id of a mail account, so an undo file is not used with another account."""
    text = (host + "\n" + user).lower()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def guess_imap_host(address: str) -> Optional[str]:
    """Guess an IMAP host from the domain of an email address, or None if unknown."""
    if "@" not in address:
        return None
    domain = address.rsplit("@", 1)[1].strip().lower()
    return _IMAP_HOSTS.get(domain)


_KNOWN_KEYS = (_ENV_HOST, _ENV_PORT, _ENV_USER, _ENV_PASSWORD)


def _read_credentials_file(file_path: Path) -> Dict[str, str]:
    """Parse KEY=VALUE lines. Error messages never include values."""
    path = Path(file_path)
    try:
        info = path.stat()
    except OSError:
        raise SafetyError("Credentials file not found or unreadable: %s" % path) from None
    if not sys.platform.startswith("win"):
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise SafetyError("Credentials file %s is not owned by you, so it is not trusted." % path)
        if info.st_mode & 0o077:
            raise SafetyError("Credentials file %s can be read by other users. Run: chmod 600 %s"
                              % (path, shlex.quote(str(path))))
    try:
        # utf-8-sig: Windows editors often add a byte order mark that would spoil the first key.
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raise SafetyError("Credentials file could not be read: %s" % path) from None
    values: Dict[str, str] = {}
    for number, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            raise SafetyError("Credentials file %s: line %d is not KEY=VALUE." % (path, number))
        key = key.strip()
        if key not in _KNOWN_KEYS:
            shown = key if len(key) <= 40 and key.isprintable() else "(unreadable name)"
            raise SafetyError(
                "Credentials file %s: line %d has an unknown setting %s. Use only %s. "
                "Values are used exactly as written, so do not add quotes."
                % (path, number, shown, ", ".join(_KNOWN_KEYS)))
        values[key] = value.strip()
    return values


def _parse_port(text: str) -> int:
    # The value is not echoed: someone may have pasted a secret into the wrong field.
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= 65535:
        raise SafetyError("IMAP port must be a whole number from 1 to 65535.")
    return int(text)


def load_credentials(
    *,
    env: Optional[Mapping[str, str]] = None,
    file_path: Optional[Path] = None,
    prompt: Optional[Callable[[str], str]] = None,
    getpass: Optional[Callable[[str], str]] = None,
) -> Credentials:
    """Collect IMAP sign-in details. Per field: environment, then file, then prompt."""
    if env is None:
        env = os.environ
    from_file = _read_credentials_file(file_path) if file_path is not None else {}

    def lookup(name: str) -> str:
        return (env.get(name) or from_file.get(name) or "").strip()

    def ask(label: str, field: str, ask_fn: Optional[Callable[[str], str]]) -> str:
        value = (ask_fn(label) if ask_fn is not None else "").strip()
        if not value:
            raise SafetyError("Missing %s. Set it in the environment or credentials file, or type it when asked." % field)
        return value

    # The user name comes first: an address lets us guess the host.
    user = lookup(_ENV_USER) or ask("Email address: ", "IMAP user (%s)" % _ENV_USER, prompt)
    host = lookup(_ENV_HOST) or guess_imap_host(user) or ask("IMAP host: ", "IMAP host (%s)" % _ENV_HOST, prompt)

    # Passwords are kept exactly as given, without stripping.
    password = env.get(_ENV_PASSWORD) or from_file.get(_ENV_PASSWORD) or ""
    if not password:
        password = getpass("App password: ") if getpass is not None else ""
    if not password:
        raise SafetyError("Missing IMAP password (%s). Set it in the environment or credentials file, or type it when asked."
                          % _ENV_PASSWORD)

    port_text = lookup(_ENV_PORT)
    port = _parse_port(port_text) if port_text else _DEFAULT_PORT
    return Credentials(host=host, username=user, password=password, port=port)
