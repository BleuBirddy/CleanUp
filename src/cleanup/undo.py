# SPDX-License-Identifier: GPL-3.0-or-later
"""Undo logs: a JSON file listing every change a run made, so it can be reversed."""
from __future__ import annotations

import json
import os
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

_VERSION = 1
_KINDS = ("desktop", "mail")

# Paths handed out but not saved yet, so two logs made in the same second get different names.
_reserved: Set[Path] = set()


class UndoError(Exception):
    """The undo log could not be created, saved or read."""


class UndoLog:
    def __init__(self, kind: str, directory: Path, created: Optional[datetime] = None,
                 meta: Optional[Dict[str, Any]] = None) -> None:
        if kind not in _KINDS:
            raise UndoError("Undo log kind must be 'desktop' or 'mail', not %r." % (kind,))
        self.kind = kind
        self.created = created if created is not None else datetime.now().astimezone()
        self.entries: List[Dict[str, Any]] = []
        self.meta: Dict[str, Any] = dict(meta) if meta else {}
        self.undone = False
        self._saved = False  # until the first save the file name is only a guess
        directory = Path(directory)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise UndoError("Cannot create the undo folder %s: %s" % (directory, exc.strerror or exc)) from None
        self.path = self._free_path(directory)

    def _free_path(self, directory: Path) -> Path:
        # The random part keeps two programs started in the same second from picking the same name.
        stem = "%s-%s" % (self.kind, self.created.strftime("%Y%m%d-%H%M%S"))
        while True:
            path = directory / ("%s-%s.json" % (stem, secrets.token_hex(2)))
            if not path.exists() and path not in _reserved:
                _reserved.add(path)
                return path

    def add(self, entry: Dict[str, Any]) -> None:
        if not isinstance(entry, dict):
            raise UndoError("An undo entry must be a dict.")
        try:
            json.dumps(entry)
        except (TypeError, ValueError) as exc:
            raise UndoError("Undo entry cannot be written as JSON: %s" % exc) from None
        self.entries.append(dict(entry))

    def save(self) -> Path:
        """Write the whole log to a temp file in the same folder, then swap it in."""
        data = {
            "version": _VERSION,
            "kind": self.kind,
            "created": self.created.isoformat(),
            "meta": self.meta,
            "entries": self.entries,
        }
        if self.undone:
            data["undone"] = True
        if not self._saved and os.path.lexists(self.path):
            # Another program took this name since it was picked: never replace its log.
            self.path = self._free_path(self.path.parent)
        tmp_name = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), prefix=".undo-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except (OSError, TypeError, ValueError) as exc:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise UndoError("Cannot save the undo log %s: %s" % (self.path, getattr(exc, "strerror", None) or exc)) from None
        _reserved.discard(self.path)
        self._saved = True
        return self.path

    def mark_undone(self) -> None:
        """Record that this log has been reversed, so replaying it is refused."""
        self.undone = True
        self.save()

    @classmethod
    def load(cls, path: Path) -> "UndoLog":
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise UndoError("Cannot read the undo log %s: %s" % (path, exc.strerror or exc)) from None
        except (ValueError, RecursionError):
            raise UndoError("The undo log %s is not valid JSON." % path) from None
        if not isinstance(data, dict):
            raise UndoError("The undo log %s is not an undo log." % path)
        version = data.get("version")
        if type(version) is not int or version != _VERSION:
            raise UndoError("The undo log %s has an unknown version (%r)." % (path, version))
        kind = data.get("kind")
        if kind not in _KINDS:
            raise UndoError("The undo log %s has an unknown kind (%r)." % (path, kind))
        entries = data.get("entries")
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise UndoError("The undo log %s has a damaged entries list." % path)
        meta = data.get("meta", {})
        if not isinstance(meta, dict):
            raise UndoError("The undo log %s has damaged meta data." % path)
        undone = data.get("undone", False)
        if type(undone) is not bool:
            raise UndoError("The undo log %s has a damaged undone marker." % path)
        try:
            created = datetime.fromisoformat(data.get("created"))
        except (TypeError, ValueError):
            raise UndoError("The undo log %s has no valid creation time." % path) from None
        log = cls.__new__(cls)
        log.kind = kind
        log.created = created
        log.entries = entries
        log.meta = meta
        log.undone = undone
        log._saved = True
        log.path = path
        return log
