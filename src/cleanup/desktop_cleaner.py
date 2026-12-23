# SPDX-License-Identifier: GPL-3.0-or-later
"""Sort loose files in a folder (normally the Desktop) into category folders.

Nothing is ever deleted or overwritten. Every move is written to an undo log
before the first file is touched, so a crash half way can still be reversed.
"""
from __future__ import annotations

import errno
import ntpath
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path
from typing import List, Optional, Set, Tuple

from .models import ApplyResult, Move, Rules
from .safety import SafetyError, assert_safe_folder
from .undo import UndoError, UndoLog

OTHER = "Other"

# Things that are not plain documents: leave launchers and half-written files alone.
_LAUNCHER_EXTS = frozenset({".app", ".lnk", ".desktop", ".url", ".webloc"})
_UNFINISHED_EXTS = frozenset({".crdownload", ".part", ".download", ".tmp", ".partial"})
# "Icon\r" is the file Finder uses to hold a custom folder icon.
_SYSTEM_NAMES = frozenset({"desktop.ini", "thumbs.db", "icon\r"})

# link() failing with one of these means "this drive cannot do it", not "the file is gone".
_NO_LINK_ERRNOS = frozenset(
    getattr(errno, name) for name in ("EXDEV", "EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EMLINK", "EINVAL")
    if hasattr(errno, name)
)


# --- where the Desktop is ---------------------------------------------------

def _windows_desktop() -> Optional[str]:
    """The Desktop folder Windows really uses (it can be moved, e.g. into OneDrive)."""
    try:
        import winreg  # only exists on Windows
    except ImportError:
        return None
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
        try:
            value, _kind = winreg.QueryValueEx(key, "Desktop")
        finally:
            winreg.CloseKey(key)
    except OSError:
        return None
    return ntpath.expandvars(value) if isinstance(value, str) and value else None


