# Confluence Space Backup & Restore

[![CI](https://github.com/davidmalko87/confluence-space-backup-restore/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/davidmalko87/confluence-space-backup-restore/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/confluence-space-backup-restore.svg)](https://pypi.org/project/confluence-space-backup-restore/)
[![PyPI downloads](https://img.shields.io/pypi/dm/confluence-space-backup-restore.svg)](https://pypi.org/project/confluence-space-backup-restore/)
[![Python](https://img.shields.io/pypi/pyversions/confluence-space-backup-restore.svg?logo=python&logoColor=white)](https://pypi.org/project/confluence-space-backup-restore/)
[![Confluence Cloud](https://img.shields.io/badge/Confluence-Cloud-0052CC.svg?logo=confluence&logoColor=white)](https://www.atlassian.com/software/confluence)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/davidmalko87/confluence-space-backup-restore/blob/main/LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#)
[![Round-trip](https://img.shields.io/badge/round--trip-verified-success.svg)](#-round-trip-verified)
[![Last commit](https://img.shields.io/github/last-commit/davidmalko87/confluence-space-backup-restore.svg)](https://github.com/davidmalko87/confluence-space-backup-restore/commits/main)
[![GitHub issues](https://img.shields.io/github/issues/davidmalko87/confluence-space-backup-restore.svg)](https://github.com/davidmalko87/confluence-space-backup-restore/issues)

Backup and restore individual **Confluence Cloud spaces** via REST API — pages, hierarchy, attachments, comments, labels, properties, restrictions, and blog posts. Resumable restore, with an interactive menu and CLI mode. The Confluence sibling of [jira-project-backup-restore](https://github.com/davidmalko87/jira-project-backup-restore).

> ⚠️ **A REST restore is content-faithful, not forensic.** It rebuilds pages, hierarchy, attachments, comments and labels — but **cannot** restore original authors, timestamps, or version history (Confluence Cloud has no API to set them). Read [Known Limitations](#%EF%B8%8F-known-limitations) before relying on this for disaster recovery.

---

## 🤔 Why?

Confluence Cloud has **no supported public API** for native space export or import ([CONFCLOUD-40457](https://jira.atlassian.com/browse/CONFCLOUD-40457), open for years):

- **Native import is UI-only** (Settings → Data management → Import spaces, site-admin) and **cannot overwrite** an existing space key — there's no way to automate or verify it end-to-end.
- **Native export** is reachable only through *undocumented* `.action` endpoints that Atlassian can change at any time.

So an **automated, verifiable** backup *and restore* must be built on the REST API. That's the backbone here. A native XML export is offered as an *optional, best-effort, off-by-default* high-fidelity artifact for manual import — never the primary guarantee.

---

## ✨ Features

| Feature | Description |
|---|---|
| **Space backup** | Current pages (storage format) + hierarchy, blog posts, attachments, footer/inline comments, labels, content & space properties, restrictions, permissions — what is *not* captured is listed under [Known Limitations](#%EF%B8%8F-known-limitations) |
| **9-phase restore** | Space → pages (parent-first) → blog posts → macro/ID remap → attachments → comments → labels → properties → restrictions; a private page is limited right after it is created |
| **Two-pass ID remap** | Rewrites `ri:content-id` references after new page IDs are minted, so include/excerpt/pagetree macros don't break |
| **New-space default** | Restore creates a **new** space; refuses an existing key without `--overwrite` + typed confirmation (see [Restore Safety](#%EF%B8%8F-restore-safety)) |
| **Homepage adoption** | Reuses the space's auto-created homepage instead of leaving a duplicate |
| **Multi-space** | Back up several spaces in a single run |
| **Resumable restore** | Re-run an interrupted or incomplete restore — finished items are skipped, missing ones are tried again (see [Restore Phases](#-restore-phases)). Backups are not resumable: each run writes a new folder, so re-run an interrupted backup from scratch |
| **Memory-efficient backup** | Pages/comments/attachments stream to disk during backup — large spaces won't OOM a small host. Restore, validation, CSV export and inspection load each JSON file (including all page bodies) into memory |
| **Dry-run mode** | Preview every restore action without making changes |
| **Rate-limit aware** | Exponential backoff; waits as long as Confluence asks for with `Retry-After` |
| **CSV export** | Export space content to CSV for reporting and sharing |
| **Backup inspection** | Content-type breakdown, page-status counts, disk size (menu option 6) |
| **Integrity validation** | Checks every backed-up file against its sha256, reads every JSON file, looks for the file of every attachment, and lists what could not be read during the backup |
| **Connection test** | Pre-flight: authentication + space listing |
| **Interactive menu + CLI** | Guided workflow, or `--backup` / `--restore` / `--export-csv` flags for scripts and cron |
| **Native XML export** | Optional best-effort high-fidelity ZIP for manual UI import (`--native-export`) |

---

## 🚀 Quick Start

### 1. Install

**Via PyPI (recommended)** — provides the `confluence-backup` command:

```bash
pip install confluence-space-backup-restore
pip install "confluence-space-backup-restore[ui]"      # optional: colored menu output (rich)
```

**Or as an isolated app with [pipx](https://pipx.pypa.io/)** — keeps its dependencies out of your global Python:

```bash
pipx install confluence-space-backup-restore
pipx install "confluence-space-backup-restore[ui]"     # with the optional extra
```

**Upgrade:**

```bash
pip install -U confluence-space-backup-restore         # pipx: pipx upgrade confluence-space-backup-restore
```

**Or clone and run from source** (development):

```bash
git clone https://github.com/davidmalko87/confluence-space-backup-restore.git
cd confluence-space-backup-restore
pip install -r requirements.txt
python main.py --help                                  # same flags as confluence-backup
```

> **Where files live:** `confluence-backup` reads `.env` from the folder you run it in, or from `--env PATH`; that file must exist even when the variables are already exported (exported values take precedence over the file). Backups and one log file per run (`confluence_tool_<timestamp>.log`) go to `BACKUP_ROOT` — default `./backups`, resolved against the current folder, not the `.env` location — so set an absolute `BACKUP_ROOT` for cron; CSV exports (`csv_export/`) and restore state files are written inside the backup folder you point them at. A clone behaves the same way (`python main.py` also reads `./.env`).

### 2. Configure

Create a file named `.env` in the folder you will run `confluence-backup` from (in a clone: `cp .env.example .env`) and add your Confluence Cloud credentials:

```ini
CONFLUENCE_URL=https://your-domain.atlassian.net/wiki   # /wiki is appended if omitted
CONFLUENCE_EMAIL=you@example.com
CONFLUENCE_API_TOKEN=your-api-token
```

The full template with every setting, `.env.example`, is not included in the PyPI package. To start from it instead:

```bash
curl -o .env https://raw.githubusercontent.com/davidmalko87/confluence-space-backup-restore/main/.env.example
```

Every command except `--help` and `--version` — including the offline `--list`, `--validate` and `--export-csv` — needs this file with the credentials filled in; otherwise it exits with `Config file not found` or a validation error.

> Generate an API token at [id.atlassian.com/manage-api-tokens](https://id.atlassian.com/manage-api-tokens). Auth is **Basic (email + token)** — no session-cookie refresh toil.

### 3. Run

**Help and interactive menu:**

```bash
confluence-backup --help          # all flags
confluence-backup                 # interactive menu
confluence-backup --version       # print the installed version
```

From a clone, use `python main.py` in place of `confluence-backup` — the flags and exit codes are identical.

```
==============================================================
  Confluence Space Backup & Restore  v1.0.4
==============================================================
  Site: https://your-domain.atlassian.net   Auth: API token   Backups: ./backups
--------------------------------------------------------------
  --- Backup & Restore ---
   1) Backup space(s)
   2) Restore space from backup
  --- Browse & Analyze ---
   3) List existing backups
   4) Validate backup integrity
   5) Export backup to CSV
   6) Inspect backup details
  --- Settings & Tools ---
   7) Test Confluence connection
   8) Show current configuration
   9) Cleanup incomplete backups
   0) Exit
```

**CLI — backup:**

```bash
confluence-backup --backup DOCS                                      # one space
confluence-backup --backup DOCS,TEAM --no-attachments                # several spaces, skip attachments
confluence-backup --backup DOCS --native-export --include-versions   # + native XML ZIP + version sidecar
```

**CLI — restore:**

```bash
confluence-backup --restore backups/DOCS_20260602_091819 --target-key DOCSR --dry-run    # preview, writes nothing
confluence-backup --restore backups/DOCS_20260602_091819 --target-key DOCSR --target-name "Docs (restored)"
confluence-backup --restore backups/DOCS_20260602_091819 --target-key TEAM --overwrite   # into an EXISTING space
```

**CLI — inspect & export:**

```bash
confluence-backup --list                                             # backups in BACKUP_ROOT
confluence-backup --validate backups/DOCS_20260602_091819            # is it whole and readable?
confluence-backup --export-csv backups/DOCS_20260602_091819          # CSVs -> <dir>/csv_export/
confluence-backup --env ~/.config/confluence-backup/.env --list      # use a .env stored elsewhere
```

**CLI reference:**

| Flag | Purpose |
|---|---|
| `-h`, `--help` | Show all flags and exit (works without `.env`) |
| `--version` | Print the version and exit |
| `--env PATH` | `.env` file to load (default: `./.env` in the current folder) |
| `--backup KEY[,KEY...]` | Back up one or more spaces (comma-separated) into `BACKUP_ROOT/<KEY>_<UTC timestamp>/` |
| `--no-attachments` | Backup: skip attachments (index and binaries) |
| `--include-versions` | Backup: also save the page version-metadata sidecar (`versions/`) |
| `--native-export` | Backup: also try the native XML space export (best-effort) |
| `--restore DIR` | Restore from a backup directory (requires `--target-key`) |
| `--target-key KEY` | Target space key — a new space unless `--overwrite` is given |
| `--target-name NAME` | Name for the new target space (default: the source space name) |
| `--overwrite` | Allow restoring into an existing space; asks you to type the key when run in a terminal, auto-confirms otherwise |
| `--dry-run` | Restore: preview every action without writing anything. It also reads every attachment to check it. The exit code is `1` if the preview finds something that a restore would leave out. What only Confluence refuses, such as a title that exists already, shows up in the real restore |
| `--list` | List backups in `BACKUP_ROOT` and exit |
| `--validate DIR` | Check a backup's files (sha256 + sizes, readable JSON, no attachment missing), list what the backup could not read, and exit |
| `--export-csv DIR` | Write pages/blogposts/comments/attachments CSVs to `DIR/csv_export/`; stops with an error if `DIR` is no finished backup or a file in it is damaged or missing |

Use one action per run: if several are given, only the first of `--list`, `--validate`, `--export-csv`, `--backup`, `--restore` runs and the rest are ignored.

Exit codes: `0` success · `1` failure, or a backup or restore with something missing (the last lines of the output say what) · `2` bad/insufficient arguments. Versions before 1.0.3 exited with `0` when items were missing, and 1.0.3 still could after the restore of a backup with gaps.

---

## 📦 What Gets Backed Up

| File | Contents |
|---|---|
| `space.json` | Space metadata + description |
| `pages.json` | Current pages with storage-format body (streamed); archived pages are not included |
| `blogposts.json` | Blog posts (streamed) |
| `attachments.json` | Attachment metadata index (streamed) |
| `attachments/<id>/` | Attachment binary files, streamed to disk as `<attachment id>_<name>`; characters that a disk refuses are replaced and long names are cut (the real name is in `attachments.json`). A download that doesn't have the size Confluence reports is not kept, but listed as a gap |
| `comments/footer.json` | Top-level footer comments on pages and blog posts (replies are not included) |
| `comments/inline.json` | Top-level inline comments on pages (metadata; see limitations) |
| `labels.json` | Page, blog, and space labels |
| `properties/*.json` | Content properties + space properties |
| `restrictions.json` | Who may view and edit each page and blog post (v1) |
| `permissions.json` | Space permissions |
| `versions/<pageId>.json` | Optional page version-metadata sidecar |
| `native/<KEY>_native.xml.zip` | Optional native XML export |
| `manifest.json` | File index + sha256, written when the run finishes. `complete` is `true` only if everything could be read; otherwise `not_read` lists the gaps. No `manifest.json` means that the backup was interrupted |

> **Backups made before 1.0.3** can still be restored, but run `--validate` on the ones you keep. Those versions could call a backup complete although a download had failed, and a text with U+2028, U+2029 or U+0085 in it (typical of text pasted from a PDF) broke a line in the middle of the JSON. `--validate` finds both. The broken lines are repaired while reading, with a warning, and the files stay as they are. Comments, labels or restrictions that could not be read left no trace, though, so a new backup is the safe choice. The restrictions of blog posts are not in there at all: private ones come back open, and the restore says so.

---

## 🔄 Restore Phases

Every finished item is recorded, so the same command can be run again after an interruption or a failure: it skips what is done and adds what is missing, including the comments, labels, files and restrictions of a page that could not be created before. A page waits until its parent page exists, and a comment until the page it links to by id exists. At the end the tool lists what is still missing and exits with `1`. What the backup itself lacks (`not_read` in its `manifest.json`) is listed separately, because only a new backup can bring that, not another run. A second run also fills gaps that versions before 1.0.3 left behind.

This also covers a connection that breaks in the middle of a request: a page or space that was created without an answer is found and used, and before a comment is sent again, the tool looks whether it has arrived. If a proxy answers in place of Confluence (its sign-in page has the status of a success), the restore stops, and the next run goes on.

| # | Phase | What happens | Endpoint |
|---|---|---|---|
| 1 | Space | Create the target space (new key by default) | `POST /rest/api/space` |
| 2 | Pages | Create parent-before-child; record old→new ID map; limit a private page before the next one is created | `POST /wiki/api/v2/pages`, `PUT /rest/api/content/{id}/restriction` |
| 3 | Blog posts | Create flat blog posts; limit private ones the same way | `POST /wiki/api/v2/blogposts`, `PUT /rest/api/content/{id}/restriction` |
| 4 | Remap | Rewrite `ri:content-id` + source-space `ri:space-key` references and the addresses of pages | `PUT /wiki/api/v2/pages` |
| 5 | Attachments | Compare each file with `manifest.json`, then upload it (idempotent PUT) | `PUT /rest/api/content/{id}/child/attachment` |
| 6 | Comments | Footer comments; author/date prepended as text | `POST /wiki/api/v2/footer-comments` |
| 7 | Labels | Re-apply page/blog labels | `POST /rest/api/content/{id}/label` |
| 8 | Properties | Recreate content & space properties | `POST /wiki/api/v2/{type}/{id}/properties` |
| 9 | Restrictions | Private pages are limited since phase 2 or 3. If a page only has a list of viewers, the API user was also its only editor so far, to be able to add its files and labels; lift that | `PUT /rest/api/content/{id}/restriction` |

Restore state is saved inside the backup directory, which therefore has to be writable: `restore_progress.json` (the target space and the finished items) and `id_maps.json` (old→new content IDs). (A `user_cache.json` from an earlier version is not used any more.) The state belongs to one target space — see [Restore Safety](#%EF%B8%8F-restore-safety) before restoring the same backup into a second one.

---

## ⚠️ Known Limitations

Most of these are **Confluence Cloud REST API constraints — not tool bugs**. The tool preserves everything it can and records the rest. Rows marked *(tool gap)* are things this version does not handle yet.

| Data | Status | Notes / degrades to |
|---|---|---|
| Page bodies (storage format) | ✅ Restored | round-trippable; an attribution paragraph is added at the top of each restored body |
| Page hierarchy (parent/child) | ✅ Restored | rebuilt via `parentId`, parent-before-child. *(tool gap)* Top-level pages other than the homepage are nested under the new homepage |
| Order of the pages in the tree | ✅ Restored | pages are created in that order. One that only a later run can create comes after its siblings |
| Page links (same space) | ✅ Restored | the editor stores links by **title**, which is preserved — they resolve natively in the new space. Links that hold the address of a page (written by scripts, and all of them with `BODY_FORMAT=atlas_doc_format`) are pointed at the restored page; short links (`/wiki/x/…`) and addresses of blog posts stay as they are |
| Cross-space links to the source space | ✅ Restored | `ri:space-key` rewritten source→target in the remap pass; links to *other* spaces untouched |
| Blog posts | ✅ Restored | flat. *(tool gap)* Confluence refuses a second post with the same title on the same day, and the restore creates all posts today. So only the first of several posts with one title is created; the others are reported as not restored |
| Attachments (latest version) | ✅ Restored | v1 content download/upload; original filename kept |
| Footer comments | ✅ Restored | top-level comments; original author + date added as a note at the top of the comment |
| Comment replies (footer + inline) | ❌ Not backed up *(tool gap)* | only top-level comments are read; replies are skipped |
| Labels (page/blog) | ✅ Restored | v1 |
| Page and blog post restrictions | ✅ Restored | set right after each page is created. The API user is always added, because Confluence refuses a list without it. If a page only has a list of viewers, the API user is its only editor until the end of the run, because Confluence lets nobody on such a list add files or labels; after an interrupted run, run the restore again. People and groups that don't exist on the target site are left out, with a warning; groups are matched by name. If Confluence refuses a list, the page is limited to the API user and reported as not restored. If the backup could not read who may view a page, the log names it: it may have been private and comes back open |
| The same restrictions **after 15 June 2027** | ❌ Needs a new version *(tool gap)* | the tool reads and sets them with the v1 endpoints `GET /rest/api/content/{id}/restriction/byOperation` and `PUT /rest/api/content/{id}/restriction`, and [Atlassian removes those on that day](https://developer.atlassian.com/cloud/confluence/changelog/). From then on a backup lists them all as gaps, and a restored private page stays open (the log names each one) |
| Pages the API user may not view | ❌ Not backed up | Confluence leaves them out of its lists without a word, so the backup can't report them. Use an account that may view every page of the space |
| Content / space properties | ⚠️ Best-effort | system-managed properties may reject writes; the number of refused ones is shown |
| Inline comments | ❌ Backup only | text re-anchoring is unreliable via API; kept in backup. *(tool gap)* Pages only — inline comments on blog posts are not backed up |
| Archived pages | ❌ Not backed up *(tool gap)* | backup reads current pages only |
| Folders, whiteboards, databases, Smart Link embeds, app custom content | ❌ Not backed up *(tool gap)* | only pages and blog posts are read; a page inside a folder (or under any of these) is restored directly under the space homepage |
| Failed attachment downloads / other failed reads during backup | ⚠️ Reported | listed in `manifest.json` under `not_read`; the backup is marked incomplete, `--validate` fails and the exit code is `1`. A restore from it brings back the rest, says in the last lines what the backup lacks, and exits with `1`, too. If the connection is gone for good, or a proxy answers everything with a sign-in page, the backup of that space stops and the next one is tried |
| Space labels | ❌ Not restored | no API to set space-level labels |
| Space permissions | ❌ Manual | cross-tenant identity remap; saved for review |
| **Original author / creator** | ❌ Not settable | becomes the API user; original → attribution note at the top of the body (storage format) **+** `original_provenance` property |
| **Original created / updated dates** | ❌ Not settable | become the restore run time |
| **Version history** | ❌ Not replayed | optional metadata sidecar only |
| **Page / content IDs** | ♻️ Reassigned | new IDs minted; old→new map kept |
| ID-referencing macros (`include`, `excerpt-include`, ID-rooted `children`/`pagetree`) | ⚠️ Remapped (defensive) | `ri:content-id` rewritten in a 2nd pass; unmapped refs break. Most Cloud links use titles (above), so this mainly covers macros/migrated content that embed a numeric content ID |

---

## 🛡️ Restore Safety

- **Default: a NEW space is created.** The tool refuses to modify an existing space key.
- **One backup directory keeps the state of one restore.** Before restoring the same backup into a *different* space (for example the real restore after a `SCRATCH` test), move `restore_progress.json` and `id_maps.json` out of the backup directory. Until then the tool refuses the second space and names both files. The same goes for a space that was deleted and created again. Start only one restore per backup directory at a time: two at once don't see each other's state and can post a comment twice.
- **The backup directory has to be whole.** If a JSON file that the restore needs has got lost, the restore stops before it creates anything. Without `restrictions.json`, for example, every private page would come back open. A missing or damaged attachment does not stop it. Each file is compared with its size and SHA-256 in `manifest.json` and with the size that Confluence reported before it is uploaded, and one that is missing or doesn't fit is left out. The log names the file, its place in the backup and its page, everything else is restored, and the exit code is `1`. Put an intact copy in its place and run the same restore again to add it. `--validate` finds such files without a restore. (Backups from before 1.0.3 don't list attachments called `*.log`. Of those only the size is compared.)
- **An interrupted restore goes on in the space it created**, without `--overwrite`. If somebody has edited a restored page in the meantime, a second run keeps their text and only corrects links in it.
- **Touching an existing space requires `--overwrite` *and* typing the space key to confirm** (the menu always prompts; non-interactive CLI honors the flag). Even then, restore is **additive** — it deletes no pages — but the existing space's **homepage title and body are replaced** by the backup's homepage (the previous version stays in page history).
- **A page whose title exists in the target space is refused**, together with all pages below it, and the exit code is `1`. So a restore into the space the backup came from is no way to get a deleted page back: the pages that still exist are refused, a deleted one returns only if it was directly below the homepage, the homepage goes back to its old text, and the homepage's comments are added a second time. Restore into a new space instead and move the page over.
- **Dry-run** (`--dry-run`) prints the full plan and writes nothing. If a restore from this backup has been started already, it shows what is left to do. The menu offers this preview first and then asks whether to restore for real.
- A **trashed (not-yet-purged) space key** is detected — restore stops and tells you to purge it (Settings → Data Management → Trashed Spaces) or pick another key.

---

## 🗜️ Native XML Export (optional, off by default)

With `NATIVE_EXPORT=true` / `--native-export`, each backup *also* attempts a native XML space export and stores the ZIP under `native/`. This is a high-fidelity DR artifact (preserves history/authors/timestamps) that you import **manually** via the Confluence UI ("Import a space").

> ⚠️ It drives **undocumented** endpoints that Atlassian can change without notice. It is best-effort (failure is logged, never fails the REST backup) and **unverified in this build** — confirm it works on a non-prod site before relying on it.

---

## 🔒 Data Handling & Security

- **Backups are stored UNENCRYPTED** — plain JSON plus attachment binaries (and, if enabled, a native XML ZIP). They contain **real space content**; securing/encrypting the backup directory is **your responsibility**.
- Gitignored by default — never commit: `backups/`, `*.log`, `csv_export/`, native `*.zip`/`*.xml`, and `.env`.
- **Logs can leak content**: the DEBUG file log records truncated API response bodies (page text). Treat log files as sensitive.
- Credentials live only in `.env` (gitignored). No site, space, email, or token is ever hardcoded.
- **Menu option 9 (*Cleanup incomplete backups*) deletes folders**, after it has listed them and you have said yes. It only takes subfolders of `BACKUP_ROOT` that are named like a backup (`<KEY>_<date>_<time>`) and have no `manifest.json`. A backup that another run is still writing looks the same, so check the time (UTC) in the name. A finished backup with gaps is never listed.

---

## ✅ Round-trip Verified

The REST backup→restore round-trip has been **proven end-to-end against a live Confluence Cloud site**, last with version 1.0.3 on 26 December 2026: a space with 57 pages, 3 blog posts, 27 attachments and 38 comments, private pages among them, was backed up, restored into a fresh space, and both the backup and the new space were compared with the original via the API, with a script that uses no code of the tool. **Page count, hierarchy and order, texts and their links, attachment bytes (SHA-256), labels, comments, properties and restrictions all matched**, with `BODY_FORMAT=storage` and with `BODY_FORMAT=atlas_doc_format`. A restore whose process was killed 14 times on the way and started again ended with the same result. The test suite repeats the round trip on every change, against a small fake server that follows Atlassian's rules. A backup is only proven once it has been restored end-to-end and verified; structural checks alone are necessary but not sufficient.

To prove it yourself on a non-prod site: `--backup SOURCE` → `--restore <dir> --target-key SCRATCH --dry-run` → `--restore <dir> --target-key SCRATCH`, then compare page count + hierarchy, bodies, attachment count + sizes, comments, and labels. Before restoring that backup anywhere else, move its restore state away (see [Restore Safety](#%EF%B8%8F-restore-safety)).

---

## 🗂️ Project Structure

```
confluence-space-backup-restore/
├── main.py                   # Clone convenience wrapper — same flags as confluence-backup
├── pyproject.toml            # Packaging metadata; defines the confluence-backup command
├── requirements.txt          # Python dependencies
├── .env.example              # Configuration template (not in the PyPI package)
├── CHANGELOG.md              # Version history
├── CONTRIBUTING.md           # Versioning and release process
├── LICENSE                   # MIT
│
├── confluence_tool/
│   ├── __init__.py           # Package version (__version__)
│   ├── config.py             # .env loader and validation
│   ├── auth.py               # Session builder (API token / cookie auth)
│   ├── api_client.py         # HTTP client with retry + rate-limit handling
│   ├── backup.py             # BackupManager — per-space backup
│   ├── restore.py            # RestoreManager — 9-phase restore
│   ├── macros.py             # Storage-format content-ID remapper
│   ├── native_export.py      # Optional native XML export (best-effort)
│   ├── manifest.py           # Manifest build/validate (sha256 + complete flag)
│   ├── progress.py           # Resumability tracker (target space, old→new ID maps, finished items)
│   ├── export.py             # CSV export and backup statistics
│   ├── menu.py               # Interactive CLI menu
│   ├── cli.py                # Console-script entry point (confluence-backup)
│   └── utils.py              # Logging, JSON streaming I/O, utilities
│
├── tests/                    # Offline pytest suite; runs whole backups and restores against a fake Confluence
├── .github/workflows/        # ci.yml (ruff + pytest), publish.yml (PyPI on GitHub Release)
│
└── backups/                  # Default BACKUP_ROOT (gitignored)
    ├── confluence_tool_<timestamp>.log   # One log file per run
    └── DOCS_20260602_091819/
        ├── manifest.json     # Completion marker + file index
        ├── pages.json
        ├── attachments/
        └── ...
```

---

## ⚙️ Configuration Reference

All settings live in `.env` (see [Configure](#2-configure)); variables already exported in the environment take precedence:

| Variable | Required | Default | Description |
|---|---|---|---|
| `CONFLUENCE_URL` | Yes | — | Cloud base URL, e.g. `https://your-domain.atlassian.net/wiki` (`/wiki` is appended if omitted). It has to start with `https://`, because every request holds your login. Only an address on this computer itself (`localhost`, `127.0.0.1` or `::1`) may start with `http://` |
| `CONFLUENCE_EMAIL` | Yes* | — | Account email for API token auth |
| `CONFLUENCE_API_TOKEN` | Yes* | — | API token — [generate here](https://id.atlassian.com/manage-api-tokens) |
| `CONFLUENCE_COOKIE_HEADER` | Alt* | — | Full `Cookie:` header value for SSO auth |
| `CONFLUENCE_VERIFY_SSL` | No | `true` | Set `false` to skip SSL verification |
| `BACKUP_ROOT` | No | `./backups` | Directory for backups and log files; a relative path resolves against the current folder |
| `PAGE_SIZE` | No | `250` | Items per API page (Cloud v2 max 250) |
| `MAX_RETRIES` | No | `5` | Total attempts per request, including the first; at least `1` |
| `READ_TIMEOUT` | No | `30` | HTTP read timeout in seconds for API calls (`0` = none); attachment downloads use a fixed 600 s, uploads have no timeout |
| `API_DELAY` | No | `0.2` | Seconds to wait between API calls |
| `CHUNK_SIZE` | No | `8388608` | Bytes per chunk for streaming downloads |
| `BODY_FORMAT` | No | `storage` | Format for backups: `storage` (recommended) or `atlas_doc_format`. A restore uses the format the backup was made in |
| `INCLUDE_ATTACHMENTS` | No | `true` | Back up attachments (index and binary files) |
| `INCLUDE_COMMENTS` | No | `true` | Back up footer + inline comments |
| `INCLUDE_BLOGPOSTS` | No | `true` | Back up blog posts |
| `INCLUDE_RESTRICTIONS` | No | `true` | Back up the restrictions of pages and blog posts |
| `INCLUDE_VERSIONS` | No | `false` | Save version-metadata sidecar (number, author, date, message; reference only) |
| `NATIVE_EXPORT` | No | `false` | Also attempt a native XML export (best-effort) |
| `NATIVE_EXPORT_TIMEOUT` | No | `1800` | Max seconds to wait for a native export |

> \* Either `CONFLUENCE_EMAIL` + `CONFLUENCE_API_TOKEN` **or** `CONFLUENCE_COOKIE_HEADER` is required.
>
> On/off settings count only `true`, `1` or `yes` (any case) as on. Any other value — including an empty one such as `CONFLUENCE_VERIFY_SSL=` — means **off**, so a blank `CONFLUENCE_VERIFY_SSL` disables certificate checks.
>
> A number that can't be read (`READ_TIMEOUT=30s`) or can't work (`CHUNK_SIZE=0`) is a configuration error: the tool names it and exits with `1`. An empty number means the default.

---

## 🐍 Requirements

- Python **3.10+** (tested on 3.10–3.14)
- [`requests`](https://pypi.org/project/requests/) >= 2.28
- [`python-dotenv`](https://pypi.org/project/python-dotenv/) >= 1.0
- Optional: [`rich`](https://pypi.org/project/rich/) for colored output (`pip install "confluence-space-backup-restore[ui]"`; in a clone: `pip install -e ".[ui]"`)

---

## 📝 Changelog

See [CHANGELOG.md](https://github.com/davidmalko87/confluence-space-backup-restore/blob/main/CHANGELOG.md) for the full version history.

## 📄 License

[MIT](https://github.com/davidmalko87/confluence-space-backup-restore/blob/main/LICENSE)
