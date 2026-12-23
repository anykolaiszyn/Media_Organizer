# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Tkinter desktop app (+ CLI) that organizes photos/videos into `dest/YYYY/MM/` folders based on date metadata read via a bundled ExifTool executable. Windows-first; ships as a standalone EXE via PyInstaller with ExifTool bundled alongside it.

## Repo layout gotcha

The actual application package is nested one level down: **`media_organizer/`** (containing `app/`, `cli.py`, `tests/`, `ExifTool/`) sits inside this repo root. `media_organizer/` has no `__init__.py` — it's a namespace package — but every import in the codebase is fully qualified as `media_organizer.app.X`. This only resolves when the **repo root** is on `sys.path`, i.e. commands must be run from the repo root, not from inside `media_organizer/`.

The project is Windows EXE + CLI first: the GUI is what gets packaged into the standalone EXE, and the CLI is the headless/automation path. Running from raw Python source is a developer workflow, not the primary distribution path — see `README.md` (repo root) for the user-facing instructions.

Docker support was explored early in the project's history and deliberately dropped in favor of this local-first, standalone-EXE distribution model (see `media_organizer/TODO.md`'s "Won't fix" section) — don't reintroduce it without discussing first. A handful of stale historical files (old AI-collaboration prompts, a Dockerfile, ad-hoc debug scripts left over from earlier sessions, a `.bak` file, an empty duplicate `.spec` file) were removed as clutter; nothing in the current codebase depends on them.

## Commands

Run from the repo root (`E:\SecretProjects\Media_Organizer-1`):

```sh
# Setup (Python 3.10+, developed against 3.13). pytest is not in requirements.txt — install it separately.
pip install -r media_organizer/requirements.txt pytest

# GUI
python -m media_organizer.app.main

# CLI
python -m media_organizer.cli --source <src> --dest <dst> [--move] [--dry-run] [--tags TAG1 TAG2 ...]

# Full test suite
python -m pytest
# or
python run_tests.py

# Single test
python -m pytest media_organizer/tests/test_organizer.py::test_name -v

# Build Windows EXE (PyInstaller via the repo-root media_organizer.spec; wipes and
# recreates build_output/, copies media_organizer/ExifTool/ next to the exe)
./media_organizer/build_exe.ps1
```

There is no linter/formatter config. Pushing a `vX.Y.Z` tag triggers `.github/workflows/release.yml` (windows-latest: run tests, build the EXE, publish a GitHub Release with the zipped `build_output/`) — tagging is an outward-facing release, so don't push tags unprompted.

Design specs/plans for past major changes live in `docs/superpowers/` and known limitations / won't-fix decisions in `media_organizer/TODO.md`.

Useful env vars:
- `MEDIA_ORGANIZER_LOG_LEVEL` — `DEBUG`/`INFO`/`WARNING`/`ERROR` (default `INFO`)
- `MEDIA_ORGANIZER_MAX_WORKERS` — concurrent worker threads placing/copying files during a batch (default 3)
- `MEDIA_ORGANIZER_CHUNK_SIZE` — files per ExifTool invocation during extraction (default 200)
- `MEDIA_ORGANIZER_DEBUG` — when set, re-raises unexpected per-file errors during batch processing instead of just logging them

## Architecture

Pipeline, wired together by `app/ui_controller.py`'s `MediaOrganizerController`. Before anything runs, `app/utils.check_source_dest_overlap` (called from the GUI, the CLI, and `organize_batch`) rejects a missing source folder and a destination strictly inside the source, since the recursive scan would re-ingest already-filed output. Source == destination (in-place re-sort, e.g. after changing the tag order) and source inside destination are deliberately allowed — both rely on the samefile check in `_already_filed`.