def _xdg_desktop(home: Path) -> Optional[Path]:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    try:
        text = (config / "user-dirs.dirs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'^\s*XDG_DESKTOP_DIR\s*=\s*"([^"\n]+)"', text, re.MULTILINE)
    if not match:
        return None
    path = Path(match.group(1).replace("$HOME", str(home)))
    return path if path.is_absolute() else None


def default_desktop_path() -> Path:
    xdg = os.environ.get("XDG_DESKTOP_DIR")
    if xdg:
        return Path(xdg).expanduser()
    home = Path.home()  # reads USERPROFILE on Windows
    if sys.platform.startswith("win"):
        found = _windows_desktop()
        return Path(found) if found else home / "Desktop"
    if sys.platform.startswith("linux"):
        return _xdg_desktop(home) or home / "Desktop"
    return home / "Desktop"


def categorize(filename: str, rules: Rules) -> str:
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext:
        for category, extensions in rules.desktop_categories.items():
            if ext in extensions:
                return category
    return OTHER


# --- planning ---------------------------------------------------------------

def _is_hidden(name: str, st: os.stat_result) -> bool:
    if name.startswith(".") or name.lower() in _SYSTEM_NAMES:
        return True
    if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0):
        return True
    # macOS "hidden" flag: Finder hides these even without a leading dot.
    return bool(getattr(st, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0))


def _is_recent(st: os.stat_result, cutoff: float) -> bool:
    # ctime too: `cp -p` and `curl -R` keep an old mtime on a brand-new file. (On Windows
    # st_ctime is the creation time, which is the same idea.)
    return st.st_mtime > cutoff or st.st_ctime > cutoff


# A macOS alias (a shortcut made in Finder) is a small file with no extension that starts with
# this header (found on a real alias file). Moving it would remove a shortcut from the Desktop.
_MAC_ALIAS_MAGIC = b"book\x00\x00\x00\x00mark\x00\x00\x00\x00"


def _is_mac_alias(path: Path, st: os.stat_result) -> bool:
    if st.st_size < len(_MAC_ALIAS_MAGIC) or st.st_size > 1_000_000 or path.suffix:
        return False  # real aliases have no extension and are small: a file named "book..." is not one
    try:
        with open(path, "rb") as handle:
            return handle.read(len(_MAC_ALIAS_MAGIC)) == _MAC_ALIAS_MAGIC
    except OSError:
        return False


def _should_skip(name: str, st: os.stat_result, cutoff: float, path: Optional[Path] = None) -> bool:
    if not stat.S_ISREG(st.st_mode):  # directories, symlinks, sockets...
        return True
    if _is_hidden(name, st) or name.startswith("~$"):
        return True
    suffix = Path(name).suffix.lower()
    if suffix in _LAUNCHER_EXTS or suffix in _UNFINISHED_EXTS:
        return True
    if _is_recent(st, cutoff):
        return True
    return path is not None and _is_mac_alias(path, st)


def _free_destination(dst: Path, planned: Set[str]) -> Path:
    """First of 'name', 'name (1)', 'name (2)'... that is neither on disk nor already planned."""
    candidate = dst
    n = 0
    # casefold: on case-insensitive disks "A.txt" and "a.txt" are the same file.
    while os.path.lexists(candidate) or str(candidate).casefold() in planned:
        n += 1
        candidate = dst.with_name("%s (%d)%s" % (dst.stem, n, dst.suffix))
    return candidate


def _is_real_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)  # lstat: a link to a folder is not a folder here


def _check_target_dir(path: Path) -> None:
    """If the folder exists it must be a real folder: a link could lead files out of the chosen folder."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SafetyError("Cannot check %s: %s" % (path, exc.strerror or exc)) from None
    if not stat.S_ISDIR(st.st_mode):
        raise SafetyError("%s is a link or a file, not a folder. Rename or remove it, then try again." % path)


def _check_inside(folder: Path, target: Path) -> None:
    """The real location of `target` must be inside the real chosen folder."""
    try:
        target.resolve().relative_to(folder.resolve())
    except (ValueError, OSError, RuntimeError):
        raise SafetyError("%s leads outside %s; refusing to move files there." % (target, folder)) from None


def plan_desktop(folder: Path, rules: Rules, now: Optional[float] = None) -> List[Move]:
    folder = assert_safe_folder(folder)
    cutoff = (time.time() if now is None else now) - rules.recent_minutes * 60
    sorted_dir = folder / rules.sorted_dir_name
    _check_target_dir(sorted_dir)
    _check_inside(folder, sorted_dir)

    candidates = []
    with os.scandir(folder) as it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue  # vanished or unreadable: leave it alone
            if not _should_skip(entry.name, st, cutoff, Path(entry.path)):
                candidates.append(entry.name)

    moves: List[Move] = []
    planned: Set[str] = set()
    checked: Set[str] = set()
    for name in sorted(candidates, key=lambda n: (n.lower(), n)):
        category = categorize(name, rules)
        category_dir = sorted_dir / category
        if category not in checked:
            _check_target_dir(category_dir)
            _check_inside(folder, category_dir)
            checked.add(category)
        dst = _free_destination(category_dir / name, planned)
        planned.add(str(dst).casefold())
        moves.append(Move(src=folder / name, dst=dst, category=category))
    return moves


# --- undo log creation ------------------------------------------------------

def new_desktop_log(folder: Path, undo_dir: Path) -> UndoLog:
    """The only way desktop logs should be made: it records which folder was sorted."""
    resolved = assert_safe_folder(folder)
    return UndoLog("desktop", undo_dir, meta={"folder": str(resolved)})


def _log_folder(log: UndoLog) -> Path:
    folder = log.meta.get("folder") if isinstance(log.meta, dict) else None
    if not isinstance(folder, str) or not folder:
        raise UndoError("This undo log does not say which folder it belongs to; use new_desktop_log().")
    return Path(folder)


# --- moving without ever overwriting ----------------------------------------

def _reason(exc: BaseException) -> str:
    return "%s: %s" % (type(exc).__name__, getattr(exc, "strerror", None) or exc)


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return bool(a.st_ino) and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _exclusive_move(src: Path, dst: Path, expected: os.stat_result) -> None:
    """Move src to dst; raise FileExistsError, leaving both untouched, if dst already exists.

    A hard link is created first because link() refuses to replace anything; only then is
    the source name removed. If links are impossible the file is copied with an exclusive
    create. shutil.move is never used: it would overwrite a file that appeared a moment ago.
    """
    try:
        try:
            os.link(src, dst, follow_symlinks=False)
        except NotImplementedError:
            os.link(src, dst)
    except FileExistsError:
        raise
    except (OSError, AttributeError, NotImplementedError) as exc:
        linkable = (isinstance(exc, OSError) and (exc.errno in _NO_LINK_ERRNOS or getattr(exc, "winerror", None) == 1))
        if not linkable and not isinstance(exc, (AttributeError, NotImplementedError)):
            raise
        _copy_then_remove(src, dst, expected)
        return
    try:
        # A source swapped for a link in the meantime must not be followed.
        now = os.lstat(dst)
        if not stat.S_ISREG(now.st_mode) or (expected.st_ino and not _same_file(expected, now)):
            raise OSError("The file changed while it was being moved.")
        os.unlink(src)
    except BaseException:
        # Put things back as they were: only drop dst if src is still there.
        if os.path.lexists(src):
            try:
                os.unlink(dst)
            except OSError:
                pass
        raise


def _copy_then_remove(src: Path, dst: Path, expected: os.stat_result) -> None:
    created = False
    try:
        with open(src, "rb") as fin:
            opened = os.fstat(fin.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size != expected.st_size:
                raise OSError("The file changed while it was being moved.")
            with open(dst, "xb") as fout:  # fails if dst exists: never overwrites
                created = True
                shutil.copyfileobj(fin, fout)
                fout.flush()
                os.fsync(fout.fileno())
        if os.lstat(dst).st_size != expected.st_size:
            raise OSError("The copy is not the same size as the original; the original was kept.")
        after = os.lstat(src)
        if after.st_size != expected.st_size or after.st_mtime_ns != expected.st_mtime_ns:
            raise OSError("The file changed while it was being copied; the original was kept.")
        try:
            os.utime(dst, ns=(expected.st_atime_ns, expected.st_mtime_ns))
            shutil.copymode(src, dst)
        except OSError:
            pass  # a drive that cannot keep times or modes still holds a good copy
        os.unlink(src)
    except BaseException:
        if created and os.path.lexists(src):
            try:
                os.unlink(dst)  # remove only what this call created, and only while the original is safe
            except OSError:
                pass
        raise


# --- applying ---------------------------------------------------------------

def _ensure_real_dir(path: Path) -> None:
    try:
        os.mkdir(path)
    except FileExistsError:
        pass
    _check_target_dir(path)


def _move_one(move: Move, entry: dict, planned: os.stat_result, folder: Path,
              cutoff: Optional[float]) -> str:
    """Returns "done" or "skipped"; raises for a real failure."""
    try:
        now = os.lstat(move.src)
    except FileNotFoundError:
        return "skipped"
    if not stat.S_ISREG(now.st_mode):
        return "skipped"
    if (now.st_size, now.st_mtime_ns, now.st_ctime_ns) != (planned.st_size, planned.st_mtime_ns, planned.st_ctime_ns):
        return "skipped"  # somebody is still working on it
    if cutoff is not None and _is_recent(now, cutoff):
        return "skipped"
    sorted_dir = move.dst.parent.parent
    _ensure_real_dir(sorted_dir)
    _ensure_real_dir(move.dst.parent)
    _check_inside(folder, move.dst.parent)
    try:
        _exclusive_move(move.src, move.dst, now)
    except FileExistsError:
        return "skipped"
    try:
        # What undo will compare against: the file as it sits at its new place.
        placed = os.lstat(move.dst)
        entry["size"], entry["mtime_ns"] = placed.st_size, placed.st_mtime_ns
    except OSError:
        pass
    return "done"


def _check_move_shape(move: Move, folder: Path) -> None:
    src, dst = Path(move.src), Path(move.dst)
    norm = os.path.normcase
    ok = (norm(str(src.parent)) == norm(str(folder))
          and norm(str(dst.parent.parent.parent)) == norm(str(folder))
          and ".." not in src.parts and ".." not in dst.parts
          and src.name != "" and dst.name != "")
    if not ok:
        raise SafetyError("A planned move is not <folder>/<name> to <folder>/<Sorted>/<Category>/<name>; "
                          "nothing was moved.")


def apply_moves(moves: List[Move], log: UndoLog, recent_minutes: Optional[int] = None,
                now: Optional[float] = None) -> ApplyResult:
    """Move each file into its place. Pass recent_minutes to also skip files touched within that long
    before the move, so a file saved after the preview is left alone."""
    folder = _log_folder(log)
    if os.path.normcase(str(assert_safe_folder(folder))) != os.path.normcase(str(folder)):
        raise SafetyError("The undo log's folder is not the folder being sorted; nothing was moved.")
    for move in moves:
        _check_move_shape(move, folder)
    cutoff = None if recent_minutes is None else (time.time() if now is None else now) - recent_minutes * 60

    result = ApplyResult()
    pending: List[Tuple[Move, dict, os.stat_result]] = []
    for move in moves:
        try:
            st = os.lstat(move.src)
        except OSError:
            st = None
        if st is None or not stat.S_ISREG(st.st_mode):
            result.skipped += 1
            continue
        log.add({"from": str(move.src), "to": str(move.dst), "size": st.st_size, "mtime_ns": st.st_mtime_ns})
        pending.append((move, log.entries[-1], st))
    # Saved before any file moves: if this fails, nothing has been touched.
    log.save()

    moved: List[dict] = []
    current = 0
    try:
        for current, (move, entry, st) in enumerate(pending):
            try:
                status = _move_one(move, entry, st, folder, cutoff)
            except Exception as exc:  # one bad file must not stop the rest
                result.failed.append((str(move.src), _reason(exc)))
                continue
            if status == "done":
                result.done += 1
                moved.append(entry)
            else:
                result.skipped += 1
    except KeyboardInterrupt:
        # The interrupted file may or may not have arrived; the disk decides.
        if pending and not os.path.lexists(pending[current][0].src) and os.path.lexists(pending[current][0].dst):
            if pending[current][1] not in moved:
                moved.append(pending[current][1])
        log.entries[:] = moved
        log.save()
        raise
    # Only real moves stay in the log, so undo never touches a file that was not moved.
    log.entries[:] = moved
    log.save()
    return result


# --- undo -------------------------------------------------------------------

_ENTRY_KEYS = {"from", "to", "size", "mtime_ns"}


def _norm_path(text: str) -> str:
    return os.path.normcase(text)


def _validate_log(log: UndoLog) -> Path:
    """Check the whole log before anything moves. A log is only a file: it may be old, damaged or hostile."""
    if log.kind != "desktop":
        raise UndoError("This is not a desktop undo log.")
    if getattr(log, "undone", False):
        raise UndoError("This undo log was already used; refusing to run it again.")
    folder_text = log.meta.get("folder") if isinstance(log.meta, dict) else None
    if not isinstance(folder_text, str) or not folder_text:
        raise UndoError("The undo log does not say which folder it belongs to; refusing to use it.")
    folder = Path(folder_text)
    if not folder.is_absolute() or ".." in folder.parts:
        raise UndoError("The undo log's folder is not a full path; refusing to use it.")
    try:
        resolved = assert_safe_folder(folder)
    except SafetyError as exc:
        raise UndoError("The undo log's folder is not safe to use: %s" % exc) from None
    if _norm_path(str(resolved)) != _norm_path(str(folder)):
        raise UndoError("The undo log's folder is now a link or has moved; refusing to use it.")

    for number, entry in enumerate(log.entries, 1):
        where = "entry %d" % number
        if set(entry) != _ENTRY_KEYS:
            raise UndoError("The undo log is damaged (%s has the wrong fields); nothing was moved." % where)
        original, current = entry["from"], entry["to"]
        if not isinstance(original, str) or not isinstance(current, str):
            raise UndoError("The undo log is damaged (%s has a bad path); nothing was moved." % where)
        for key in ("size", "mtime_ns"):
            if type(entry[key]) is not int:
                raise UndoError("The undo log is damaged (%s has a bad %s); nothing was moved." % (where, key))
        if "\0" in original or "\0" in current:
            raise UndoError("The undo log is damaged (%s); nothing was moved." % where)
        src, dst = Path(original), Path(current)
        if not src.is_absolute() or not dst.is_absolute() or ".." in src.parts or ".." in dst.parts:
            raise UndoError("The undo log has a path that is not a plain full path (%s); nothing was moved." % where)
        if not (_norm_path(str(src.parent)) == _norm_path(str(folder))
                and _norm_path(str(dst.parent.parent.parent)) == _norm_path(str(folder))):
            raise UndoError("The undo log points outside the sorted folder (%s); nothing was moved." % where)
        _check_log_destination(folder, dst, where)
    return folder


def _check_log_destination(folder: Path, dst: Path, where: str) -> None:
    category_dir, sorted_dir = dst.parent, dst.parent.parent
    for part in (sorted_dir, category_dir):
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            return  # nothing there to move; the entry will be skipped
        except OSError:
            raise UndoError("Cannot check the undo log (%s); nothing was moved." % where) from None
        if not stat.S_ISDIR(st.st_mode):
            raise UndoError("The undo log goes through a link (%s); nothing was moved." % where)
    try:
        st = os.lstat(dst)
    except FileNotFoundError:
        return
    except OSError:
        raise UndoError("Cannot check the undo log (%s); nothing was moved." % where) from None
    if not stat.S_ISREG(st.st_mode):
        raise UndoError("The undo log names something that is not a plain file (%s); nothing was moved." % where)
    try:
        dst.parent.resolve().relative_to(folder.resolve())
    except (ValueError, OSError, RuntimeError):
        raise UndoError("The undo log leads outside the sorted folder (%s); nothing was moved." % where) from None


def _restore_names(original: Path):
    """'name', then 'name (restored)', 'name (restored 2)'..."""
    yield original
    n = 1
    while True:
        tag = "(restored)" if n == 1 else "(restored %d)" % n
        yield original.with_name("%s %s%s" % (original.stem, tag, original.suffix))
        n += 1


def _remove_if_empty(folder: Path) -> bool:
    try:
        if not _is_real_dir(folder):
            return False
        folder.rmdir()  # rmdir refuses non-empty folders, which is the point
    except OSError:
        return False
    return True


def undo_run(log: UndoLog) -> ApplyResult:
    folder = _validate_log(log)
    result = ApplyResult()
    category_dirs: List[Path] = []
    for entry in log.entries:
        original, current = Path(entry["from"]), Path(entry["to"])
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            result.skipped += 1
            category_dirs.append(current.parent)
            continue
        except OSError as exc:
            result.failed.append((str(current), _reason(exc)))
            continue
        # A different file may sit here now (the log is old, or the user replaced it): leave it.
        if (not stat.S_ISREG(st.st_mode) or st.st_size != entry["size"] or st.st_mtime_ns != entry["mtime_ns"]):
            result.skipped += 1
            continue
        try:
            _check_log_destination(folder, current, "an entry")
            for target in _restore_names(original):
                try:
                    _exclusive_move(current, target, st)
                except FileExistsError:
                    continue  # the spot is taken: try the next name
                break
        except Exception as exc:
            result.failed.append((str(current), _reason(exc)))
            continue
        result.done += 1
        category_dirs.append(current.parent)

    # Layout is <folder>/<Sorted>/<Category>/<file>; only tidy folders of that shape.
    for category_dir in dict.fromkeys(category_dirs):
        _remove_if_empty(category_dir)
        _remove_if_empty(category_dir.parent)
    if not result.failed and not result.skipped:
        try:
            log.mark_undone()
        except UndoError as exc:
            result.failed.append((str(log.path), "Could not mark the undo file as used: %s" % exc))
    return result
