# export.py — CSV export and backup statistics/analysis
# Author: David Malko
# Date: 2026-12-25
# Version: 1.0.3

"""Turn a backup directory into shareable CSVs and compute summary statistics
for inspection. Read-only: never mutates a backup.
"""

import csv
import logging
import os
from collections import Counter
from pathlib import Path
from typing import IO, Any

from confluence_tool import manifest
from confluence_tool.utils import (
    dir_size_bytes,
    format_size,
    load_json,
    storage_to_text,
)

logger = logging.getLogger("confluence_tool")


# The files that the CSVs are made of.
EXPORTED_FILES = (
    "pages.json", "blogposts.json", "comments/footer.json", "comments/inline.json",
    "attachments.json",
)


class ExportError(Exception):
    """A backup can't be exported or inspected; the message tells the user why."""


def _body_preview(content: dict[str, Any], limit: int = 200) -> str:
    """Best-effort plain-text preview of a page/blog/comment body."""
    body = content.get("body") or {}
    for fmt in ("storage", "view", "atlas_doc_format"):
        value = (body.get(fmt) or {}).get("value")
        if value:
            return storage_to_text(value, limit)
    return ""


def _load(backup_dir: str, name: str, default: Any) -> Any:
    """Read a file of a backup; what was not backed up has none."""
    path = os.path.join(backup_dir, name)
    if not os.path.exists(path):
        return default
    try:
        return load_json(path)
    except (ValueError, OSError) as exc:
        raise ExportError(f"can't read {name} in the backup: {exc}") from exc


def export_backup_to_csv(backup_dir: str, out_dir: str | None = None) -> dict[str, int]:
    """Write pages.csv, blogposts.csv, comments.csv and attachments.csv.

    Args:
        backup_dir: A completed backup directory.
        out_dir: Where to write CSVs (default: ``<backup_dir>/csv_export``).

    Returns:
        Mapping of CSV filename -> number of data rows written.

    Raises:
        ExportError: If the folder holds no finished backup or a file in it is
            damaged or gone. Nothing is written then.
    """
    man = manifest.read(Path(backup_dir))
    if man is None:
        raise ExportError(f"no readable manifest.json in {backup_dir}; not a finished backup.")
    if missing := manifest.missing(Path(backup_dir), man, EXPORTED_FILES):
        raise ExportError(f"the backup folder lacks {', '.join(missing)}. Copy it again.")
    pages = _load(backup_dir, "pages.json", [])
    blogposts = _load(backup_dir, "blogposts.json", [])
    footer = _load(backup_dir, os.path.join("comments", "footer.json"), [])
    inline = _load(backup_dir, os.path.join("comments", "inline.json"), [])
    attachments = _load(backup_dir, "attachments.json", [])

    out_dir = out_dir or os.path.join(backup_dir, "csv_export")
    os.makedirs(out_dir, exist_ok=True)
    written: dict[str, int] = {}
    written["pages.csv"] = _write_content_csv(
        os.path.join(out_dir, "pages.csv"), pages, include_parent=True
    )
    written["blogposts.csv"] = _write_content_csv(
        os.path.join(out_dir, "blogposts.csv"), blogposts, include_parent=False
    )
    written["comments.csv"] = _write_comments_csv(out_dir, footer, inline)
    written["attachments.csv"] = _write_attachments_csv(out_dir, attachments)
    return written


def _open_csv(path: str) -> IO[str]:
    """Open a CSV file for writing.

    "replace" because half an emoji (an unpaired surrogate) can't be stored as UTF-8.
    """
    return open(path, "w", encoding="utf-8", errors="replace", newline="")


def _write_content_csv(
    path: str, items: list[dict[str, Any]], *, include_parent: bool
) -> int:
    headers = ["ID", "Title", "Status", "Version", "AuthorId", "CreatedAt"]
    if include_parent:
        headers.insert(2, "ParentID")
    headers.append("BodyPreview")

    with _open_csv(path) as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for item in items:
            row = [
                item.get("id", ""),
                item.get("title", ""),
                item.get("status", ""),
                (item.get("version") or {}).get("number", ""),
                item.get("authorId", "") or (item.get("version") or {}).get("authorId", ""),
                item.get("createdAt", ""),
            ]
            if include_parent:
                row.insert(2, item.get("parentId", "") or "")
            row.append(_body_preview(item))
            writer.writerow(row)
    return len(items)


def _write_comments_csv(
    out_dir: str, footer: list[dict[str, Any]], inline: list[dict[str, Any]]
) -> int:
    rows = 0
    with _open_csv(os.path.join(out_dir, "comments.csv")) as f:
        writer = csv.writer(f)
        writer.writerow(["ContentID", "ContentType", "Kind", "CommentID", "BodyPreview"])
        for kind, records in (("footer", footer), ("inline", inline)):
            for rec in records:
                comment = rec.get("comment", {})
                writer.writerow([
                    rec.get("contentId", ""),
                    rec.get("contentType", ""),
                    kind,
                    comment.get("id", ""),
                    _body_preview(comment),
                ])
                rows += 1
    return rows


def _write_attachments_csv(out_dir: str, records: list[dict[str, Any]]) -> int:
    with _open_csv(os.path.join(out_dir, "attachments.csv")) as f:
        writer = csv.writer(f)
        writer.writerow(["ContentID", "ContentType", "AttachmentID", "Filename",
                         "MediaType", "FileSize"])
        for rec in records:
            att = rec.get("attachment", {})
            writer.writerow([
                rec.get("contentId", ""),
                rec.get("contentType", ""),
                att.get("id", ""),
                att.get("title", ""),
                att.get("mediaType", ""),
                att.get("fileSize", ""),
            ])
    return len(records)


def get_backup_statistics(backup_dir: str) -> dict[str, Any]:
    """Compute counts, page-status breakdown, and disk size for a backup.

    Raises:
        ExportError: If pages.json is damaged.
    """
    man = manifest.read(Path(backup_dir)) or {}
    pages = _load(backup_dir, "pages.json", [])
    status_breakdown = Counter(p.get("status", "unknown") for p in pages)

    return {
        "space_key": man.get("space_key", "?"),
        "created": man.get("created_utc", ""),
        "complete": bool(man.get("complete")),
        "counts": man.get("counts", {}),
        "page_status_breakdown": dict(status_breakdown),
        "native_export": man.get("native_export", {"present": False}),
        "size_bytes": dir_size_bytes(backup_dir),
        "size_human": format_size(dir_size_bytes(backup_dir)),
    }
