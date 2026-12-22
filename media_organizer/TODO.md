# TODO: Photo & Video Media Organizer App Roadmap

**Status:** Core organize/extract/GUI pipeline was substantially rewritten and verified (unit tests, multi-agent code review, and a real EXE build/launch) — see the commit history and `docs/superpowers/` for the specs, plans, and review findings behind that pass. Items below are what's genuinely still open, not a restatement of what already shipped.

## Open

### Correctness / robustness

- **Configurable ExifTool timeout.** Currently fixed (chunk timeout scales with chunk size, but the base constants aren't user-configurable). Worth exposing for users with very large or very slow files.

### User experience

- **Dark mode / theme toggle.**
- **"Retry Failed Files" in the summary dialog**, instead of requiring a full re-run (though re-running is now cheap and safe — see below).
- **Batch resume** after an interrupted run. Partially covered already: since re-running is idempotent (already-organized files are recognized and skipped), a naive "just run it again" gets most of the value; a dedicated resume UI would still save the re-scan/re-extraction cost.

### Platform

- **Cross-platform testing.** The app and its tests currently assume Windows (hidden-window subprocess flags, `%TEMP%`-based paths, the PyInstaller build targets Windows only). Linux/macOS behavior is unverified.
- **Installer/portable ZIP** for the EXE build, beyond the raw `build_output/` folder.

## Won't fix / not planned

- Docker support was explored early in the project's history and deliberately dropped in favor of a local-first, standalone-EXE distribution model. Don't reintroduce it without discussing first.
