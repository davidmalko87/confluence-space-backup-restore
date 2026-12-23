# progress.py — Resumability and state tracking for restore
# Author: David Malko
# Date: 2026-05-27
# Version: 1.0.0

"""ProgressTracker persists restore state across runs so an interrupted restore
can resume without duplicating work.

It maintains, in the backup directory:
- id_maps.json        : old->new ID maps per kind (pages, blogposts)
- restore_progress.json : the target space and the finished items per phase
- user_cache.json     : accountId -> display name cache

State is written immediately after every change, so a crash loses at most the
in-flight item. In dry-run mode nothing is written to disk.
"""

import logging
import os
from typing import Any

from confluence_tool.utils import load_json, save_json

logger = logging.getLogger("confluence_tool")


class RestoreError(Exception):
    """A restore can't start or go on; the message tells the user why."""


class ProgressTracker:
    """Tracks restore progress for resumability."""

    def __init__(self, backup_dir: str, *, dry_run: bool = False) -> None:
        self.backup_dir = backup_dir
        self._dry_run = dry_run
        self._id_maps_path = os.path.join(backup_dir, "id_maps.json")
        self._progress_path = os.path.join(backup_dir, "restore_progress.json")
        self._user_cache_path = os.path.join(backup_dir, "user_cache.json")

        if dry_run:
            self._id_maps: dict[str, dict[str, str]] = {}
            self._progress: dict[str, Any] = {}
            self._user_cache: dict[str, str | None] = {}
        else:
            self._id_maps = self._load_state(self._id_maps_path)
            self._progress = self._load_state(self._progress_path)
            self._user_cache = self._load_or_empty(self._user_cache_path)
        # The same items as sets: a second run looks up every single one.
        self._done = {
            phase: set(items) for phase, items in self._progress.get("items", {}).items()
        }

    # ------------------------------------------------------------------
    # Target space
    # ------------------------------------------------------------------

    @property
    def target_space_id(self) -> str | None:
        """Id of the space this state belongs to (not recorded before 1.0.3)."""
        return self._progress.get("target_space_id")

    def set_target_space(self, space_id: str) -> None:
        """Record the space that is being restored into and persist."""
        if self.target_space_id != space_id:
            self._progress["target_space_id"] = space_id
            self._save_progress()

    # ------------------------------------------------------------------
    # ID maps (old content ID -> new content ID), keyed by kind
    # ------------------------------------------------------------------

    def map_id(self, kind: str, old_id: str, new_id: str) -> None:
        """Record an old->new ID mapping for a kind and persist immediately."""
        self._id_maps.setdefault(kind, {})[str(old_id)] = str(new_id)
        if not self._dry_run:
            save_json(self._id_maps, self._id_maps_path)

    def get_new_id(self, kind: str, old_id: str) -> str | None:
        """Return the new ID for an old ID of the given kind, or None."""
        return self._id_maps.get(kind, {}).get(str(old_id))

    def is_mapped(self, kind: str, old_id: str) -> bool:
        """True if an old ID of the given kind has already been created."""
        return str(old_id) in self._id_maps.get(kind, {})

    def id_map(self, kind: str) -> dict[str, str]:
        """Return the full old->new map for a kind (empty dict if none)."""
        return dict(self._id_maps.get(kind, {}))

    def combined_content_map(self) -> dict[str, str]:
        """Merge page + blogpost maps for body/macro ID remapping."""
        merged: dict[str, str] = {}
        merged.update(self._id_maps.get("pages", {}))
        merged.update(self._id_maps.get("blogposts", {}))
        return merged

    # ------------------------------------------------------------------
    # Per-item tracking within a phase
    #
    # Only items are recorded, never "this phase is complete": versions before
    # 1.0.3 did that, and then skipped the labels, comments and restrictions of
    # a page that could only be created by a later run.
    # ------------------------------------------------------------------

    def mark_item_done(self, phase: str, item_id: str) -> None:
        """Mark a specific item within a phase as done and persist."""
        if self.is_item_done(phase, item_id):
            return
        self._done.setdefault(phase, set()).add(str(item_id))
        items = self._progress.setdefault("items", {})
        items.setdefault(phase, []).append(str(item_id))
        self._save_progress()

    def is_item_done(self, phase: str, item_id: str) -> bool:
        """True if a specific item was already processed in this phase."""
        return str(item_id) in self._done.get(phase, ())

    # ------------------------------------------------------------------
    # User cache (accountId -> display name)
    # ------------------------------------------------------------------

    def cache_user(self, key: str, name: str | None) -> None:
        """Cache a user lookup result (name may be None = not found)."""
        self._user_cache[key] = name
        if not self._dry_run:
            save_json(self._user_cache, self._user_cache_path)

    def get_cached_user(self, key: str) -> tuple[bool, str | None]:
        """Return (found, name). found is True even when name is None."""
        if key in self._user_cache:
            return True, self._user_cache[key]
        return False, None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _save_progress(self) -> None:
        if not self._dry_run:
            save_json(self._progress, self._progress_path)

    @staticmethod
    def _load_state(path: str) -> dict:
        """Load a state file, or return an empty dict if there is none yet.

        A damaged file stops the restore: starting over without it would fail
        on every existing page title and create every comment a second time.
        """
        if not os.path.exists(path):
            return {}
        try:
            return load_json(path)
        except ValueError as exc:
            raise RestoreError(
                f"{path} is damaged ({exc}). It records what was already restored, so the "
                "restore can't go on without it. Put back an intact copy of the file. Delete "
                "it only to start over in a new space."
            ) from exc

    @staticmethod
    def _load_or_empty(path: str) -> dict:
        if os.path.exists(path):
            try:
                return load_json(path)
            except Exception as exc:  # noqa: BLE001 - corrupt state -> start fresh
                logger.warning("Could not load %s: %s — starting fresh", path, exc)
        return {}
