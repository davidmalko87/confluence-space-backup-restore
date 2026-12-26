# restore.py — Phased restore of a backed-up space into a NEW Confluence space
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""RestoreManager rebuilds a backed-up space via the REST API, in dependency
order, with resumable progress and a dry-run preview.

Safety: restore defaults to creating a NEW space and refuses to touch an
existing space key unless ``overwrite=True`` is passed (the interactive typed
confirmation lives in the menu/CLI layer). It never deletes content.

Ordered phases (and why):
  1. space        - everything needs the new spaceId
  2. pages        - top-down so each child's new parentId exists; mints id map
  3. blogposts    - flat; may be macro-referenced
  4. remap        - 2nd pass: rewrite ri:content-id refs now all new ids exist
  5. attachments  - need the new content id
  6. comments     - footer (inline is best-effort, off by default)
  7. labels       - need the new content id
  8. properties   - need the new content id
  9. restrictions - lift the limits that only the restore needed, see `_restrict`

A private page or blog post is limited right after it is created, before the next
one, and not in the last phase.

Every finished item is recorded. A second run skips those and tries the rest
again, and ``restore`` returns True only when nothing is left and the backup itself
has no gaps.

Fidelity is content-faithful, not forensic: original author/created-date and
version history CANNOT be set via the API (see README). Original author + date
are preserved as a footer note and a content property instead.
"""

import html
import json
import logging
import os
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from requests.exceptions import ReadTimeout, RequestException

from confluence_tool import __version__, manifest
from confluence_tool.api_client import REQUEST_ERRORS, ConfluenceApiError, ConfluenceClient
from confluence_tool.config import ConfluenceConfig
from confluence_tool.macros import PageMove, remap_body, scan_id_macros
from confluence_tool.progress import ProgressTracker, RestoreError
from confluence_tool.utils import load_json, storage_to_text

logger = logging.getLogger("confluence_tool")

# Version messages of the restore's own updates. Any other later version means
# that somebody edited the page.
ADOPT_MESSAGE = "restore: adopt homepage"
REMAP_MESSAGE = "ID remap (restore)"
# For new links in a text that somebody has edited. Not one of the restore's own
# messages on purpose: the text is still theirs, also in the eyes of the next run.
REMAP_EDITED_MESSAGE = "ID remap (restore) in an edited page"
PROVENANCE_KEY = "original_provenance"
NOTE_END = "; restored via confluence-space-backup-restore"

# The files that a restore reads, except the ones it only mentions.
RESTORED_FILES = (
    "space.json", "pages.json", "blogposts.json", "restrictions.json", "attachments.json",
    "comments/footer.json", "labels.json", "properties/space_properties.json",
    "properties/content_properties.json",
)


class RestoreManager:
    """Restores a backup directory into a target Confluence space."""

    def __init__(
        self,
        client: ConfluenceClient,
        config: ConfluenceConfig,
        *,
        dry_run: bool = False,
    ) -> None:
        self.client = client
        self.config = config
        self.dry_run = dry_run
        self.rep = config.body_format
        self._progress: ProgressTracker | None = None
        self._new_space_id: str = ""
        # Creating a space auto-generates a homepage; we adopt it for the source
        # homepage instead of creating a duplicate.
        self._source_homepage_id: str = ""
        self._new_homepage_id: str = ""
        # Source/target space keys, for rewriting ri:space-key in links that
        # point back into the space being restored.
        self._source_space_key: str = ""
        self._source_site: str = ""
        self._target_space_key: str = ""
        self._content_ids: set[str] = set()
        # Who may view or edit, per "kind:old id"; content open to all is absent.
        self._restrictions: dict[str, dict[str, tuple[set[str], set[str]]]] = {}
        # Private pages for which this run has seen to it that the API user may edit them.
        self._editable: set[str] = set()
        self._titles: dict[str, str] = {}
        # What the backup could not read, as listed in its manifest.
        self._not_read: set[str] = set()
        self._my_account_id: str = ""
        self._group_ids: dict[str, str | None] = {}
        self._backup_time: str = ""
        # True if the state in the backup folder is from an earlier run.
        self._resumed = False
        # Content that this very run has created, so it can't hold any comments yet.
        self._created_now: set[str] = set()
        # Items per phase that this run could not restore.
        self._not_restored: dict[str, int] = {}
        # True if the last run went through all phases, whatever is missing afterwards.
        self.finished = False

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def restore(
        self,
        backup_dir: str,
        target_key: str,
        *,
        target_name: str | None = None,
        overwrite: bool = False,
    ) -> bool:
        """Restore a backup into ``target_key``.

        Returns True if everything is restored, by this run or an earlier one.
        Returns False if something is missing, also in the backup itself (the log
        says what and why), or if the restore was refused, e.g. because the target
        space already exists and ``overwrite`` is False.
        """
        try:
            return self._restore(Path(backup_dir), target_key, target_name, overwrite)
        except (RestoreError, ConfluenceApiError) as exc:
            logger.error("Restore stopped: %s", exc)
        except RequestException as exc:
            logger.error("Connection to Confluence lost: %s", exc)
            logger.error("Run the same restore again to go on from here.")
        except OSError as exc:
            logger.error("Restore stopped: %s", exc)
        return False

    def is_under_way(self, backup_dir: str) -> bool:
        """True if the backup folder holds the state of an earlier restore.

        ``restore`` then goes on in the space of that state and refuses any other one,
        whatever ``overwrite`` says, so there is nothing to confirm.
        """
        self._progress = ProgressTracker(backup_dir, dry_run=True)
        return self._earlier_target() is not None

    def _restore(
        self, bdir: Path, target_key: str, target_name: str | None, overwrite: bool
    ) -> bool:
        """Run all phases; see ``restore``."""
        self.finished = False
        man = manifest.read(bdir)
        if man is None:
            raise RestoreError(f"no readable manifest.json in {bdir}; not a finished backup.")
        if missing := manifest.missing(bdir, man, RESTORED_FILES):
            raise RestoreError(
                f"the backup folder lacks {', '.join(missing)}. Copy the whole backup again. To "
                "restore without it on purpose, put a file with [] in its place (without "
                "restrictions.json, private pages come back open)."
            )
        self._not_read = set(man.get("not_read") or [])
        if self._not_read:
            logger.warning(
                "%d item(s) could not be read when this backup was made, so they can't be "
                "restored (see not_read in manifest.json).", len(self._not_read),
            )

        space_meta = self._load(bdir, "space.json", default={}) or {}
        pages = self._load(bdir, "pages.json", default=[])
        blogposts = self._load(bdir, "blogposts.json", default=[])
        if blogposts and "not_read" not in man:
            logger.warning(
                "This backup is from version %s, which did not save who may view a blog post. "
                "Private ones come back open to everyone in the space.", man.get("tool_version"),
            )
        self.rep = _stored_format([*pages, *blogposts]) or self.config.body_format
        self._backup_time = str(man.get("created_utc") or "9999")
        self._content_ids = {str(c["id"]) for c in [*pages, *blogposts]}
        self._titles = {
            f"{kind}:{content['id']}": content.get("title", "")
            for kind, items in (("pages", pages), ("blogposts", blogposts)) for content in items
        }
        self._restrictions = {
            f"{entry.get('contentType', 'pages')}:{entry.get('contentId')}": allowed
            for entry in self._load(bdir, "restrictions.json", default=[])
            if (allowed := _allowed(entry.get("restrictions", {})))
        }
        # Asked for before anything is created: nothing could be limited without it.
        if self._restrictions and not self._me():
            raise RestoreError("not logged in; check the credentials in .env.")

        self._progress = ProgressTracker(str(bdir), dry_run=self.dry_run)
        self._not_restored = {}
        self._editable = set()

        mode = "DRY-RUN (no changes will be written)" if self.dry_run else "LIVE"
        logger.info("Restore [%s]: %s -> space '%s'", mode, bdir, target_key)
        logger.info("Plan: %d pages, %d blog posts", len(pages), len(blogposts))

        # Phase 1: space (also the overwrite safety gate)
        new_space_id = self._restore_space(space_meta, target_key, target_name, overwrite)
        if new_space_id is None:
            return False
        self._new_space_id = new_space_id
        self._progress.set_target_space(new_space_id)

        # Adopt the space's auto-created homepage for the source homepage so the
        # restore doesn't leave a duplicate "<name> Home" page behind.
        self._source_homepage_id = str(space_meta.get("homepageId") or "")
        self._new_homepage_id = self._resolve_homepage_id(self._new_space_id)
        self._source_space_key = str(space_meta.get("key") or "")
        self._source_site = str(man.get("source_site_slug") or "")
        self._target_space_key = target_key

        self._run_phase("pages", lambda: self._restore_pages(pages))
        self._run_phase("blogposts", lambda: self._restore_blogposts(blogposts))
        self._run_phase("remap", lambda: self._remap_bodies(pages, blogposts))
        self._run_phase("attachments", lambda: self._restore_attachments(bdir, man))
        self._run_phase("comments", lambda: self._restore_comments(bdir))
        self._run_phase("labels", lambda: self._restore_labels(bdir))
        self._run_phase("properties", lambda: self._restore_properties(
            bdir, {"pages": pages, "blogposts": blogposts}))
        self._run_phase("restrictions", self._finish_restrictions)

        self._note_unrestorable(bdir)
        self.finished = True
        if self._not_restored:
            logger.warning(
                "%s:", "A restore would leave out" if self.dry_run
                else "Restore finished, but not restored",
            )
            for phase, count in self._not_restored.items():
                logger.warning("  %d %s", count, phase)
            logger.warning(
                "The reasons are above.%s", "" if self.dry_run
                else " The same command tries again what another run can still restore, and "
                     "skips finished items.",
            )
        if self._not_read:
            logger.warning("The backup itself lacks what could not be read when it was made:")
            for gap in manifest.sum_up_gaps(self._not_read):
                logger.warning("  %s", gap)
            logger.warning(
                "Another run can't bring that back. If the source space still exists, make a "
                "new backup."
            )
        if self._not_restored or self._not_read:
            return False
        logger.info("Restore %s.", "preview complete" if self.dry_run else "complete")
        return True

    # ------------------------------------------------------------------
    # Phase 1 — space
    # ------------------------------------------------------------------

    def _restore_space(
        self,
        space_meta: dict[str, Any],
        target_key: str,
        target_name: str | None,
        overwrite: bool,
    ) -> str | None:
        """Create the target space, or go on in it. Returns its id, or None if refused."""
        name = target_name or space_meta.get("name") or target_key
        existing_id = self._resolve_target_id(target_key)
        earlier_id = self._earlier_target()
        self._resumed = bool(earlier_id)
        if earlier_id:
            if earlier_id != existing_id:
                raise RestoreError(
                    "id_maps.json and restore_progress.json in the backup folder belong to a "
                    f"restore into another space. To restore into '{target_key}', move both "
                    "files somewhere else first."
                )
            return existing_id
        # An earlier run asked for this space and never got the answer. Under another
        # name it is not the one: somebody else has taken the key since then.
        if (existing_id and self._progress.created_space == target_key
                and self._resolve_target_id(target_key, name)):
            logger.info("Going on in space '%s', which an earlier run has created", target_key)
            return existing_id
        if existing_id:
            if not overwrite:
                logger.error(
                    "Target space '%s' already exists. Refusing to modify it. "
                    "Re-run with overwrite to add into it, or choose a new key.",
                    target_key,
                )
                return None
            logger.warning("Overwrite: restoring INTO existing space '%s'.", target_key)
            return existing_id

        if self.dry_run:
            logger.info("[DRY] would create space key='%s' name='%s'", target_key, name)
            return f"DRY-{target_key}"

        body = {
            "key": target_key,
            "name": name,
            "description": {
                "plain": {"value": self._space_description(space_meta), "representation": "plain"}
            },
        }
        self._progress.note_creation(target_key)
        try:
            created = self.client.post("/rest/api/space", body)
        except REQUEST_ERRORS as exc:
            # The key was free a moment ago. If the space is there now, it is this one,
            # and only the answer got lost. (A retry is then told that the key exists.)
            created = {"id": self._resolve_target_id(target_key, name)}
            if not created["id"]:
                if isinstance(exc, RequestException):
                    raise
                if _is_refusal(exc):
                    self._progress.note_creation(None)
                if exc.status_code == 400 and "exist" in exc.body.lower():
                    logger.error(
                        "Space key '%s' is taken (possibly a trashed space not yet "
                        "purged). Purge it under Settings > Data Management > Trashed "
                        "Spaces, or choose a different --target-key.", target_key,
                    )
                else:
                    logger.error("Failed to create space '%s': %s", target_key, exc)
                return None

        new_id = str(created.get("id") or "") or self._resolve_target_id(target_key)
        if not new_id:
            raise RestoreError(f"could not determine the id of the new space '{target_key}'.")
        logger.info("Created space '%s' (id=%s)", target_key, new_id)
        return new_id

    def _earlier_target(self) -> str | None:
        """Return the id of the space that the saved state belongs to, if any."""
        if self._progress.target_space_id:
            return self._progress.target_space_id
        # Versions before 1.0.3 didn't record it, but what they have restored knows.
        for kind in ("pages", "blogposts"):
            for new_id in self._progress.id_map(kind).values():
                try:
                    content = self.client.get(f"/api/v2/{kind}/{new_id}")
                except ConfluenceApiError as exc:
                    if exc.status_code != 404:
                        raise
                    return "deleted"
                return str(content.get("spaceId"))
        return None

    # ------------------------------------------------------------------
    # Phase 2/3 — pages (top-down) and blog posts
    # ------------------------------------------------------------------

    def _restore_pages(self, pages: list[dict[str, Any]]) -> int:
        """Create pages parent-before-child and record the old->new id map.

        A page waits for its parent: created without it, it would end up under
        the homepage for good. Returns the number of pages not created.
        """
        failures = 0
        in_backup = {str(page["id"]) for page in pages}
        for page in self._creation_order(pages):
            old_id = str(page["id"])
            if self._progress.is_mapped("pages", old_id):
                self._restrict("pages", page)
                continue
            # The source homepage adopts the space's auto-created homepage (update
            # in place) rather than being added as a duplicate child page.
            if old_id == self._source_homepage_id and self._new_homepage_id:
                if self._adopt_homepage(page):
                    self._record("pages", page, self._new_homepage_id)
                else:
                    failures += 1
                continue
            parent_old = str(page.get("parentId") or "")
            new_parent = self._progress.get_new_id("pages", parent_old)
            if parent_old in in_backup and not new_parent:
                logger.error("Page '%s' left out: its parent was not created", page.get("title"))
                failures += 1
                continue
            new_id = self._create_content("pages", page, new_parent)
            if new_id:
                self._record("pages", page, new_id)
            else:
                failures += 1
        return failures

    def _resolve_homepage_id(self, space_id: str) -> str:
        """Return the space's homepage id (the page auto-created with the space).

        If it can't be looked up, the error stops the restore: without it, the source
        homepage would become a second one, with the whole tree below it, for good.
        """
        if space_id.startswith("DRY-"):
            return f"{space_id}-homepage"
        return str(self.client.get(f"/api/v2/spaces/{space_id}").get("homepageId") or "")

    def _adopt_homepage(self, page: dict[str, Any]) -> bool:
        """Update the space's auto-created homepage to match the source homepage."""
        new_id = self._new_homepage_id
        title = page.get("title", "")
        if self.dry_run:
            logger.info("[DRY] would adopt space homepage as '%s' (id %s)", title, new_id)
            return True
        value = self._with_footer(self._body_value(page), page)
        try:
            if self._resumed and self._was_adopted():
                # An earlier run did it and lost the answer. Somebody may have worked on
                # the page since then, so its text stays as it is.
                logger.info("Space homepage is '%s' already", title)
                return True
            current = self.client.get(f"/api/v2/pages/{new_id}")
            next_ver = int((current.get("version") or {}).get("number", 1)) + 1
        except ConfluenceApiError as exc:
            logger.error("Failed to adopt homepage as '%s': %s", title, exc)
            return False

        problem: Exception | None = None
        try:
            self.client.put(f"/api/v2/pages/{new_id}", {
                "id": new_id,
                "status": "current",
                "title": title,
                "body": {"representation": self.rep, "value": value},
                "version": {"number": next_ver, "message": ADOPT_MESSAGE},
            })
        except REQUEST_ERRORS as exc:
            problem, unclear = exc, not _is_refusal(exc)
            # It may have worked all the same. A 409 can mean that, too: the version exists
            # because an earlier attempt has worked.
            if unclear or exc.status_code == 409:
                try:
                    if self._was_adopted(next_ver):
                        problem = None
                except REQUEST_ERRORS as lookup:
                    problem, unclear = lookup, True
        if problem:
            if unclear:
                self._name_if_private("pages", page)
            if isinstance(problem, RequestException):
                raise problem
            logger.error("Failed to adopt homepage as '%s': %s", title, problem)
            return False
        logger.info("Adopted space homepage as '%s'", title)
        return True

    def _was_adopted(self, number: int | None = None) -> bool:
        """True if this restore has written a version of the homepage.

        ``number`` is the one that was sent a moment ago. For an earlier run it is not
        known. Then the time tells its version from the restore of an older backup.
        """
        return any(
            version.get("message") == ADOPT_MESSAGE
            and (self._is_newer(version) if number is None else version.get("number") == number)
            for version in self.client.paginate_iter(
                f"/api/v2/pages/{self._new_homepage_id}/versions")
        )

    def _restore_blogposts(self, blogposts: list[dict[str, Any]]) -> int:
        """Create blog posts (flat), oldest first. Returns the number that failed to create."""
        failures = 0
        for blog in sorted(blogposts, key=lambda blog: str(blog.get("createdAt") or "")):
            if self._progress.is_mapped("blogposts", str(blog["id"])):
                self._restrict("blogposts", blog)
                continue
            new_id = self._create_content("blogposts", blog, None)
            if new_id:
                self._record("blogposts", blog, new_id)
            else:
                failures += 1
        return failures

    def _record(self, kind: str, content: dict[str, Any], new_id: str) -> None:
        """Put new content on record, limit it if it was private, and note its origin."""
        try:
            self._progress.map_id(kind, str(content["id"]), new_id)
        finally:
            # Also if the disk is full: a private page must not stay open for that.
            self._restrict(kind, content)
        if f"/rest/api/content/{content['id']}/restriction/byOperation" in self._not_read:
            logger.warning("'%s': the backup could not read who may view it. If it was private, "
                           "it comes back open to everyone in the space.", content.get("title"))
        self._set_provenance(kind, new_id, content)

    def _name_if_private(self, kind: str, content: dict[str, Any]) -> None:
        """Name a private page that may be in the space without its restrictions."""
        if f"{kind}:{content['id']}" in self._restrictions:
            logger.error("'%s' WAS RESTRICTED. If Confluence has saved it after all, it is "
                         "open to everyone in the space until a later run limits it.",
                         content.get("title", ""))

    def _create_content(
        self, kind: str, content: dict[str, Any], new_parent_id: str | None
    ) -> str | None:
        """POST a page or blog post with an attribution footer. Returns new id."""
        title = content.get("title", "")
        value = self._with_footer(self._body_value(content), content)
        if self.dry_run:
            logger.info("[DRY] would create %s '%s'", kind[:-1], title)
            return f"DRY-{content['id']}"

        payload: dict[str, Any] = {
            "spaceId": self._new_space_id,
            "status": "current",
            "title": title,
            "body": {"representation": self.rep, "value": value},
        }
        if kind == "pages" and new_parent_id:
            payload["parentId"] = new_parent_id
        new_id = ""
        problem: Exception | str = "the answer has no id"
        try:
            if kind == "blogposts" and self._resumed:
                # Confluence takes the same title again on another day. The copy that an
                # interrupted run may have left would stay, and open if it was private.
                new_id = self._find_lost_copy(kind, content)
            if not new_id:
                new_id = str(self.client.post(f"/api/v2/{kind}", payload).get("id") or "")
                self._created_now.add(new_id)
        except REQUEST_ERRORS as exc:
            problem = exc

        # The page may be there all the same. A 400 can mean that, too: the title exists
        # because an earlier attempt has worked.
        title_exists = getattr(problem, "status_code", None) == 400
        may_exist = title_exists or not _is_refusal(problem)
        if may_exist and not new_id:
            try:
                new_id = self._find_lost_copy(kind, content)
                may_exist = not title_exists  # if not found, it is somebody else's title
            except REQUEST_ERRORS as exc:
                problem = exc
        if new_id:
            return new_id
        if may_exist:
            self._name_if_private(kind, content)
        if isinstance(problem, RequestException):
            raise problem
        logger.error("Failed to create %s '%s': %s", kind[:-1], title, problem)
        return None

    def _find_lost_copy(self, kind: str, content: dict[str, Any]) -> str:
        """Return the id of content that was created although its answer got lost.

        Titles are unique in a space. After a dropped connection the retry is
        therefore refused because the title exists, and so would be every later
        run. A lost copy is not on record, and it has no provenance property, which
        is only set after that.
        """
        on_record = set(self._progress.id_map(kind).values())
        found = self.client.get(f"/api/v2/{kind}", params={
            "space-id": self._new_space_id, "title": content.get("title", ""),
            "body-format": self.rep,
        }).get("results") or []
        for candidate in found:
            new_id = str(candidate["id"])
            path = f"/api/v2/{kind}/{new_id}/properties"
            if new_id not in on_record and self._is_own_copy(candidate, content) and not any(
                prop.get("key") == PROVENANCE_KEY for prop in self.client.paginate(path)
            ):
                return new_id
        return ""

    def _is_own_copy(self, candidate: dict[str, Any], content: dict[str, Any]) -> bool:
        """True if a page can only be the restore's copy of ``content``."""
        body = self._body_value(candidate)
        if self.rep == "storage":
            return f"on {self._created_at(content)}{NOTE_END}" in body
        # atlas_doc_format has no attribution note. A page that somebody wrote is never
        # to be taken over, so everything else has to fit: the API user created it after
        # the backup was made, with the same words, and nobody has edited it.
        return bool(
            (candidate.get("version") or {}).get("number") == 1
            and candidate.get("authorId") == self._me()
            and self._is_newer(candidate)
            and _words(body) == _words(self._body_value(content))
        )

    def _is_newer(self, item: dict[str, Any]) -> bool:
        """True if a page or version was created after the backup, maybe by this restore."""
        return str(item.get("createdAt") or "")[:19] >= self._backup_time[:19]

    def _me(self) -> str:
        """Return the account id of the API user, or "" if the login is not valid."""
        if not self._my_account_id:
            user = self.client.get("/rest/api/user/current")
            self._my_account_id = user.get("accountId", "")
        return self._my_account_id

    # ------------------------------------------------------------------
    # Restrictions (v1), set as part of phases 2 and 3 and finished in phase 9
    # ------------------------------------------------------------------

    def _restrict(self, kind: str, content: dict[str, Any]) -> None:
        """Limit a page or blog post to the people who could view or edit it.

        What was private must not end up open to the whole space. If Confluence
        doesn't take the original list, the content is limited to the API user,
        and it counts as not restored until a later run succeeds.

        If a page only has a list of viewers, nobody on it can add files or labels, and
        that goes for the API user, too. So the API user becomes the only editor of such
        a page until the end of the run, see `_finish_restrictions`.
        """
        item = f"{kind}:{content['id']}"
        allowed = self._restrictions.get(item)
        if not allowed or self._progress.is_item_done("restrictions", item):
            return
        title = content.get("title", "")
        new_id = self._progress.get_new_id(kind, str(content["id"]))
        if self.dry_run:
            logger.info("[DRY] would apply restrictions to %s '%s'", kind[:-1], title)
            self._progress.mark_item_done("restrictions", item)
            return
        nobody: dict[str, tuple[set[str], set[str]]] = {
            op: (set(), set()) for op in [*allowed, "update"]
        }
        try:
            self._limit(new_id, {"update": (set(), set()), **self._known_here(allowed, title)})
            if "update" not in allowed:
                self._progress.note_only_editor(item)
            self._progress.mark_item_done("restrictions", item)
            self._editable.add(item)
            return
        except (ConfluenceApiError, RequestException) as exc:
            problem = exc
        try:
            self._limit(new_id, nobody)
            logger.error("'%s' is limited to you for now, its restrictions could not be set: %s",
                         title, problem)
        except (ConfluenceApiError, RequestException):
            logger.error("'%s' WAS RESTRICTED AND IS NOW OPEN to everyone in the space: %s",
                         title, problem)

    def _become_editor(self, item: str) -> None:
        """Let the API user change a private page that an earlier run has created.

        For the pages of this run, `_restrict` has done it. If people have chosen the
        editors of the page since then, their list stays as it is.
        """
        allowed = self._restrictions.get(item)
        if (self.dry_run or not allowed or "update" in allowed or item in self._editable
                or not self._progress.is_item_done("restrictions", item)):
            return
        self._editable.add(item)
        new_id = self._progress.get_new_id(*item.split(":", 1))
        try:
            if not self._editors(new_id):
                self._progress.note_only_editor(item)
                self._limit(new_id, {"update": (set(), set())})
        except ConfluenceApiError as exc:
            logger.warning("You may only view '%s', so nothing can be added to it: %s",
                           self._titles.get(item), exc)

    def _finish_restrictions(self) -> int:
        """Lift the limits on editing that the source doesn't have.

        It happens at the end of every run, whatever else is missing: a file that can never
        be restored must not leave the API user as the only editor for good.

        Returns the number of pages and blog posts whose lists are not those of the source.
        """
        missing = sum(
            not self._progress.is_item_done("restrictions", item) for item in self._restrictions
        )
        if self.dry_run:
            return missing
        for item in self._progress.only_editor_of():
            new_id = self._progress.get_new_id(*item.split(":", 1))
            try:
                if self._editors(new_id) == {self._my_account_id}:
                    self._set_lists(new_id, [
                        {"operation": "update", "restrictions": {"user": [], "group": []}},
                    ])
                self._progress.note_only_editor(item, lifted=True)
            except ConfluenceApiError as exc:
                logger.warning("Only you can edit '%s', and that limit could not be lifted: %s",
                               self._titles.get(item), exc)
                missing += 1
        return missing

    def _editors(self, new_id: str) -> set[str]:
        """Return the ids in the list of who may edit a page; empty if it has none."""
        lists = self.client.get(f"/rest/api/content/{new_id}/restriction/byOperation")
        return _ids((lists.get("update") or {}).get("restrictions") or {})

    def _limit(self, new_id: str, allowed: dict[str, tuple[set[str], set[str]]]) -> None:
        """Set who may view or edit a page, besides the API user."""
        self._set_lists(new_id, _restriction_payload(allowed, self._my_account_id))

    def _set_lists(self, new_id: str, wanted: list[dict[str, Any]]) -> None:
        """Send the lists of who may view or edit a page; an empty one lifts the limit.

        Confluence answers with the new lists. Any other success proves nothing, so the
        lists are read again: a private page must not pass for limited while it is open.
        """
        path = f"/rest/api/content/{new_id}/restriction"
        if self.client.put(path, wanted):
            return
        there = self.client.get(f"{path}/byOperation")
        for entry in wanted:
            operation = entry["operation"]
            is_set = _ids((there.get(operation) or {}).get("restrictions") or {})
            should_be = _ids(entry["restrictions"])
            if not should_be <= is_set or is_set and not should_be:
                raise ConfluenceApiError(200, path, f"the list for '{operation}' was not set")

    def _known_here(
        self, allowed: dict[str, tuple[set[str], set[str]]], title: str
    ) -> dict[str, tuple[set[str], set[str]]]:
        """Translate users and groups to this site, without the unknown ones.

        Confluence refuses a list with an unknown name in it. Leaving that name
        out opens the page to nobody: it stands for no one here.
        """
        here: dict[str, tuple[set[str], set[str]]] = {}
        for operation, (users, groups) in allowed.items():
            known_users = {u for u in users if self._user_name(u)}
            group_ids = {name: self._group_id(name) for name in groups}
            unknown = (users - known_users) | {n for n, i in group_ids.items() if not i}
            if unknown:
                logger.warning("'%s': not on this site, left out of '%s': %s",
                               title, operation, ", ".join(sorted(unknown)))
            here[operation] = (known_users, {i for i in group_ids.values() if i})
        return here

    def _group_id(self, name: str) -> str | None:
        """Return the id a group has on this site; ids differ, names don't."""
        if name not in self._group_ids:
            found = self.client.get("/rest/api/group/picker", params={"query": name, "limit": 200})
            self._group_ids[name] = next(
                (str(g["id"]) for g in found.get("results") or [] if g.get("name") == name), None
            )
        return self._group_ids[name]

    # ------------------------------------------------------------------
    # Phase 4 — macro / link ID remap (second pass)
    # ------------------------------------------------------------------

    def _remap_bodies(
        self, pages: list[dict[str, Any]], blogposts: list[dict[str, Any]]
    ) -> int:
        """Rewrite ri:content-id and source ri:space-key references and page addresses in bodies.

        Confluence Cloud stores most page links by title (which survive restore
        natively), so this pass is a no-op for those and only rewrites bodies
        that actually carry a remappable content-id or the source space key.

        Returns the number of bodies whose links are not all rewritten.
        """
        failures = 0
        for kind, items in (("pages", pages), ("blogposts", blogposts)):
            for content in items:
                old_id = str(content["id"])
                item = f"{kind}:{old_id}"
                new_id = self._progress.get_new_id(kind, old_id)
                if not new_id or self._progress.is_item_done("remap", item):
                    continue
                value = self._with_footer(self._body_value(content), content)
                new_value, unmapped = self._remap(value)
                if unmapped:
                    macros = scan_id_macros(value)
                    logger.warning(
                        "%s %s: %d unmapped content-id ref(s) %s%s",
                        kind[:-1], old_id, len(unmapped), sorted(unmapped),
                        f"; ID-macros present: {sorted(macros)}" if macros else "",
                    )
                # A link to a page that is still missing gets its id once a
                # later run has created that page.
                missing = sorted(unmapped & self._content_ids)
                # An unchanged value has nothing to rewrite (e.g. title-based
                # links), and neither has one that still lacks the same pages as
                # when it was written last, so they need no PUT.
                if new_value != value and missing != self._progress.open_links(item):
                    self._become_editor(item)
                    if not self._put_body(kind, new_id, content.get("title", ""), new_value):
                        failures += 1
                        continue
                    self._progress.note_open_links(item, missing)
                if missing:
                    failures += 1
                else:
                    self._progress.mark_item_done("remap", item)
        return failures

    def _remap(self, value: str) -> tuple[str, set[str]]:
        """Point a body's links at the restored content and the target space."""
        space_key_map: dict[str, str] = {}
        if (self._source_space_key and self._target_space_key
                and self._source_space_key != self._target_space_key):
            space_key_map[self._source_space_key] = self._target_space_key
        id_map = self._progress.combined_content_map()
        move = PageMove(
            self._source_site, self._source_space_key, self._content_ids,
            self.config.site_origin, self._target_space_key,
        )
        return remap_body(value, self.rep, id_map, space_key_map, move)

    def _put_body(self, kind: str, new_id: str, title: str, value: str) -> bool:
        """PUT an updated body (bumping the version) after a remap."""
        if self.dry_run:
            logger.info("[DRY] would remap+update %s '%s'", kind[:-1], title)
            return True
        try:
            current = self.client.get(
                f"/api/v2/{kind}/{new_id}", params={"body-format": self.rep}
            )
            version = current.get("version") or {}
            number = int(version.get("number", 1))
            message = REMAP_MESSAGE
            if number > 1 and version.get("message") not in (ADOPT_MESSAGE, REMAP_MESSAGE):
                # Somebody has worked on the page since an earlier run: rewrite
                # the links in their text, not in the text from the backup.
                title = current.get("title", title)
                message = REMAP_EDITED_MESSAGE
                value, _ = self._remap(self._body_value(current))
            if value == self._body_value(current):
                return True
            self.client.put(f"/api/v2/{kind}/{new_id}", {
                "id": new_id,
                "status": "current",
                "title": title,
                "body": {"representation": self.rep, "value": value},
                "version": {"number": number + 1, "message": message},
            })
        except ConfluenceApiError as exc:
            logger.error("Links not updated in %s '%s': %s", kind[:-1], title, exc)
            return False
        return True

    # ------------------------------------------------------------------
    # Phase 5 — attachments
    # ------------------------------------------------------------------

    def _restore_attachments(self, bdir: Path, man: dict[str, Any]) -> int:
        """Upload backed-up attachment binaries to their restored content.

        A file that isn't what the backup has saved is left out: half a contract in
        Confluence would pass for the whole one.

        Returns the number of attachments that could not be uploaded. The ones that the
        backup itself lacks are not among them, because no other run can bring them.
        """
        records = self._load(bdir, "attachments.json", default=[])
        att_root = bdir / "attachments"
        # By "attachments/1003/att7", because the name behind the ids can change.
        listed = {entry.get("path", "").split("_", 1)[0]: entry for entry in man.get("files") or []}
        failures = 0
        for rec in records:
            old_cid = str(rec.get("contentId"))
            kind = rec.get("contentType", "pages")
            att = rec.get("attachment", {})
            att_id = str(att.get("id", ""))
            marker = f"{old_cid}:{att_id}"
            gap = manifest.attachment_gap(att_id, old_cid)
            if self._progress.is_item_done("attachments", marker):
                self._not_read.discard(gap)  # somebody has added the file to the backup
                continue
            filename = att.get("title") or f"{att_id}.bin"
            title = self._titles.get(f"{kind}:{old_cid}", old_cid)
            local, problem = _find_file(
                att_root / old_cid, att, listed.get(f"attachments/{old_cid}/{att_id}"))
            if local is None and gap in self._not_read:
                # Not a failure of this run, and listed at the end with the other gaps.
                logger.warning("Attachment '%s' (%s) of %s '%s' can't be restored: it could not "
                               "be read when this backup was made", filename, att_id, kind[:-1],
                               title)
                continue
            new_cid = self._progress.get_new_id(kind, old_cid)
            if not new_cid:
                logger.warning("No mapping for %s %s; skipping attachment %s",
                               kind, old_cid, att_id)
                failures += 1
                continue
            if problem:
                logger.warning("Attachment '%s' (%s) of %s '%s' can't be restored: %s",
                               filename, att_id, kind[:-1], title, problem)
                failures += 1
                continue
            if self.dry_run:
                logger.info("[DRY] would upload attachment '%s' to %s %s",
                            filename, kind[:-1], new_cid)
                self._progress.mark_item_done("attachments", marker)
                self._not_read.discard(gap)
                continue
            try:
                self._become_editor(f"{kind}:{old_cid}")
                self.client.upload_file(
                    f"/rest/api/content/{new_cid}/child/attachment",
                    str(local), filename=filename,
                )
                self._progress.mark_item_done("attachments", marker)
                self._not_read.discard(gap)
            except (ConfluenceApiError, OSError) as exc:  # a lost connection is an OSError
                # It counts for this file only: one that can't be read or is too big for
                # the network must not keep the rest from being restored. On a dead line
                # there is no point in trying them all.
                logger.warning("Attachment upload failed (%s): %s", filename, exc)
                failures += 1
                if isinstance(exc, RequestException):
                    self.client.check_connection()
        return failures

    # ------------------------------------------------------------------
    # Phase 6 — comments
    # ------------------------------------------------------------------

    def _restore_comments(self, bdir: Path) -> int:
        """Restore footer comments (top-level). Inline comments are skipped.

        Returns the number of footer comments not created.
        """
        by_page: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        for rec in self._load(bdir, os.path.join("comments", "footer.json"), default=[]):
            page = (rec.get("contentType", "pages"), str(rec.get("contentId")))
            comment = rec.get("comment", {})
            # By id, because the backup holds a comment twice if Confluence has listed it,
            # or its page, twice.
            by_page.setdefault(page, {}).setdefault(str(comment.get("id")), comment)
        failures = sum(
            self._restore_comments_of(kind, old_cid, list(comments.values()))
            for (kind, old_cid), comments in by_page.items()
        )

        inline = self._load(bdir, os.path.join("comments", "inline.json"), default=[])
        if inline:
            logger.warning(
                "%d inline comment(s) were backed up but NOT restored: re-anchoring "
                "to text is unreliable via the API (see README). They remain in the "
                "backup for reference.", len(inline),
            )
        return failures

    def _restore_comments_of(
        self, kind: str, old_cid: str, comments: list[dict[str, Any]]
    ) -> int:
        """Restore the footer comments of one page or blog post.

        Returns the number of comments not created.
        """
        markers = [f"{kind}:{old_cid}:{comment.get('id')}" for comment in comments]
        done = [self._progress.is_item_done("comments", marker) for marker in markers]
        new_cid = self._progress.get_new_id(kind, old_cid)
        if all(done) or not new_cid:
            return done.count(False)

        # What tells a restored comment apart: the original date, which its attribution
        # note holds, and its words.
        traits = [self._date_and_words(comment) for comment in comments]
        dates = [date for date, _ in traits]

        def is_there(n: int, on_page: list[tuple[str, str]]) -> bool:
            """True if comment n is among those on the page although it isn't on record."""
            if dates[n] and dates.count(dates[n]) == 1:
                # Its words don't matter: Confluence may have added something to them.
                return any(date == dates[n] for date, _ in on_page)
            # The same date twice, or no note (atlas_doc_format): count the comments with
            # these words. Each one on record accounts for one of them.
            on_record = sum(d for d, trait in zip(done, traits) if trait == traits[n])
            return on_page.count(traits[n]) > on_record

        # On a page from an earlier run a comment can be there without being on record:
        # its answer got lost, or the run was killed.
        on_page: list[tuple[str, str]] = []
        if not self.dry_run and new_cid not in self._created_now:
            try:
                on_page = self._comments_on(kind, new_cid)
            except ConfluenceApiError as exc:
                logger.warning("Comments on %s %s not restored, because it is not known which "
                               "ones are there already: %s", kind[:-1], new_cid, exc)
                return done.count(False)

        for n, comment in enumerate(comments):
            if done[n]:
                continue
            value, unmapped = self._remap(
                self._with_footer(self._body_value(comment), comment, kind_label="comment")
            )
            missing = sorted(unmapped & self._content_ids)
            if missing:
                logger.warning("Comment on %s %s has to wait: it links to content that is not "
                               "restored yet (old id %s)", kind[:-1], new_cid, ", ".join(missing))
                continue
            if self.dry_run:
                logger.info("[DRY] would create footer comment on %s %s", kind[:-1], new_cid)
            elif not is_there(n, on_page) and not self._post_comment(
                kind, new_cid, value, lambda n=n: is_there(n, self._comments_on(kind, new_cid))
            ):
                continue
            done[n] = True
            self._progress.mark_item_done("comments", markers[n])
        return done.count(False)

    def _post_comment(
        self, kind: str, new_cid: str, value: str, is_there: Callable[[], bool]
    ) -> bool:
        """POST a footer comment, but never a second time.

        Confluence takes the same comment twice. So when the answer gets lost, the page
        is looked at before the comment is sent again. After a timeout Confluence may
        still be working on it; then it is left to the next run, which looks first, too.
        """
        payload = {
            "pageId" if kind == "pages" else "blogPostId": new_cid,
            "body": {"representation": self.rep, "value": value},
        }
        problem: Exception | str = ""
        for attempt in range(1, self.config.max_retries + 1):
            try:
                if self.client.post("/api/v2/footer-comments", payload, once=True).get("id"):
                    return True
                problem = "the answer has no id"
            except REQUEST_ERRORS as exc:
                problem = exc
            status = getattr(problem, "status_code", None)
            if status is not None and status < 500:
                break  # refused, so it isn't there
            self.client.wait_before_retry(attempt)
            try:
                if is_there():
                    return True
            except ConfluenceApiError as exc:
                problem = exc
                break
            if status == 504 or isinstance(problem, ReadTimeout):
                break
        logger.warning("Footer comment create failed on %s: %s", new_cid, problem)
        return False

    def _comments_on(self, kind: str, new_cid: str) -> list[tuple[str, str]]:
        """Return the original date and the words of every footer comment on a page now."""
        found = []
        for comment in self.client.paginate(
            f"/api/v2/{kind}/{new_cid}/footer-comments", params={"body-format": self.rep}
        ):
            value = self._body_value(comment)
            date, words = "", _words(value)
            note, end, _ = storage_to_text(value, limit=0).partition(NOTE_END)
            if end and note.startswith("[Originally created by "):
                date = note.rsplit(" on ", 1)[-1]
                # Cut out of the words, not out of the text: a "<b>" that somebody wrote
                # about is a word in there, and would be taken for markup.
                words = words.partition(_words(NOTE_END))[2].partition("]")[2]
            found.append((date, words))
        return found

    def _date_and_words(self, comment: dict[str, Any]) -> tuple[str, str]:
        """Return what ``_comments_on`` would return for a comment of the backup."""
        date = str(self._created_at(comment) or "unknown date") if self.rep == "storage" else ""
        return date, _words(self._body_value(comment))

    # ------------------------------------------------------------------
    # Phase 7 — labels
    # ------------------------------------------------------------------

    def _restore_labels(self, bdir: Path) -> int:
        """Re-apply page/blog labels (v1). Space labels are not API-restorable.

        Returns the number of pages and blog posts whose labels are missing.
        """
        failures = 0
        for entry in self._load(bdir, "labels.json", default=[]):
            kind = entry.get("contentType")
            old_cid = str(entry.get("contentId"))
            labels = entry.get("labels", [])
            if kind == "space":
                logger.info("Space-level labels are not restorable via API; skipping.")
                continue
            marker = f"{kind}:{old_cid}"
            if not labels or self._progress.is_item_done("labels", marker):
                continue
            new_cid = self._progress.get_new_id(kind, old_cid)
            if not new_cid:
                failures += 1
                continue
            body = [{"prefix": lab.get("prefix", "global"), "name": lab.get("name", "")}
                    for lab in labels if lab.get("name")]
            if self.dry_run:
                logger.info("[DRY] would add %d label(s) to %s %s", len(body), kind[:-1], new_cid)
                continue
            self._become_editor(marker)
            try:
                # v1 label endpoint expects a bare JSON array of {prefix, name}.
                self.client.post(f"/rest/api/content/{new_cid}/label", body)
                self._progress.mark_item_done("labels", marker)
            except ConfluenceApiError as exc:
                logger.warning("Label add failed on %s: %s", new_cid, exc)
                failures += 1
        return failures

    # ------------------------------------------------------------------
    # Phase 8 — properties
    # ------------------------------------------------------------------

    def _restore_properties(self, bdir: Path, contents: dict[str, list[dict[str, Any]]]) -> int:
        """Recreate content properties and space properties.

        Returns the number of properties that a later run can still set.
        """
        failures = refused = 0
        # The notes about the origin that `_set_provenance` could not leave. They come first:
        # a space that was restored before has such properties, too, and this restore counts.
        jobs = [
            (f"/api/v2/{kind}/{self._progress.get_new_id(kind, str(content['id']))}/properties",
             f"{kind}:{content['id']}", {"key": PROVENANCE_KEY, "value": self._provenance(content)})
            for kind, items in contents.items() for content in items
            if not self.dry_run and self._progress.get_new_id(kind, str(content["id"]))
        ]
        jobs += [
            (f"/api/v2/spaces/{self._new_space_id}/properties", "space", prop)
            for prop in self._load(bdir, os.path.join("properties", "space_properties.json"),
                                   default=[])
        ]
        for entry in self._load(bdir, os.path.join("properties", "content_properties.json"),
                                default=[]):
            kind = entry.get("contentType", "pages")
            old_cid = str(entry.get("contentId"))
            new_cid = self._progress.get_new_id(kind, old_cid)
            props = entry.get("properties", [])
            if not new_cid:
                failures += len(props)
                continue
            jobs += [(f"/api/v2/{kind}/{new_cid}/properties", f"{kind}:{old_cid}", prop)
                     for prop in props]

        for path, owner, prop in jobs:
            key = prop.get("key")
            marker = f"{owner}:{key}"
            if not key or self._progress.is_item_done("properties", marker):
                continue
            if self.dry_run:
                logger.info("[DRY] would set property '%s' on %s", key, owner)
                continue
            self._become_editor(owner)
            try:
                self.client.post(path, {"key": key, "value": prop.get("value")})
                self._progress.mark_item_done("properties", marker)
            except ConfluenceApiError as exc:
                if exc.status_code == 409:  # it is there already
                    self._progress.mark_item_done("properties", marker)
                elif exc.status_code in (400, 403):
                    logger.debug("Property '%s' not set on %s: %s", key, owner, exc)
                    refused += 1
                elif exc.status_code == 401:
                    raise RestoreError(
                        "Confluence does not accept the login any more. Renew the credentials "
                        "in .env and run the same restore again to go on from here."
                    ) from exc
                else:
                    logger.warning("Property '%s' not set on %s: %s", key, owner, exc)
                    failures += 1
        if refused:
            logger.info(
                "%d propert(ies) refused by Confluence. System properties can't be written, "
                "so this is usually nothing; the log file names them.", refused,
            )
        return failures

    # ------------------------------------------------------------------
    # Body / attribution helpers
    # ------------------------------------------------------------------

    def _body_value(self, content: dict[str, Any]) -> str:
        body = content.get("body") or {}
        fmt = body.get(self.rep) or {}
        return fmt.get("value", "") or ""

    def _with_footer(
        self, value: str, content: dict[str, Any], kind_label: str = "page"
    ) -> str:
        """Prepend an attribution footer (storage format only).

        ADF bodies are left untouched (provenance still goes to a property).
        """
        if self.rep != "storage":
            return value
        author = escape(self._author_label(content))
        created = escape(str(self._created_at(content) or "unknown date"))
        note = (
            f"<p><em>[Originally created by {author} on {created}"
            f"{NOTE_END} v{__version__}]</em></p>"
        )
        return note + value

    def _author_label(self, content: dict[str, Any]) -> str:
        account_id = content.get("authorId") or (content.get("version") or {}).get("authorId")
        if not account_id:
            return "unknown author"
        try:
            return self._user_name(account_id) or account_id
        except ConfluenceApiError:
            return account_id

    def _user_name(self, account_id: str) -> str | None:
        """Return a user's display name, or None if this site has no such user."""
        found, name = self._progress.get_cached_user(account_id)
        if found:
            return name
        try:
            user = self.client.get("/rest/api/user", params={"accountId": account_id})
            name = user.get("displayName") or account_id
        except ConfluenceApiError as exc:
            if exc.status_code != 404:
                raise
            name = None
        self._progress.cache_user(account_id, name)
        return name

    @staticmethod
    def _created_at(content: dict[str, Any]) -> str | None:
        """Original creation timestamp, or None.

        Pages/blogs carry a top-level ``createdAt``; comments carry it under
        ``version.createdAt`` instead.
        """
        return content.get("createdAt") or (content.get("version") or {}).get("createdAt")

    def _provenance(self, content: dict[str, Any]) -> dict[str, Any]:
        """Return original author/date/source-id as a machine-readable property."""
        return {
            "sourceId": str(content.get("id", "")),
            "authorId": content.get("authorId") or (content.get("version") or {}).get("authorId"),
            "createdAt": self._created_at(content),
            "sourceVersion": (content.get("version") or {}).get("number"),
            "restoredBy": f"confluence-space-backup-restore v{__version__}",
        }

    def _set_provenance(self, kind: str, new_id: str, content: dict[str, Any]) -> None:
        """Note on new content where it is from, which also tells a later run that it is ours.

        Content that has just been limited to some people is "not found" for a moment. What
        fails here is tried again together with the other properties.
        """
        if self.dry_run:
            return
        try:
            self.client.post(f"/api/v2/{kind}/{new_id}/properties",
                             {"key": PROVENANCE_KEY, "value": self._provenance(content)})
            self._progress.mark_item_done("properties", f"{kind}:{content['id']}:{PROVENANCE_KEY}")
        except ConfluenceApiError as exc:
            logger.debug("Could not set provenance property on %s %s: %s", kind, new_id, exc)

    def _space_description(self, space_meta: dict[str, Any]) -> str:
        desc = (space_meta.get("description") or {})
        for fmt in ("plain", "view", "storage"):
            value = (desc.get(fmt) or {}).get("value")
            if value:
                return value
        return f"Restored by confluence-space-backup-restore v{__version__}"

    # ------------------------------------------------------------------
    # Misc helpers
    # ------------------------------------------------------------------

    def _resolve_target_id(self, target_key: str, name: str | None = None) -> str | None:
        """Return the target space's id, or None if the key is free.

        With ``name``, a space that is called something else doesn't count.
        """
        data = self.client.get("/api/v2/spaces", params={"keys": target_key, "limit": 1})
        for space in data.get("results") or []:
            if name is None or str(space.get("name")).split() == name.split():
                return str(space["id"])
        return None

    @staticmethod
    def _creation_order(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return pages ordered parent-before-child (BFS from roots).

        Confluence puts a new page below its siblings, so they are created in the order
        that they have in the page tree.
        """
        pages = sorted(pages, key=lambda page: page.get("position") or 0)
        by_id = {str(p["id"]): p for p in pages}
        children: dict[str, list[dict[str, Any]]] = {}
        roots: list[dict[str, Any]] = []
        for p in pages:
            parent = p.get("parentId")
            if parent and str(parent) in by_id:
                children.setdefault(str(parent), []).append(p)
            else:
                roots.append(p)
        order: list[dict[str, Any]] = []
        queue = deque(roots)
        while queue:
            node = queue.popleft()
            order.append(node)
            queue.extend(children.get(str(node["id"]), []))
        return order

    def _note_unrestorable(self, bdir: Path) -> None:
        """Log a clear reminder of what was intentionally not restored."""
        perms = self._load(bdir, "permissions.json", default=[])
        if perms:
            logger.info(
                "Note: %d space permission assignment(s) were backed up but NOT "
                "applied (cross-tenant identity remap required). See permissions.json.",
                len(perms),
            )

    def _load(self, bdir: Path, rel: str, default: Any) -> Any:
        path = bdir / rel
        if not path.exists():
            return default
        try:
            return load_json(str(path))
        except (ValueError, OSError) as exc:
            raise RestoreError(f"can't read {rel} in the backup: {exc}") from exc

    def _run_phase(self, name: str, fn: Callable[[], int]) -> None:
        """Run a phase and note how much of it is missing afterwards."""
        logger.info("== Phase: %s ==", name)
        missing = fn()
        if missing:
            self._not_restored[name] = missing


def _stored_format(contents: list[dict[str, Any]]) -> str | None:
    """Return the format the bodies of a backup are in, whatever .env says now."""
    for content in contents:
        for body_format in ("storage", "atlas_doc_format"):
            if body_format in (content.get("body") or {}):
                return body_format
    return None


def _find_file(
    folder: Path, attachment: dict[str, Any], entry: dict[str, Any] | None
) -> tuple[Path | None, str]:
    """Return the file of an attachment, and what is wrong with it ("" if nothing is).

    Only the id is reliable: the name on disk may be cleaned up or cut. If several files
    have it, such as a damaged one that was kept next to its intact copy, one that fits
    is taken.

    Args:
        folder: The folder of the page in the backup.
        attachment: What Confluence said about it when the backup was made.
        entry: What the manifest says about its file. It is None for a file that was added
            by hand, and for one called *.log in a backup from before 1.0.3.
    """
    att_id = str(attachment.get("id", ""))
    where = f"attachments/{folder.name}"
    files = sorted(file for file in folder.glob(f"{att_id}_*") if file.is_file())
    problems = []
    for file in files:
        problem = _file_problem(file, attachment, entry)
        if not problem:
            return file, ""
        problems.append(f"its file {where}/{file.name} {problem}")
    if problems:
        return files[0], problems[0]
    path = entry.get("path") if entry else f"{where}/{att_id}_*"
    return None, f"its file {path} is missing in the backup"


def _file_problem(file: Path, attachment: dict[str, Any], entry: dict[str, Any] | None) -> str:
    """Say why a file can't be the one that Confluence had, or return ""."""
    try:
        size = file.stat().st_size
        if entry is not None and size != entry.get("size"):
            return f"has {size} bytes instead of {entry.get('size')}"
        if entry is not None and manifest.sha256_file(file) != entry.get("sha256"):
            return "has another SHA-256 than in manifest.json"
        # Versions before 1.0.3 saved a wrong download, too, with the checksum it had.
        reported = attachment.get("fileSize")
        if reported and size != reported:
            return f"has {size} bytes instead of the {reported} that Confluence reported"
    except OSError as exc:
        return f"can't be read: {exc}"
    return ""


def _is_refusal(problem: object) -> bool:
    """True if Confluence has said no, so that nothing was created.

    After a 5xx or a lost answer one of the attempts may have worked, and a rate limit
    says nothing about the attempts before it.
    """
    status = getattr(problem, "status_code", 0)
    return 400 <= status < 500 and status != 429


def _words(value: str) -> str:
    """Return the bare words of a body, without its markup and all spaces.

    Confluence adds ids and attributes to what it is sent. The words are the only part
    in which a stored text can be compared with the one from the backup.
    """
    try:
        document = json.loads(value)
    except ValueError:
        document = None
    if isinstance(document, dict):  # atlas_doc_format
        text = " ".join(_adf_texts(document))
    else:
        text = html.unescape(storage_to_text(value, limit=0))
    return "".join(text.split())


def _adf_texts(node: Any) -> Iterator[str]:
    """Yield every piece of text in an atlas_doc_format document."""
    if isinstance(node, dict):
        if isinstance(node.get("text"), str):
            yield node["text"]
        for child in node.values():
            yield from _adf_texts(child)
    elif isinstance(node, list):
        for child in node:
            yield from _adf_texts(child)


def _allowed(by_operation: dict[str, Any]) -> dict[str, tuple[set[str], set[str]]]:
    """Return the account ids and group names of each restricted operation.

    An operation that anybody may perform is not in the result.
    """
    out: dict[str, tuple[set[str], set[str]]] = {}
    for operation in ("read", "update"):
        restr = (by_operation.get(operation) or {}).get("restrictions") or {}
        users = {u["accountId"] for u in (restr.get("user") or {}).get("results") or []
                 if u.get("accountId")}
        groups = {g["name"] for g in (restr.get("group") or {}).get("results") or []
                  if g.get("name")}
        if users or groups:
            out[operation] = (users, groups)
    return out


def _ids(restrictions: dict[str, Any]) -> set[str]:
    """Return the ids of all users and groups in a list, as it is sent or as it is read."""
    found: set[str] = set()
    for kind, key in (("user", "accountId"), ("group", "id")):
        entries = restrictions.get(kind) or []
        if isinstance(entries, dict):  # an answer holds a page of results
            entries = entries.get("results") or []
        found |= {str(entry.get(key)) for entry in entries}
    return found


def _restriction_payload(
    allowed: dict[str, tuple[set[str], set[str]]], me: str
) -> list[dict[str, Any]]:
    """Build the v1 update array (a bare JSON array) in a form Confluence accepts.

    The user who sends it has to be in every list, and whoever may edit has to
    be able to view:
    https://community.developer.atlassian.com/t/88400
    https://community.developer.atlassian.com/t/103298

    Args:
        allowed: Account ids and group ids per restricted operation.
        me: Account id of the user who runs the restore.
    """
    lists = {op: (users | {me}, groups) for op, (users, groups) in allowed.items()}
    if "read" in lists and "update" in lists:
        lists["read"] = (
            lists["read"][0] | lists["update"][0], lists["read"][1] | lists["update"][1],
        )
    return [
        {
            "operation": operation,
            "restrictions": {
                "user": [{"type": "known", "accountId": u} for u in sorted(users)],
                "group": [{"type": "group", "id": g} for g in sorted(groups)],
            },
        }
        for operation, (users, groups) in lists.items()
    ]
