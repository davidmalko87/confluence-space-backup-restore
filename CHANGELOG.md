# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and the project adheres to
[Semantic Versioning](https://semver.org/).

## [1.0.3] - 2026-12-23

The backup and the restore now run in the test suite against a fake Confluence,
end to end. That turned up the bugs below.

**If you restored a space with an earlier version, check its restricted pages:**
they may be open to everyone who can see the space. Running the same restore again
from the same backup folder limits them. Blog posts have to be checked by hand,
because earlier versions didn't save their restrictions.

### Fixed
- **Restricted pages came back open to everyone in the space.** Confluence
  refuses a restriction that doesn't name the API user, names somebody unknown or
  gives a group without its id. The restore logged that and went on. It now adds
  the API user, looks groups up by name and leaves unknown names out. If
  Confluence still refuses, the page is limited to the API user and reported.
  Restrictions are also set right after each page is created; they used to come
  last, hours later in a big space.
- **Restrictions of blog posts were not backed up**, so they came back open.
- **A second restore run did not finish the job.** If a page could not be created
  at first, its comments, labels, properties, restrictions and links were skipped,
  the phases were recorded as complete, and its child pages ended up under the
  homepage. When a later run created the page, all of that stayed missing. Now
  only finished items are recorded and a page waits for its parent, so running
  the restore again also fills gaps that 1.0.2 left behind (pages that 1.0.2 put
  under the homepage stay there).
- **Restore and backup reported success after failures.** A restore now lists what
  is missing and exits with 1. A backup that could not read something says
  `"complete": false`, lists it under `not_read` in `manifest.json` and exits with
  1, and `--validate` reports it.
- **Restoring one backup into a second space** either did nothing and reported
  success, or wrote into an existing space without `--overwrite`, because the
  state of the first restore was still in the folder. The restore now stops and
  says which files to move.
- **Damaged state or backup files were taken for empty ones**, which restored
  everything a second time or left it out. State files are now replaced in one
  step, and a damaged file stops the restore.
- **A page was lost for good if the connection dropped while it was being
  created**: every later run was refused because the title existed. The restore now
  recognises such a page by its attribution note and goes on with it.
- **Files with a very long name or a tab in it could not be saved**, the latter on
  Windows only. The name on disk is now cleaned up and cut; the restored file has
  its original name.
- **Pages came back empty** if `BODY_FORMAT` had changed since the backup.
- Links in comments still pointed to the old pages.
- A page edited after the restore was overwritten if a second run had to correct
  its links.
- A lost connection ended the restore with a traceback. It now stops with a
  message, and a second run goes on from there.
- A failed user lookup was remembered as the user's name.
- One space that can't be read no longer stops the backup of the others.
- Lists were cut short if Confluence sent an empty page of results before the end.
- *Inspect backup details* in the menu crashed with a `TypeError`.
- `python main.py` always exited with 0.

### Changed
- *Cleanup incomplete backups* only deletes interrupted backups. A finished backup
  with gaps is kept, since it may be the only copy of everything else.

## [1.0.2] - 2026-10-18

### Changed
- **README:** install from PyPI with `pip` or `pipx` (plus how to upgrade), run it with the `confluence-backup` console
  command, and where `.env`, output and logs live; the docs were re-checked against the CLI and corrected.
- **CI:** pin `ruff<0.16` (0.16 changed its default rules and failed lint on unchanged code), and add a job that
  builds the sdist and wheel, runs `twine check`, installs the wheel and runs `confluence-backup --help`.

Docs and CI only — no code changes.

## [1.0.1] - 2026-06-02

### Fixed
- Comment attribution now records the original creation date (comments store it
  under `version.createdAt`, not top-level `createdAt`), so the footer note no
  longer shows "unknown date".

### Added
- Restore now rewrites `ri:space-key` on links that point back into the space
  being restored (source space key → target space key), so a link that carried
  the source key resolves in the new space. Links to other spaces are left
  untouched. (Most Cloud links are stored by title and already survive restore
  natively — this covers the cross-space edge case.)
- A pytest suite (offline unit tests) run in CI across Python 3.10–3.13.

## [1.0.0] - 2026-05-27

### Added
- Per-space backup over the Confluence Cloud REST API (v2 primary, v1 fallback),
  with streaming writes to disk for large spaces.
- Backs up pages (storage body) + hierarchy, blog posts, attachments (binaries),
  footer/inline comments, labels, content/space properties, page restrictions,
  space permissions, and an optional page-version metadata sidecar.
- Phased, resumable restore into a NEW space (parent-before-child page creation,
  two-pass `ri:content-id` macro/link remap), with dry-run preview.
- Restore safety: new-space default, `--overwrite` + typed confirmation guard,
  never deletes content.
- Original author/date preserved as a footer note plus an `original_provenance`
  content property (REST cannot set the live author/timestamp).
- Optional, best-effort native XML space export artifact (`--native-export`,
  off by default) for manual UI import.
- CSV export, backup statistics/inspection, sha256 integrity validation,
  connection test, config viewer, incomplete-backup cleanup.
- Interactive menu and argparse CLI; manifest with sha256 + `complete` flag.

### Verified
- Round-trip proven end-to-end against a live Confluence Cloud site: a space was
  backed up, restored into a fresh space, and diffed via the API — page count,
  hierarchy, and attachment bytes all matched.

### Empirically-found Cloud behaviors handled
- Attachment download uses the v1 content endpoint
  (`/rest/api/content/{id}/child/attachment/{attId}/download`); the
  `_links.download` link Atlassian advertises is deprecated and 401s under token
  auth.
- Attachment upload uses a non-browser User-Agent (a browser-like UA makes
  Confluence's XSRF filter reject the `X-Atlassian-Token: no-check` bypass) and
  PUT for idempotent re-runs.
- Restore adopts the space's auto-created homepage instead of leaving a duplicate.
- Space resolution uses `description-format=plain` (spaces accept PLAIN/VIEW only).

### Known limitations
- Cannot restore original timestamps, creator, or version history (Confluence
  Cloud API constraints). Inline-comment re-anchoring and space-permission
  re-application are not performed automatically. See the README limitations
  table for the full list and how each degrades.
- The native XML export path uses undocumented endpoints and is unverified in
  this release — confirm on a non-prod site before relying on it.
