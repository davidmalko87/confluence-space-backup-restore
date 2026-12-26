# macros.py — Remap content-ID references in page bodies after restore
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""On restore, every page/blog post gets a NEW numeric content ID. Any body
that references an OLD ID (links, include/excerpt-include macros, ID-rooted
children-display / page-tree) would break. This module rewrites those ID
references from the tool's old->new map, in a second pass once all new IDs exist.

Scope & honesty: the robust, safe target is the ``ri:content-id`` attribute used
by ``<ri:page>`` / ``<ri:blog-post>`` references (covers the large majority of
ID-based links and include macros), and links that hold the address of a page of
the same space. Numeric-only macro parameters (e.g. a raw
``<ac:parameter ac:name="pageId">123</ac:parameter>``) are NOT auto-rewritten —
blindly replacing bare numbers risks corrupting unrelated content — but their
presence is reported so the operator knows to check those macros.
"""

import json
import re
from collections.abc import Collection
from typing import Any, NamedTuple

# ri:content-id="12345" inside <ri:page>/<ri:blog-post> references.
_RI_CONTENT_ID_RE = re.compile(r'(ri:content-id=")(\d+)(")')

# ri:space-key="SPACEKEY" — Confluence Cloud stores page links by title, and a
# link that points back into its OWN space carries the source space key. On
# restore into a different key, only that source key is rewritten to the target;
# links to other spaces are left untouched.
_RI_SPACE_KEY_RE = re.compile(r'(ri:space-key=")([^"]+)(")')

# The address of a page, with or without the site in front. The editor stores links to
# pages by title, but bodies written by scripts keep the address, and atlas_doc_format
# has nothing else.
_PAGE_ADDRESS_RE = re.compile(
    r"(?P<site>https?://(?P<host>[^/?#]+))?/wiki/"
    r"(?:spaces/(?P<key>[^/?#]+)/pages/(?P<id>\d+)"
    r"|pages/viewpage\.action\?(?:[^#]*[&;])?pageId=(?P<page_id>\d+))"
)
_HREF_RE = re.compile(r'(\shref=")([^"]+)(")')

# Structured-macro names that commonly embed a page/content ID and may need a
# manual look if an unmapped ID remains. Used for reporting only.
ID_BEARING_MACROS = (
    "include",
    "excerpt-include",
    "children",
    "pagetree",
    "detailssummary",
)
_MACRO_NAME_RE = re.compile(r'ac:name="([^"]+)"')


class PageMove(NamedTuple):
    """From where to where the pages of a backup go, for links that hold an address."""

    source_site: str  # as in the manifest: the first part of the host name
    source_key: str
    source_ids: Collection[str]  # everything that is in the backup
    target_origin: str
    target_key: str


def _remap_address(address: str, id_map: dict[str, str], move: PageMove) -> tuple[str, str]:
    """Point the address of a backed-up page to the restored one.

    Returns:
        (new_address, missing): ``missing`` is the old ID of a page that is in the
        backup but not restored yet, otherwise empty. Any other address stays as it is.
    """
    match = _PAGE_ADDRESS_RE.match(address)
    if not match:
        return address, ""
    old_id = match["id"] or match["page_id"]
    if (
        old_id not in move.source_ids
        or (match["host"] and match["host"].split(".")[0] != move.source_site)
        or (match["key"] and match["key"].upper() != move.source_key.upper())
    ):
        return address, ""
    new_id = id_map.get(old_id)
    if new_id is None:
        return address, old_id
    site = move.target_origin if match["site"] else ""
    if match["key"]:
        start = f"{site}/wiki/spaces/{move.target_key}/pages/"
    else:
        start = site + address[len(match["site"] or ""):match.start("page_id")]
    return start + new_id + address[match.end():], ""


def remap_storage(
    storage: str,
    id_map: dict[str, str],
    space_key_map: dict[str, str] | None = None,
    move: PageMove | None = None,
) -> tuple[str, set[str]]:
    """Rewrite ri:content-id and (source) ri:space-key references in a body.

    Args:
        storage: The storage-format (XHTML) body.
        id_map: old content ID -> new content ID (strings).
        space_key_map: old space key -> new space key. Only keys present in the
            map are rewritten (typically just the source space's own key);
            references to other spaces are left untouched.
        move: If given, links with the address of a backed-up page are rewritten, too.

    Returns:
        (new_storage, unmapped) where ``unmapped`` is the set of old content IDs
        that were referenced but have no mapping (left as-is and broken until the
        referenced content is also restored).
    """
    if not storage:
        return storage, set()

    unmapped: set[str] = set()

    def _sub_id(match: re.Match[str]) -> str:
        old_id = match.group(2)
        new_id = id_map.get(old_id)
        if new_id is None:
            unmapped.add(old_id)
            return match.group(0)
        return f"{match.group(1)}{new_id}{match.group(3)}"

    out = _RI_CONTENT_ID_RE.sub(_sub_id, storage)

    if space_key_map:
        def _sub_key(match: re.Match[str]) -> str:
            old_key = match.group(2)
            new_key = space_key_map.get(old_key)
            return f"{match.group(1)}{new_key}{match.group(3)}" if new_key else match.group(0)

        out = _RI_SPACE_KEY_RE.sub(_sub_key, out)

    if move:
        def _sub_address(match: re.Match[str]) -> str:
            address, missing = _remap_address(match.group(2), id_map, move)
            unmapped.update({missing} - {""})
            return f"{match.group(1)}{address}{match.group(3)}"

        out = _HREF_RE.sub(_sub_address, out)

    return out, unmapped


def remap_adf(
    adf: str, id_map: dict[str, str], move: PageMove | None = None,
) -> tuple[str, set[str]]:
    """Best-effort ID remap for an atlas_doc_format (ADF JSON) body.

    Walks the JSON and replaces string values under common content-ID keys
    (``contentId``, ``content-id``) when present in the map, and the addresses of
    backed-up pages in links and cards if ``move`` is given. ADF round-trips are
    inherently lossier for legacy macros; storage format is recommended.
    """
    if not adf:
        return adf, set()
    try:
        doc = json.loads(adf)
    except (ValueError, TypeError):
        return adf, set()

    unmapped: set[str] = set()
    id_keys = {"contentId", "content-id"}

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            new: dict[str, Any] = {}
            for key, value in node.items():
                if key in id_keys and isinstance(value, str) and value.isdigit():
                    mapped = id_map.get(value)
                    if mapped is None:
                        unmapped.add(value)
                        new[key] = value
                    else:
                        new[key] = mapped
                elif move and key in ("href", "url") and isinstance(value, str):
                    new[key], missing = _remap_address(value, id_map, move)
                    unmapped.update({missing} - {""})
                else:
                    new[key] = _walk(value)
            return new
        if isinstance(node, list):
            return [_walk(item) for item in node]
        return node

    new_doc = _walk(doc)
    # Same content, same text: dumping it again would change the spacing and
    # make every page look rewritten.
    return (adf if new_doc == doc else json.dumps(new_doc, ensure_ascii=False)), unmapped


def remap_body(
    value: str,
    representation: str,
    id_map: dict[str, str],
    space_key_map: dict[str, str] | None = None,
    move: PageMove | None = None,
) -> tuple[str, set[str]]:
    """Dispatch ID/space-key/address remapping by body representation (storage or ADF).

    Space-key remapping applies to storage format only (ADF page references are
    content-ID based).
    """
    if representation == "atlas_doc_format":
        return remap_adf(value, id_map, move)
    return remap_storage(value, id_map, space_key_map, move)


def body_has_content_ids(value: str, representation: str) -> bool:
    """True if a body references any content ID (so a second-pass PUT is needed)."""
    if not value:
        return False
    if representation == "atlas_doc_format":
        return '"contentId"' in value or '"content-id"' in value
    return bool(_RI_CONTENT_ID_RE.search(value))


def scan_id_macros(storage: str) -> set[str]:
    """Return the set of ID-bearing macro names present in a storage body.

    Reporting aid: lets restore warn that a page uses e.g. include/pagetree
    macros, which the operator may want to verify after an ID remap.
    """
    if not storage:
        return set()
    found: set[str] = set()
    for name in _MACRO_NAME_RE.findall(storage):
        if name in ID_BEARING_MACROS:
            found.add(name)
    return found
