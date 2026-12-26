# manifest.py — Backup manifest: file index, sha256 checksums, completion flag
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""A manifest.json is written LAST when a per-space backup completes.

Its presence with ``"complete": true`` marks the backup as trustworthy (mirrors
the sibling tools' convention), and it records a sha256 for every file so
integrity can be verified later and incomplete backups can be cleaned up safely.
"""

import hashlib
import json
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from confluence_tool.utils import load_json

MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = 1

# A healthy native Confluence XML space export contains these entries; their
# absence in a "valid ZIP" is surfaced as a warning, not a hard failure.
_NATIVE_EXPORT_MARKERS = ("entities.xml", "exportDescriptor.properties")


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    """Return the hex sha256 of a file, read in 1 MiB blocks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _index_files(backup_dir: Path) -> list[dict[str, Any]]:
    """Build a sorted file index (relative path, size, sha256) without the manifest.

    A *.log in here is an attachment: the tool's own log is written next to the
    backup folders, never into one.
    """
    entries: list[dict[str, Any]] = []
    for path in sorted(backup_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(backup_dir).as_posix()
        if rel == MANIFEST_NAME:
            continue
        entries.append({
            "path": rel,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        })
    return entries


def build(
    backup_dir: Path,
    space_key: str,
    *,
    tool_version: str,
    source_site_slug: str = "",
    counts: dict[str, int] | None = None,
    native_export: dict[str, Any] | None = None,
    not_read: list[str] | None = None,
) -> dict[str, Any]:
    """Construct a manifest describing a finished backup directory.

    ``not_read`` lists what Confluence would not hand over. A backup with such
    gaps is finished, but not complete.
    """
    return {
        "schema": SCHEMA_VERSION,
        "tool_version": tool_version,
        "space_key": space_key,
        "source_site_slug": source_site_slug,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "complete": not not_read,
        "not_read": not_read or [],
        "counts": counts or {},
        "native_export": native_export or {"present": False},
        "files": _index_files(backup_dir),
    }


def write(manifest: dict[str, Any], backup_dir: Path) -> Path:
    """Write the manifest to backup_dir/manifest.json and return its path."""
    path = backup_dir / MANIFEST_NAME
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return path


def read(backup_dir: Path) -> dict[str, Any] | None:
    """Read and parse the manifest, or None if missing/corrupt."""
    path = backup_dir / MANIFEST_NAME
    if not path.exists():
        return None
    try:
        man = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return man if isinstance(man, dict) else None


def is_complete(backup_dir: Path) -> bool:
    """True if backup_dir has a manifest flagged complete."""
    man = read(backup_dir)
    return bool(man and man.get("complete"))


def missing(backup_dir: Path, man: dict[str, Any], names: Iterable[str]) -> list[str]:
    """Return those of the named files that the backup had and that are gone now.

    What was not backed up has no file either. Only the manifest tells the two apart.
    """
    listed = {entry.get("path") for entry in man.get("files") or []}
    return [name for name in names if name in listed and not (backup_dir / name).exists()]


def attachment_gap(att_id: str, content_id: str) -> str:
    """Name an attachment file that a backup lacks, always in the same words."""
    return f"file of attachment {att_id} on content {content_id}"


def sum_up_gaps(not_read: Iterable[str]) -> list[str]:
    """Say in a few lines what a backup lacks, and how much of it.

    An entry of ``not_read`` is a file (see ``attachment_gap``), the address of a list,
    such as /api/v2/pages/7/labels, or a part of the space, such as "space labels". Nobody
    knows how long an unread list is, so the pages and blog posts are counted instead.
    """
    names = {"footer-comments": "comments", "inline-comments": "inline comments",
             "byOperation": "restrictions"}
    files = 0
    lists: Counter[str] = Counter()
    others: list[str] = []
    for gap in not_read:
        if gap.startswith("/"):
            name = gap.rsplit("/", 1)[1]
            lists[names.get(name, name)] += 1
        elif gap.startswith("file of attachment "):
            files += 1
        else:
            others.append(gap)
    return [
        *([f"{files} attachment(s)"] if files else []),
        *(f"{name} of {count} page(s) or blog post(s)" for name, count in sorted(lists.items())),
        *sorted(others),
    ]


def validate(backup_dir: Path) -> tuple[bool, list[str]]:
    """Check that a backup is whole and can be read.

    Every file has to fit its recorded size + sha256, every JSON file has to be
    readable, and every attachment in the index needs its file. A checksum alone
    proves only that a file is what the backup wrote, not that it is of any use.

    Returns (ok, issues). A missing manifest and an incomplete flag are issues, too.
    A JSON file that can be repaired while reading is none; ``load_json`` logs it.
    """
    man = read(backup_dir)
    if not man:
        return False, ["No manifest found: backup incomplete or missing"]

    issues: list[str] = []
    not_read = man.get("not_read", [])
    if not man.get("complete"):
        issues.append("manifest is marked incomplete")
    issues.extend(f"not read during the backup: {what}" for what in not_read)

    attachments: list[dict[str, Any]] = []
    bad_files: list[str] = []
    for entry in man.get("files", []):
        rel = entry.get("path", "")
        target = backup_dir / rel
        problem = ""
        if not target.exists():
            problem = f"missing file: {rel}"
        elif target.stat().st_size != entry.get("size"):
            problem = f"size mismatch: {rel}"
        elif sha256_file(target) != entry.get("sha256"):
            problem = f"sha256 mismatch (corrupt): {rel}"
        elif rel.endswith(".json") and not rel.startswith("attachments/"):
            try:
                content = load_json(str(target))
                if rel == "attachments.json":
                    attachments = content
            except (ValueError, OSError) as exc:
                problem = f"not readable as JSON: {rel} ({exc})"
        if problem:
            issues.append(problem)
            bad_files.append(rel)

    # "attachments/1/att7_a.pdf" -> "attachments/1/att7"
    reported = {rel.split("_", 1)[0] for rel in bad_files}
    for record in attachments:
        att = record.get("attachment", {})
        att_id, content_id = str(att.get("id", "")), str(record.get("contentId"))
        gap = attachment_gap(att_id, content_id)
        if gap in not_read or f"attachments/{content_id}/{att_id}" in reported:
            continue
        file = next((backup_dir / "attachments" / content_id).glob(f"{att_id}_*"), None)
        size = att.get("fileSize")
        if file is None:
            issues.append(f"missing {gap}")
        elif size and file.stat().st_size != size:
            issues.append(
                f"{file.stat().st_size} bytes instead of the {size} that Confluence reported: "
                f"{file.relative_to(backup_dir).as_posix()}"
            )

    return (not issues), issues


def verify_native_zip(zip_path: Path) -> tuple[bool, str]:
    """Sanity-check a native XML export ZIP before trusting it.

    ok=False means the file is clearly not a usable export (not a ZIP / empty /
    corrupt). ok=True with a "WARNING:"-prefixed message means it is a valid ZIP
    but is missing the entries a space import expects.
    """
    if not zipfile.is_zipfile(zip_path):
        head = b""
        try:
            head = zip_path.read_bytes()[:80]
        except OSError:
            pass
        return False, (
            f"not a ZIP (starts with {head!r}), likely an HTML error/login page "
            "or a truncated download, not a space export"
        )
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            bad = zf.testzip()
    except zipfile.BadZipFile as exc:
        return False, f"corrupt ZIP: {exc}"
    if bad is not None:
        return False, f"corrupt entry in ZIP: {bad}"
    if not names:
        return False, "ZIP is empty"

    basenames = {n.rsplit("/", 1)[-1] for n in names}
    missing = [m for m in _NATIVE_EXPORT_MARKERS if m not in basenames]
    if missing:
        return True, (
            f"WARNING: valid ZIP but missing expected entries {missing} among "
            f"{len(names)} entries; verify it imports before relying on it"
        )
    return True, f"valid native export ({len(names)} entries)"
