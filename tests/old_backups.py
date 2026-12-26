# old_backups.py — Rebuild what earlier versions of the tool left on disk
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""Files as versions before 1.0.3 wrote them. Those backups have to stay usable."""

import json
from pathlib import Path
from typing import Any

from confluence_tool import manifest


def write_like_1_0_2(path: Path, items: list[Any]) -> None:
    """Write a JSON array with the line breaks that broke texts in two."""
    blocks = [
        "\n".join("  " + line for line in
                  json.dumps(item, ensure_ascii=False, indent=2).splitlines())
        for item in items
    ]
    path.write_text("[\n" + ",\n".join(blocks) + "\n]\n", encoding="utf-8")


def as_made_by_1_0_2(folder: str) -> None:
    """Turn a finished backup into what 1.0.2 would have made of the same space."""
    root = Path(folder)
    for name in ("pages.json", "blogposts.json", "attachments.json", "labels.json",
                 "restrictions.json", "comments/footer.json", "comments/inline.json",
                 "properties/content_properties.json"):
        write_like_1_0_2(root / name, json.loads((root / name).read_text(encoding="utf-8")))
    old = manifest.read(root)
    new = manifest.build(root, old["space_key"], tool_version="1.0.2", counts=old["counts"])
    # It called every backup complete and had no list of what is missing.
    del new["not_read"]
    # An attached *.log passed for a log of the tool and was not listed.
    new["files"] = [entry for entry in new["files"] if not entry["path"].endswith(".log")]
    manifest.write(new, root)