1. **`app/scanner.py`** — walks the source folder for files matching `app/config.py`'s `SUPPORTED_FORMATS` (image/video extension lists — extend here for new file types). A `ScanReport` collects what it passed over (unsupported or deselected types, folders it could not open), which the summary shows so nobody erases a source that still holds files. The Recycle Bin and links/junctions are skipped, and a folder holding `VIDEO_TS.IFO` is left whole. `group_related` groups files by source folder and base name (RAW+JPG, `SIDECAR_FORMATS`); a sidecar is never sent to ExifTool, it borrows its photo's metadata so it lands in the same place.
2. **`app/metadata_extractor.py`** — `extract_metadata_batch(files, chunk_size=None, emit=None)` shells out to the bundled `exiftool.exe` once per chunk (~200 files, `-j -G -a -s`, JSON output; deliberately no `-api QuickTimeUTC`: Canon stores local time in the tags it converts, so 1am clips landed in the day before -- instead `config.DEFAULT_DATE_TAGS` puts iPhone's local-time `CreationDate` ahead of the UTC `CreateDate`; phones that store only UTC, e.g. Pixel, can still be filed a month late on a month's last evening; paths passed via a UTF-8 `-@` argfile with `-charset filename=utf8` and stdout decoded as UTF-8 — the Windows ANSI codepage on either side silently breaks non-ASCII file names or crashes the batch; matched back to input paths by the `SourceFile` field, never by list position), not once per file. A chunk that fails outright (timeout, crash, bad JSON) bisects into halves recursively until the one bad file is isolated as a per-file error dict (`{"error": ..., "type": ...}`), so one corrupt file never takes down a whole chunk. `select_datetime`/`select_earliest_datetime` are pure functions that pick a date from an already-fetched metadata dict (the first one that parses; an unparseable one only if there is nothing better) — exact tag matching (case-insensitive, but never a substring match: requesting `CreateDate` will not silently match `MediaCreateDate`), and ExifTool's own `0000:00:00 00:00:00` "no date" placeholder is filtered out as a candidate, not treated as a real value. `extract_metadata(file_path)` is a thin single-file wrapper over the batch function, kept for the GUI's interactive Metadata Viewer tab. Cancellation reaches a real, currently-running `Popen` via a single registered handle guarded by a lock (`cancel_exiftool()`), plus a `cancel_flag` callable passed down through the bisection: a killed run looks exactly like a crashed one, so without that check Cancel would restart the chunk in halves.
3. **`app/organizer.py`** — `organize_files(files, dest_folder, metadata_by_path, ...)` takes a pre-fetched `{path: metadata}` map (never fetches metadata itself) and turns each file's date into a `dest/YYYY/MM/` path via `_destination_for`. `place_group` (the actual move/copy; `place_file` is the one-file form) works under a lock per destination directory and compares content byte-for-byte on a name collision: an identical file is skipped (and deleted from the source on Move, since the data demonstrably survives), and the rest of the group takes the first `_1`, `_2`, ... that is free for every member, so a RAW never lands beside someone else's JPG. Copies go to a `.mo_tmp_*` file that `os.rename` (which refuses to replace on Windows) then gives its real name, so a killed run leaves no partial file under a real name; the next run removes the leftover. A candidate that *is* the source file (`os.path.samefile` — sorting a library in place, source inside dest) is checked before the identical-content rule, or Move would delete the only copy. The compare-and-delete on a Move runs under one global lock (`_delete_lock`): with only the per-directory lock, two workers swapping identical twins between folders each deleted the other's file. A Move across drives fsyncs the copy before deleting the original. Nothing is ever silently overwritten, and re-running against the same source/dest is idempotent. Error dicts split two ways by `type`: `'unreadable'` (ExifTool read the file and reported an `ExifTool:Error`, e.g. "Entire file is binary zeros" — a fact about the file) is filed under `unreadable/`, with the reason kept in the results DB; any other error (timeout, crash, missing ExifTool — says nothing about the file) is **left in place**, since filing it would unsort an already-filed file during an in-place re-sort. Files that read fine but have no date go to `no_metadata/`; a date string that fails to parse goes to `unsorted/`.
4. **`app/ui_controller.py`** — `organize_batch` chunks `files` by `MEDIA_ORGANIZER_CHUNK_SIZE`, and for each chunk: calls `extract_metadata_batch` once, then organizes that chunk's groups (never split across chunks) through a `ThreadPoolExecutor` bounded by `MEDIA_ORGANIZER_MAX_WORKERS` before moving to the next chunk. Every file's outcome is written to a per-process temp SQLite DB (`app/batch_results_db.py`, one file at `%TEMP%/media_organizer_batch_<pid>.sqlite3`, guarded by a lock since the connection is shared across worker threads) so the UI can paginate/export results (with each file's destination, problems first) without holding everything in memory. `cli.py` runs this same `organize_batch` (with a logging `emit`) rather than its own pipeline, so the GUI and CLI follow identical rules. Progress, cancellation, and scan status are all published as typed events (`app/batch_events.py`: `Scanned`, `FileStarted`, `FileDone`, `ExtractionProgress`, `LogLine`, `Question`, `Finished`, plus `Scan*` variants) through a single `emit` callable — the controller has no knowledge of Tk. The aggregation loop never breaks early on cancellation (it drains every submitted future to keep `Finished.counts` accurate — `ThreadPoolExecutor.__exit__` waits for them regardless, so breaking early only loses counts, not time); the "cancelled" log line is emitted once, after the loop, whichever phase was interrupted. `keep_awake` stops the PC sleeping during a batch, and `space_shortage` triggers `confirm(text)` before the first file; the GUI answers it by putting a `Question` on the queue and blocking the batch thread until the pump replies.
5. **`app/main.py`** — the GUI backs `emit` with a `queue.Queue`, drained on the Tk main thread via `root.after(100, ...)`. The same tick updates a status line from the process's own disk-I/O counters (`utils.process_io_bytes`), since one multi-GB file leaves the progress bar still for minutes. Closing the window mid-batch cancels and keeps it open until `Finished`, because the process outlives the window anyway. No worker thread touches a widget, a `tk.*Var`, or `messagebox` directly.

### Windows subprocess handling

`app/exiftool_check.get_exiftool_path()` resolves the ExifTool path differently depending on whether the app is frozen (`sys.frozen`, PyInstaller build → `ExifTool/` next to the EXE) or running from source (→ `media_organizer/ExifTool/`). Plain ExifTool subprocess calls would flash a console window on Windows; what prevents that is the hidden `STARTUPINFO`/`SW_HIDE` passed on each `subprocess.run` call in `metadata_extractor.py`. That is the only mechanism — keep it on any new ExifTool invocation you add.

`main.py` previously also reassigned `subprocess.Popen`/`run`/`call` globally at import time. That is gone, and must not come back: it sat after the `if __name__ == "__main__"` block so it never applied while the app was running, and because `asyncio.windows_utils` does `class Popen(subprocess.Popen)`, replacing `Popen` with a function made `import asyncio` raise `TypeError` — which aborted pytest collection and meant the suite could not run at all. `tests/test_main_imports.py` guards against regression by importing `main` in a fresh interpreter and asserting the `subprocess` module is unmodified.

### Logging

`app/logger.py` is a small custom `Logger` (not stdlib `logging`), exposed as the singleton `logger` and the `log` alias (`logger.info`). Level is read from `MEDIA_ORGANIZER_LOG_LEVEL` at construction time. It prints to the console only; the on-screen log widget shows `LogLine` events, so anything a GUI user must see has to be emitted as one.
