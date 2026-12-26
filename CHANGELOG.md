# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and the project adheres to
[Semantic Versioning](https://semver.org/).

## [1.0.4] - 2026-12-26

Four corrections, found by trying out 1.0.3 the way a new user would. Backups are made
as before.

**Scripts that restore a backup with gaps:** `--restore` now ends with 1 if the backup
itself lacks something (`not_read` in its `manifest.json`), also with `--dry-run`. It
could be 0 before.

**If you have restored a backup with an earlier version, run `--validate` on it.** If it
reports a damaged attachment, the damaged file may be in Confluence now. The restore
does not send a file twice, so replace it there by hand.

### Fixed
- **A damaged attachment was uploaded without a word.** If a file in the backup folder had
  been cut off or changed, the restore put it on the page and called itself complete. Now
  it compares each file with its size and SHA-256 in `manifest.json` first, and with the
  size that Confluence reported, because versions before 1.0.3 could save a wrong download.
  A file that is missing or doesn't fit is left out, and the log names it, its page and
  what is wrong. Everything else is restored, and the exit code is 1. `--dry-run` finds
  such files, too, so it now reads every attachment.
- **The restore of a backup with gaps called itself complete.** If the comments, labels or
  restrictions of a page could not be read during the backup, the last line was "Restore
  complete." and the exit code 0. The last lines now say what the backup lacks, how much
  of it, and that only a new backup can bring it.
- **The login could be sent unencrypted.** The notes for 1.0.3 called a `CONFLUENCE_URL`
  without `https://` a configuration error, but one with `http://` was still accepted. It
  is now accepted only for `localhost`, `127.0.0.1` and `::1`.
- **The menu said "Restore finished." after a preview**, although nothing had been
  written, and it never asked about the real restore. It now says that this was the
  preview and asks whether to restore for real. A yes goes on with the same backup and
  space key, and an existing space has to be confirmed as always.
- A preview that found a problem said "Restore finished, but not restored". It now says
  what a restore would leave out.
- README: a missing backup file stops the restore only if it is a JSON file. The page now
  says what happens with a missing or damaged attachment.

## [1.0.3] - 2026-12-26

The backup and the restore now run in the test suite against a fake Confluence,
end to end. That and an audit of the code turned up the bugs below.

**Run `--validate` on the backups you keep.** Up to 1.0.2 a backup could be called
complete although an attachment was missing, and it could hold JSON that the tool
itself was not able to read. `--validate` now finds both. Broken JSON lines are
repaired while reading, with a warning; if anything else is reported, take a new
backup. Comments, labels or restrictions that 1.0.2 failed to read left no trace, so
a new backup is the safe choice anyway.

**If you restored a space with an earlier version, check its restricted pages:**
they may be open to everyone who can see the space. Running the same restore again
from the same backup folder limits them. Blog posts have to be checked by hand,
because earlier versions didn't save their restrictions.

### Fixed

#### Backup
- **One special character made a whole backup file unreadable.** If a text held
  U+2028, U+2029 or U+0085 (they come with text pasted from a PDF, for example), the
  backup broke the line inside the JSON. Backup and `--validate` reported success,
  and so did a restore that brought back none of the pages; the CSV export was empty.
  Restore, export and `--validate` repair files that earlier versions damaged while
  reading them; the files stay as they are, and each of the three characters comes
  back as U+2028. Running such a restore again now adds the pages.
- **Restrictions of blog posts were not backed up**, so they came back open.
- **A backup reported success after failures.** If something could not be read, it
  now says `"complete": false`, lists it under `not_read` in `manifest.json` and
  exits with 1, and `--validate` reports it. This includes the space permissions,
  and answers that are empty or a web page (from a proxy, for example) instead of
  data; those used to count as "there is nothing".
- **A cut-off or wrong download was saved as the attachment**, even the sign-in page
  of a proxy. The size is now checked, and a file that doesn't fit is a gap. A full
  disk no longer leaves half a file behind, which the restore would have uploaded.
- **A lost connection ended the run with a traceback**, and the other spaces were not
  backed up. It is now a gap. If the connection is gone for good, or a proxy answers
  everything with its sign-in page, the backup of that space stops with an error and
  the next one is tried.
- Attachments called `*.log` were not in the manifest, so `--validate` could not see
  that one was missing or damaged.
- Failed downloads were repeated without a pause. They now wait like all other
  requests, `Retry-After` counts for a 503, too, and a 401, 403 or 404 is final.
- Files with a very long name or a tab in it could not be saved, the latter on
  Windows only. The name on disk is now cleaned up and cut; the restored file has its
  original name.
- Half an emoji (a text cut in the middle of a character) ended the backup. It comes
  back as it was, only in the name of an attachment as `_`.
- Lists were cut short if Confluence sent an empty page of results before the end, or
  pointed to the same page again instead of the next one. The latter is now reported
  as a failure, because the rest can't be read.

#### Restore
- **Restricted pages came back open to everyone in the space.** Confluence
  refuses a restriction that doesn't name the API user, names somebody unknown or
  gives a group without its id. The restore logged that and went on. It now adds
  the API user, looks groups up by name and leaves unknown names out. If
  Confluence still refuses, the page is limited to the API user and reported.
  Restrictions are also set right after each page is created; they used to come
  last, hours later in a big space. If a page only has a list of viewers, the API user is
  its only editor until the end of the run: Confluence lets nobody on such a list add
  files or labels. If a private page may be open because the
  connection broke at the wrong moment, or because the backup could not read who may
  view it, the log names it. Backups from earlier versions don't hold the restrictions
  of blog posts, and the restore says so.
- **A second restore run did not finish the job.** If a page could not be created
  at first, its comments, labels, properties, restrictions and links were skipped,
  the phases were recorded as complete, and its child pages ended up under the
  homepage. When a later run created the page, all of that stayed missing. Now
  only finished items are recorded and a page waits for its parent, so running
  the restore again also fills gaps that 1.0.2 left behind (pages that 1.0.2 put
  under the homepage stay there).
- **Restore reported success after failures.** It now lists what is missing and
  exits with 1.
- **Text that somebody had edited after the restore was overwritten** when a later
  run had to correct links in the page. The edited text is now kept, however often
  the restore runs, and a page gets no new version if there is nothing to correct.
- **A comment was posted twice if the connection dropped or the server failed at the
  wrong moment.** The restore now looks whether a comment has arrived before it sends
  it again, also in a later run.
- **A page or space was lost for the restore if the connection dropped while it was
  being created**: every later run was refused because the title or the key existed.
  Both are now recognised and used, a page also in `atlas_doc_format`. So is the update
  of the homepage; without it all pages below were left out.
- **The sign-in page of a proxy passed for success**, because it comes with status 200.
  Everything the restore sent from then on (files, comments, labels, even restrictions)
  was recorded as restored and never tried again. The restore now stops, and the next
  run goes on.
- **Restoring one backup into a second space** either did nothing and reported
  success, or wrote into an existing space without `--overwrite`, because the
  state of the first restore was still in the folder. The restore now stops and
  says which files to move. Who exists on one site is no longer taken from the
  restore into another one: it dropped real users from restrictions or made a
  restriction impossible to set. `user_cache.json` is not used any more.
- **Damaged state or backup files were taken for empty ones**, which restored
  everything a second time or left it out. So was a backup file that had got lost:
  without `restrictions.json` every private page came back open. State files are now
  replaced in one step, and a damaged file or a missing backup file stops the restore.
- **The restore could end up with two homepages**, with all pages below the wrong
  one, if the new space could not be looked up at first. It now stops, and the next
  run goes on.
- If the backup folder can't be written, the restore stops before it creates
  anything. It used to create the space and fail with a traceback.
- `--dry-run` shows what is left to do if the restore has been started already, and
  refuses what the live run would refuse. The menu no longer asks for an overwrite
  confirmation when a restore only has to go on.
- Pages came back empty if `BODY_FORMAT` had changed since the backup.
- Links in comments still pointed to the old pages. A comment now waits until the
  page it links to exists.
- **Links that hold the address of a page still led to the old space.** The editor
  stores links to pages by title, which works in the new space, but scripts write the
  address, and `BODY_FORMAT=atlas_doc_format` knows nothing else. Such links now lead to
  the restored page.
- An expired login was counted as "properties refused by Confluence", and the restore
  called itself complete.
- **The pages of a restored space were in a mixed-up order.** They are now created in the
  order of the page tree, and blog posts oldest first.
- If the `original_provenance` property with the original author and date could not be
  set, it was missing without a word. It is now tried again, and reported.
- A lost connection ended the restore with a traceback. It now stops with a
  message, and a second run goes on from there.
- A failed user lookup was remembered as the user's name.

#### Command line and menu
- `--export-csv` wrote empty files and exited with 0 if the folder didn't exist or a
  file in it was damaged or missing. It now exits with 1 and writes nothing.
- `--backup` with an empty value, such as an unset variable in a cron job, exited
  with 0 or opened the menu. An empty value is now exit code 2.
- `--overwrite` failed with `EOFError` in scheduled jobs on Windows.
- *Test Confluence connection* crashed if there was no connection, and called an
  expired cookie a success. *Inspect backup details* crashed with a `TypeError`.
- With the optional `rich`, text in square brackets vanished from messages or ended
  the menu with an error.
- `python main.py` always exited with 0.

### Changed
- **Settings are checked.** A number that can't be read (`READ_TIMEOUT=30s`) was
  silently replaced by the default, and one that can't work (`CHUNK_SIZE=0`) saved
  every attachment as an empty file. Both are now configuration errors, and so are
  `MAX_RETRIES=0` and a `CONFLUENCE_URL` without `https://` or with the address of a
  page. An empty number still means the default.
- *Cleanup incomplete backups* lists the folders and asks before it deletes them. It
  only takes folders that are named like a backup and have no `manifest.json`. A
  finished backup with gaps is kept, since it may be the only copy of everything
  else.
- `--validate` reads every JSON file and looks for the file of every attachment, so it
  takes longer on a big backup.
- README: restrictions can't be backed up or restored after 15 June 2027 with this
  version, because Atlassian removes the endpoints; and pages that the API user may
  not view are missing in a backup without notice.
- Python 3.14 is supported. Building the package needs setuptools 77.0.3 or later.
- CI: the lint rules are named in `pyproject.toml`, so the pin on `ruff<0.16` is gone;
  the tests also run on Windows and on Python 3.14 and 3.15.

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
