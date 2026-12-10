# SyncBridge

[![Tests](https://github.com/sternbj/syncbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/sternbj/syncbridge/actions/workflows/tests.yml)

A macOS menu bar app that keeps local folders and cloud folders (OneDrive, iCloud Drive,
Dropbox, Google Drive — anything under `~/Library/CloudStorage`) in sync — safely.

SyncBridge is for setups where you want your working files in a normal local folder
(fast, works with every tool, no placeholder files) and a mirrored copy in the cloud.
It runs a two-way sync on a schedule, propagates edits, renames and small batches of
deletions, and stops to ask whenever something could lose data.

## Features

- **Sync variants per pair**, as in FreeFileSync: *Two way*, *Mirror*, *Update* (copy new
  and changed files, never delete) and *Custom* (a direction for each kind of change).
- **Compare & Preview**: see what the next sync would do and change the action per file
  (copy the other way, delete, skip) before synchronizing.
- **Real-time sync** (optional): a pair syncs shortly after its files change.
- **Filters per pair**: include/exclude patterns, file size and "changed within N days".
  Filtered files are left alone on both sides, never deleted.
- **Versioning** of every deleted *and* overwritten file: folder per sync, time stamp in the
  file name or replace; maximum age, maximum and minimum number of versions per file.
  Alternatively move to the macOS Trash or delete permanently.
- **Fail-safe copies**: files are copied to a temporary name first, so an interrupted copy
  never damages the target.
- **Conflict rules** (two way): ask, resolve the safe cases only, keep the newer version,
  always keep local, or always keep the cloud version. The overwritten version is versioned
  first (with "delete permanently" it is not kept). "Safe cases" need no judgement: one
  version is shown to be damaged (an empty picture, video or Office file, an Office or zip
  file that does not open or fails its checksums, a PDF or PNG without its end; a
  password-protected Office file is not damaged), one picture or video is an interrupted
  copy of the other (not MP3: a shortened song can look the same), or the newer
  version has the same content or only adds to the older one. Same content means: an Office
  file saved again where only its save details (author, revision, dates, statistics) differ;
  title, subject and custom properties count; a text document (`.txt`, `.md`, `.html`, `.xml`,
  `.yml` and similar; not code, scripts or CSV) with other line endings or BOM (trailing
  spaces, blank lines and the way accents are stored count); JSON with the same data in another
  layout. Only adding means: plain text (`.txt`, `.md`, `.log`) with lines inserted
  and none changed or removed. Everything else stays open, also name conflicts, deletions,
  same-second saves and dates in the future (a wrong clock), which never count as newer.
  A damaged version loses whatever its date, and author priority never keeps one.
  A text file that stops in the middle of a line the other version continues is shown as
  "looks cut off", but stays yours to decide.
- **Conflict window** with modification dates, sizes, a short diff for text files and
  bulk actions ("Keep newer for all").
- **Suggestions without AI**: SyncBridge reads the text, last author and revision of
  Word, Excel and PowerPoint files and of text files. If one version contains everything
  in the other plus more, it is suggested with high confidence; if both sides have their
  own changes, it tells you a merge is needed.
- **Suggested rules**: SyncBridge remembers how you resolve conflicts. When you kept the same
  side in at least 10 conflicts of one folder of a pair in the last 90 days (you can change the
  number in Settings › Conflicts), never the other side and never merged both, it suggests a
  folder rule for that pair only ("Keep the version from this Mac in Projects/App"). The
  decisions belong to the pair's two folders: after you point a pair at other folders, it starts
  learning again, and a rule added from a suggestion no longer applies there. Folders that tools write
  to (logs, caches, `node_modules`, `DerivedData`) get a suggestion to stop syncing them in that
  pair (added to the pair's filter) once they cause conflicts. A notification announces each new suggestion once; it shows how many open
  conflicts it would close. Nothing changes until you click *Add Rule* in the Conflicts window,
  which then syncs that pair only;
  *Don't Suggest* means it never comes back. Deletions and name conflicts never count as evidence.
- **No conflicts from files saved during a sync**: when a file is saved again while a sync
  is still running, the next sync simply copies the newer save instead of reporting a
  conflict. A file changed on the other side right after the copy still is a conflict.
- **Pointing a pair at other folders is safe**: the next sync starts like a first sync (also
  when a local folder or mounted drive was replaced by another one at the same path), so files
  missing there never look deleted, and pending deletions or preview choices from the old
  folders are refused. If a folder or drive is swapped while a sync is running, that pair is
  skipped and its previous baseline is kept. Cloud folders under `~/Library/CloudStorage` (and
  network or non-APFS volumes without persistent inodes) are identified by path and volume
  without an inode, so recreating a cloud folder at the same path is not detected automatically
  (the deletion limit still protects against large batches). Nothing is deleted, copied or
  restored through a symbolic link.
- **Files changed during a sync are left alone**: a copy rechecks the target right before
  replacing it (after versioning the old copy); a file whose content changed meanwhile (e.g.
  while a conflict dialog is open) is looked at again on the next sync. Metadata-only changes
  (such as cloud hydration) do not block a copy while the content is unchanged.
- **Optional AI help, only when you ask**: explains what each side changed and which version
  it would keep, and proposes merges for text files. It never resolves a conflict by itself; a
  merge is only applied after you review and approve it, and both old versions are kept. If a
  file changes after the AI read it, its answer or merge is not applied; ask again.
  Use the plan you already pay for, or a key:
  - **ChatGPT plan** (Go, Plus, Pro) via OpenAI's "Sign in with ChatGPT" for open-source apps
  - **Claude plan** (Pro, Max) via your own signed-in Claude Code, run with all tools off;
    several accounts in `~/.claude*` folders can be picked
  - **Local model** (Ollama, LM Studio, llama.cpp) on this Mac or your network
  - Apple's on-device model, or an Anthropic, OpenAI or OpenRouter API key

  **Current models without updating the app**: once a week SyncBridge loads the model lists of
  OpenRouter, Anthropic and OpenAI and offers text models from the last 12 months, only the
  newest version of each family (Kimi K3 rather than K2, including open-source models on
  OpenRouter). When a newer version of your model comes out, a notification says so; it is
  switched only when you click Switch. Key and connection errors say what went wrong and what
  to do (wrong or deleted key, credits used up, no access to the model, service down, offline).

  Sign-ins and keys are stored in the Keychain. The subscription approach follows the
  open-source PDF reader [Folio](https://github.com/Forward-Future/folio).
- **Name conflicts** (names that differ only by capitalisation or by how a letter like
  "ä" is encoded) are settled with Keep Local / Keep OneDrive: the kept side's content
  and spelling go to both sides. Two colliding names on the same side (e.g. on a case-sensitive
  volume) are reported as a conflict when the other side does not already hold both names.
- **Safe deletions**: up to *N* new deletions per run are applied automatically; larger
  batches wait in *Pending Deletions*, where you can restore or delete by folder.
  Cloud deletions additionally land in the provider's recycle bin.
- **Rename detection**, including case-only folder renames on case-insensitive volumes.
- **Empty folders** are synced too (created and removed like files). A folder is only
  removed while it holds no files, and deleting the last file of a folder keeps the folder.
- **Never mistakes an outage for a deletion**: a missing or unreadable root, or a folder
  that cannot be listed, stops that pair. Single unreadable files are left untouched.
- **Exclusions** for build output, caches, app bundles and anything you configure.
- **Run a command after each sync** (gets `$SYNCBRIDGE_STATUS`).

## Requirements

- macOS 13 or later
- Nothing else to run it: the app ships its own Python
  ([python-build-standalone](https://github.com/astral-sh/python-build-standalone), standard
  library only). The build downloads it once and checks its SHA-256 checksum.
- To build: Xcode Command Line Tools (`xcode-select --install`) and internet access on the first build
- To use the engine without the app: Python 3.9+
- Optional: [`terminal-notifier`](https://github.com/julienXX/terminal-notifier) for notifications with the app icon

## Install

**Download for Apple Silicon (macOS 13+):** [SyncBridge 1.0.0 disk image](https://github.com/sternbj/syncbridge/releases/tag/v1.0.0). Open the `.dmg` and drag SyncBridge to Applications. This installer preview is not Apple-notarized, so macOS may show a warning at first launch. The release page includes the SHA-256 checksum, build recipe and matching source.

### Build from source

```bash
git clone https://github.com/sternbj/syncbridge.git
cd syncbridge
scripts/install.sh
```

This builds `SyncBridge.app`, copies it to `~/Applications`, creates
`~/Library/Application Support/SyncBridge/config.json` from `config.example.json`
and starts the app at login. Open **Settings…** from the menu bar icon to add your folder pairs.

## Configuration

Settings are stored in `~/Library/Application Support/SyncBridge/config.json`
(override with the `SYNCBRIDGE_CONFIG` environment variable). Everything can be edited
in the app; the file format is:

| Key | Meaning |
|---|---|
| `pairs` | List of folder pairs, see below |
| `conflict_rule` | `ask`, `safe` (decide only where no content can be lost), `newer`, `local` or `onedrive` |
| `folder_rules` | Fixed rules per folder, checked first: `[{"pattern": "Clients/**", "rule": "protect"}]`, optionally with `"pair": "Name"` to apply it in one pair only. Rules: `protect` (never delete; a deleted file is copied back), `keep_local`, `keep_onedrive`, `keep_newer`, `keep_older` (decide conflicts). The first match counts |
| `author_priority` | Names, highest rank first. When both versions of a Word, Excel or PowerPoint file were last saved by listed people, the higher-ranked one's version is kept |
| `rule_suggestion_min_decisions` | Same-side decisions in one folder before a folder rule is suggested (default 10) |
| `auto_delete_limit` | New deletions applied automatically per run (0 = always review) |
| `deletion_handling` | `versioning` (default), `trash` (macOS Trash) or `permanent` |
| `versioning_style` | `timestamp_folder` (default), `timestamp_file` or `replace` |
| `trash_dir` | Versioning folder (default: `<state_dir>/trash`) |
| `trash_retention_days` | Remove versions older than this (0 = keep forever) |
| `versioning_max_count` / `versioning_min_count` | Versions kept per file (0 = no limit) |
| `run_after_sync` | Shell command run after each sync |
| `sync_interval_minutes` | Schedule of the menu bar app |
| `exclude_dirs` | Folder names excluded anywhere (wildcards allowed) |
| `exclude_path_patterns` | Path patterns relative to a pair, e.g. `Projects/*/output` |
| `exclude_names` | File names excluded anywhere |
| `staged_exclude_path_patterns` | Exclusions activated only after their existing files were cleaned up in *Pending Deletions* |
| `state_dir` | Where the sync state lives (default: `…/SyncBridge/state`) |

A pair is `{name, local, onedrive, enabled}` plus optional sync options:

```json
{
  "name": "Photos",
  "local": "~/Pictures/Export",
  "onedrive": "~/Library/CloudStorage/OneDrive-Personal/Photos",
  "variant": "update",
  "direction": "to_onedrive",
  "filter": {"exclude": ["*.tmp", "Drafts/**"], "max_size_bytes": 2000000000, "max_age_days": 0}
}
```

`variant` is `two-way` (default), `mirror`, `update` or `custom`. Mirror and update need a
`direction` (`to_onedrive` or `to_local`). Custom needs `directions` with a value
(`to_onedrive`, `to_local` or `none`) for each of `local_new`, `local_changed`,
`local_deleted`, `onedrive_new`, `onedrive_changed` and `onedrive_deleted`.

## Command line

The engine is a single Python file and can be used without the app:

```bash
python3 engine/syncbridge.py --dry-run --verbose   # show what would happen
python3 engine/syncbridge.py --auto-delete         # sync like the app does
python3 engine/syncbridge.py --status              # last recorded state
python3 engine/syncbridge.py --preview             # planned actions as JSON
python3 engine/syncbridge.py --auto-delete --pairs Photos   # sync one pair
python3 engine/syncbridge.py --list-conflicts      # JSON, used by the app
python3 engine/syncbridge.py --help
```

## Development

```bash
python3 -m unittest discover -s engine/tests   # engine tests
(cd app && swift test)                         # app tests (needs Xcode, see CONTRIBUTING.md)
scripts/build-app.sh                           # build build/SyncBridge.app
```

The app (`app/`, SwiftUI) only calls the engine's JSON commands; all sync logic and its
safety rules live in `engine/syncbridge.py` and are covered by the tests. App logic that
stands on its own, such as the model list rules, has Swift tests in `app/Tests`.

## Feedback and contributing

Found a bug or have an idea? Use **Settings › Help & Feedback** (or the Help menu) in the app, or open an
[issue](https://github.com/sternbj/syncbridge/issues/new/choose). Pull requests are welcome — see
[CONTRIBUTING.md](CONTRIBUTING.md). If SyncBridge is useful to you, a star on GitHub helps others find it.

## License

Copyright (c) 2026 sternbj.

SyncBridge is licensed under the [GNU General Public License, version 3 only](LICENSE)
(`GPL-3.0-only`). See [third-party notices](THIRD_PARTY_NOTICES.md) for attribution and separate licenses.
