"""Directory → account mappings for `cswap run` auto-resolution.

Maps a normalized absolute directory path to a stored account identity
(email + organizationUuid). `cswap run` with no account argument resolves the
current working directory to the nearest mapped ancestor and launches that
account in session mode.

Persisted to ``<backup_dir>/mappings.json``. Identity is stored as the stable
(email, organizationUuid) composite rather than the slot number, since slot
numbers are reused when accounts are removed and re-added. This module is
deliberately decoupled from ``switcher`` (it never imports it): callers resolve
an entry's (email, org) to a live slot via the switcher themselves.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unicodedata
from pathlib import Path

from claude_swap.fsutil import replace_with_retry
from claude_swap.models import get_timestamp

SCHEMA_VERSION = 1


def normalize_path(p: str | Path) -> str:
    """Normalize a path to a stable, comparable mapping key.

    Expands ``~``, makes the path absolute, and resolves symlinks. On macOS the
    stored directory name is used, so a case or Unicode-normalization variant
    of the same directory is one key (``Path.resolve`` keeps the spelling you
    typed). ``os.path.normcase`` folds case on Windows.
    """
    resolved = Path(p).expanduser().resolve()
    if sys.platform == "darwin":
        resolved = _darwin_stored_path(resolved)
    return os.path.normcase(str(resolved))


def _darwin_stored_path(resolved: Path) -> Path:
    # ponytail: listdir per component. getattrlist if map/run shows up in a profile.
    current = Path(resolved.anchor)
    for part in resolved.parts[1:]:
        current = current / _stored_component(current, part)
    return current


def _stored_component(directory: Path, name: str) -> str:
    try:
        names = os.listdir(directory)
    except OSError:
        return name
    if name in names:
        return name
    want = unicodedata.normalize("NFC", name).casefold()
    hits = [
        entry
        for entry in names
        if unicodedata.normalize("NFC", entry).casefold() == want
    ]
    if len(hits) == 1:
        return hits[0]
    return name


class MappingStore:
    """Reads and writes ``<backup_dir>/mappings.json``."""

    def __init__(self, backup_dir: Path):
        self.path = Path(backup_dir) / "mappings.json"

    def load(self) -> dict[str, dict]:
        """Return the normalized-path → entry map (empty on missing/corrupt)."""
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            return {}
        if not isinstance(data, dict):
            return {}
        mappings = data.get("mappings", {})
        if not isinstance(mappings, dict):
            return {}
        normalized: dict[str, dict] = {}
        for key, entry in mappings.items():
            if not isinstance(entry, dict):
                continue
            try:
                key = normalize_path(key)
            except (OSError, ValueError):
                pass
            normalized[key] = entry
        return normalized

    def all(self) -> dict[str, dict]:
        """Public alias for the full mapping table."""
        return self.load()

    def get(self, path: str | Path) -> dict | None:
        """Exact-match lookup for a normalized path (no ancestor walk)."""
        return self.load().get(normalize_path(path))

    def set(self, path: str | Path, email: str, org_uuid: str) -> None:
        """Upsert a mapping for ``path`` and persist atomically."""
        mappings = self.load()
        mappings[normalize_path(path)] = {
            "email": email,
            "organizationUuid": org_uuid or "",
            "added": get_timestamp(),
        }
        self._write(mappings)

    def remove(self, path: str | Path) -> bool:
        """Delete the mapping for ``path``; return whether one was removed."""
        mappings = self.load()
        if mappings.pop(normalize_path(path), None) is None:
            return False
        self._write(mappings)
        return True

    def prune_account(self, email: str, org_uuid: str) -> int:
        """Drop every mapping pointing at (email, org_uuid). Return count removed."""
        mappings = self.load()
        org = org_uuid or ""
        doomed = [
            key
            for key, entry in mappings.items()
            if entry.get("email") == email
            and (entry.get("organizationUuid", "") or "") == org
        ]
        for key in doomed:
            del mappings[key]
        if doomed:
            self._write(mappings)
        return len(doomed)

    def resolve(self, cwd: str | Path) -> tuple[str, dict] | None:
        """Return (key, entry) of the longest mapped ancestor of ``cwd``.

        A mapping matches when its directory equals ``cwd`` or is an ancestor
        of it. The most specific (longest path) match wins, so nested folders
        inherit the closest mapping. All candidates lie on the single
        root→cwd chain, so the longest key string is the deepest match.
        """
        target = Path(normalize_path(cwd))
        best: tuple[str, dict] | None = None
        best_len = -1
        for key, entry in self.load().items():
            candidate = Path(key)
            if candidate == target or candidate in target.parents:
                if len(key) > best_len:
                    best = (key, entry)
                    best_len = len(key)
        return best

    def _write(self, mappings: dict[str, dict]) -> None:
        """Atomically write the mappings file (tempfile + os.replace)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(self.path.parent, 0o700)
        payload = json.dumps(
            {"schemaVersion": SCHEMA_VERSION, "mappings": mappings}, indent=2
        )
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".mappings-", suffix=".tmp"
        )
        try:
            if sys.platform != "win32":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            replace_with_retry(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
