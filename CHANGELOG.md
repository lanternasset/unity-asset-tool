# Changelog

All notable changes to this project are documented here. Versions follow `0.9.x` while the project is in beta.

## [0.9.31] — 2026-12-13

### Added
- **Bilingual UI (Chinese / English).** Language follows the system locale on first launch; a toggle sits in the header. All 88 interface strings and 12 placeholders are mapped, plus runtime status text, decoder-core messages, leftover checks and every `alert` / `confirm` dialog.
- GitHub Actions pipeline: the APK is built on every push to `img_apk/` and attached automatically when a release is published.
- `?lang=en` / `?lang=zh` URL parameter to force a language.

### Notes
- Real output folder names (`_替换`, `_视频`, `贴图`, `Sprite`, `音频`) stay Chinese on disk; the English UI explains them in a footnote instead of renaming them.

## [0.9.30] — 2026-12-12

### Added
- Three-stage timing report (`T_STAT`): object read / texture decode / PNG save, printed at the end of a run.
- `_SAVE_JOBS` saving thread pool, so PNG compression no longer blocks the decode loop.
- `peek_name()` fast path: on a resumed run, existing outputs are skipped by name without decoding.
- Front-end `busyBtn()` — "check leftovers" / "clean leftovers" now show a busy state.

### Fixed
- Progress could exceed 100% (`STATE["processed"] = idx + 1`).
- Disk writes on every object caused I/O storms; progress is now flushed on a timer (1.5 s state, 3 s log).

## [0.9.29] — 2026-12-12

### Added
- `faulthandler` now writes native crashes to `~/.unity_crash.log` instead of dying silently.

## [0.9.28] — 2026-12-12

### Added
- Memory guard: `RSS_LIMIT_MB = 1400` with `_drop_tex_cache()`, so long runs on large packages no longer get killed by the OS.

## [0.9.27] — 2026-12-11

### Changed
- Internal build-script cleanup; no user-facing changes.

## [0.9.26] — 2026-12-11

### Added
- Texture decode pipeline now uses the self-compiled `libtexdec.so` when available (ETC / ETC2 / ASTC / PVRTC / BC / ATC / Crunch), roughly 90–150× faster than pure Python.

### Fixed
- PNG compression level had no measurable effect (level 1 ≈ level 3, 20–21 ms); the real bottleneck was single-threaded texture decode, documented in the README.
