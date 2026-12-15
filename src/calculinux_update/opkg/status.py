"""Helpers for working with opkg status-format files."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Set

__all__ = [
    "StatusEntry",
    "entry_is_removed",
    "load_status_entries",
    "load_status_index",
    "load_package_names",
    "write_status_entries",
    "filter_entries",
]


@dataclass(slots=True)
class StatusEntry:
    """Represents a single paragraph in an opkg status file."""

    name: str
    raw: str


def _iter_paragraphs(text: str) -> Iterator[str]:
    paragraph: List[str] = []
    for line in text.splitlines():
        if line.strip() == "":
            if paragraph:
                yield "\n".join(paragraph).rstrip() + "\n"
                paragraph = []
            continue
        paragraph.append(line.rstrip("\n"))
    if paragraph:
        yield "\n".join(paragraph).rstrip() + "\n"


def load_status_entries(path: Path) -> List[StatusEntry]:
    """Load all entries from an opkg status-style file."""

    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="ignore")
    entries: List[StatusEntry] = []
    for paragraph in _iter_paragraphs(text):
        name = _extract_package(paragraph)
        if not name:
            continue
        entries.append(StatusEntry(name=name, raw=paragraph + "\n\n"))
    return entries


def load_status_index(path: Path) -> Dict[str, StatusEntry]:
    """Load status entries keyed by package name."""

    return {entry.name: entry for entry in load_status_entries(path)}


def load_package_names(path: Path) -> Set[str]:
    """Convenience helper returning only the package names from a status file."""

    return set(load_status_index(path).keys())


def write_status_entries(path: Path, entries: Iterable[StatusEntry]) -> None:
    """Atomically rewrite a status file from the provided entries.

    A partial truncate/rewrite would lose every package journal entry, so
    materialize the full contents in a sibling temp file and rename it over
    the status file.
    """

    content = "".join(entry.raw.rstrip() + "\n\n" for entry in entries)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            os.fchmod(fh.fileno(), mode)
            fh.flush()
            os.fsync(fh.fileno())
        Path(temp_name).replace(path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def filter_entries(entries: Iterable[StatusEntry], keep_names: Iterable[str]) -> List[StatusEntry]:
    """Return only entries whose name exists in *keep_names*."""

    keep = set(keep_names)
    return [entry for entry in entries if entry.name in keep]


def _extract_package(paragraph: str) -> str:
    for line in paragraph.splitlines():
        if line.startswith("Package: "):
            return line.split(": ", 1)[1].strip()
    return ""


def entry_is_removed(entry: StatusEntry) -> bool:
    """True for a status paragraph that records a removal, not an install.

    opkg journals the removal of a base-image package into the writable
    status file as an entry whose state is ``not-installed``. Such entries
    are tombstones marking the package removed; they must not be mistaken
    for installed overlay packages during reconciliation.
    """
    for line in entry.raw.splitlines():
        if line.startswith("Status:"):
            fields = line.split()
            return len(fields) >= 4 and fields[3] == "not-installed"
    return False
