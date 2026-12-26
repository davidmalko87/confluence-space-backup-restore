# progress.py — Resumability and state tracking for restore
# Author: David Malko
# Date: 2026-12-25
# Version: 1.0.3

"""ProgressTracker persists restore state across runs so an interrupted restore
can resume without duplicating work.

It maintains, in the backup directory:
- id_maps.json        : old->new ID maps per kind (pages, blogposts)
- restore_progress.json : the target space, the finished items per phase, the links that
  still wait for a page and the private pages that only the API user may edit for now

State is written immediately after every change, so a crash loses at most the
in-flight item. A dry-run reads the state, to show what a live run would do now,
but writes nothing to disk.
"""

import os
from typing import Any

from confluence_tool.utils import load_json, save_json


class RestoreError(Exception):
    """A restore can't start or go on; the message tells the user why."""


class ProgressTracker:
    """Tracks restore progress for resumability."""

    def __init__(self, backup_dir: str, *, dry_run: bool = False) -> None:
        self.backup_dir = backup_dir
        self._dry_run = dry_run
        self._id_maps_path = os.path.join(backup_dir, "id_maps.json")
        self._progress_path = os.path.join(backup_dir, "restore_progress.json")

        self._id_maps: dict[str, dict[str, str]] = self._load_state(self._id_maps_path)
        self._progress: dict[str, Any] = self._load_state(self._progress_path)
        if self._progress.pop("completed_phases", None) is not None:
            # State from before 1.0.3. It ticked a body off although a link in it led to
            # a page that was still missing, so all of them have to be looked at again.
            self._progress.get("items", {}).pop("remap", None)
        # For this run only. Versions before 1.0.3 kept it in user_cache.json, and so
        # one site decided who exists on the next one.
        self._user_cache: dict[str, str | None] = {}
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
        """Record the space that is being restored into and persist.

        It is written even if nothing has changed: a folder that can't be written has
        to stop the restore before it creates a page.
        """
        self._progress["target_space_id"] = space_id
        self._save_progress()

    @property
    def created_space(self) -> str | None:
        """Key of the space that this restore has asked Confluence to create."""
        return self._progress.get("created_space")

    def note_creation(self, space_key: str | None) -> None:
        """Record, before the request, that this restore creates a space.

        If the answer gets lost, the next run knows from it whose space this is. None
        takes it back when Confluence has refused.
        """
        self._progress["created_space"] = space_key
        self._save_progress()

    # ------------------------------------------------------------------
    # ID maps (old content ID -> new content ID), keyed by kind
    # ------------------------------------------------------------------

    def map_id(self, kind: str, old_id: str, new_id: str) -> None:
        """Record an old->new ID mapping for a kind and persist immediately."""
        self._id_maps.setdefault(kind, {})[str(old_id)] = str(new_id)
        self._save(self._id_maps, self._id_maps_path)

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

    def open_links(self, item_id: str) -> list[str] | None:
        """Return the ids that were still missing when a body was last rewritten."""
        return self._progress.get("open_links", {}).get(item_id)

    def note_open_links(self, item_id: str, old_ids: list[str]) -> None:
        """Record which ids in a body could not be mapped yet and persist.

        As long as the same ones are missing, there is nothing new to write.
        """
        self._progress.setdefault("open_links", {})[item_id] = old_ids
        self._save_progress()

    def only_editor_of(self) -> list[str]:
        """Return the private pages that the restore lets only the API user edit for now."""
        return list(self._progress.get("only_editor_of", []))

    def note_only_editor(self, item_id: str, *, lifted: bool = False) -> None:
        """Record that the API user has become the only editor of a page and persist.

        If the restore is interrupted, the next run knows from it which limits are not
        from the source and have to be lifted.
        """
        items = [item for item in self.only_editor_of() if item != item_id]
        self._progress["only_editor_of"] = items if lifted else [*items, item_id]
        self._save_progress()

    # ------------------------------------------------------------------
    # User cache (accountId -> display name)
    # ------------------------------------------------------------------

    def cache_user(self, key: str, name: str | None) -> None:
        """Cache a user lookup result (name may be None = not found)."""
        self._user_cache[key] = name

    def get_cached_user(self, key: str) -> tuple[bool, str | None]:
        """Return (found, name). found is True even when name is None."""
        if key in self._user_cache:
            return True, self._user_cache[key]
        return False, None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _save_progress(self) -> None:
        self._save(self._progress, self._progress_path)

    def _save(self, data: Any, path: str) -> None:
        """Write a state file, unless this is a dry-run."""
        if self._dry_run:
            return
        try:
            save_json(data, path)
        except OSError as exc:
            raise RestoreError(
                f"the backup folder is not writable ({exc}). The restore keeps its state "
                "there, to be able to go on after an interruption."
            ) from exc

    @staticmethod
    def _load_state(path: str) -> dict:
        """Load a state file, or return an empty dict if there is none yet.

        A damaged file stops the restore: starting over without it would fail
        on every existing page title and create every comment a second time.
        """
        if not os.path.exists(path):
            return {}
        try:
            state = load_json(path)
            if not isinstance(state, dict):
                raise ValueError("no JSON object")
            return state
        except ValueError as exc:
            raise RestoreError(
                f"{path} is damaged ({exc}). It records what was already restored, so the "
                "restore can't go on without it. Put back an intact copy of the file. Delete "
                "it only to start over in a new space."
            ) from exc
