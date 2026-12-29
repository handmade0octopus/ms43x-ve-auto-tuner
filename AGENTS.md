# MS43X VE auto-tuner — Agent Guide

A local/web tool that auto-tunes the eight MAP-based VE tables (VANOS overlap
steps 1–8) of a BMW Siemens MS43 ECU running the MS43X custom firmware
(speed-density mode), from CSV datalogs. Single FastAPI backend + Datastar
frontend; ships as a Windows exe, runs from source, or as a Docker container.

Never commit ROMs, XDFs, datalogs, real file paths or personal/operational
notes — the repo must stay free of anything that ties it to a specific
person, car or server. The only exception are the unmodified official MS43X files in
`firmware/` (GPL-3.0, see its README).

## Layout

```
server.py        FastAPI app: state, endpoints, HTML fragments, modes, entry point
core/xdf.py      XDF parsing, VE-table-family discovery, shared-axis resolution
core/logs.py     CSV log parsing, channel auto-guessing, MAP scale guess
core/firmware.py bundled MS43X versions, recognising a file, moving a tune between versions
core/xdl.py      TunerPro XDL v3 decoder (Logeditor MS43X layout only)
core/samples.py  per-log signal conditioning: time base, lambda, delay, bank merge
core/trims.py    finds the steady closed-loop samples for "Fuel trims only"
core/tuner.py    3D-histogram tuner: binning, correction modes, apply, write_binary
core/robustio.py  retry-hardened file IO (Windows AV/indexer locks)
CHANGELOG.md     release notes, also shown in the app
firmware/        official definitions + stock binaries, gzipped, with SHA256SUMS
web/index.html   single-page UI (server-rendered markers + Datastar attributes)
web/static/      style.css, vendored datastar.js (v1.0.4 — do not upgrade casually)
tests/           pytest suite on synthetic ROM / XDF / logs (conftest.py builds them)
deploy/          Dockerfile, docker-compose.yml, easy build scripts
legacy/          superseded PyQt desktop version, kept for reference only
```

## Non-negotiable conventions

- **Datastar v1 syntax only**: signals `$name`, actions `@post()/@get()`,
  colon modifiers (`data-on:click`, `data-attr:disabled`, `data-class:x`).
  Old v0 syntax (`data-on-click`, bare `post(...)`) is broken.
- Every `patch_elements` MUST pass `mode='inner'` — the default morph corrupts
  this DOM.
- The page is a static template with `<!--SERVER:name-->` markers; GET `/`
  replaces each marker with a server-rendered fragment. The server's `STATE`
  is authoritative; client signals only carry inputs.
- `data-bind` + `data-on:change` ordering works (bind fires before the post).
- An existing signal beats a re-rendered `<option selected>`. Fragments with bound
  inputs must be sent together with their signals, signals first — `updates()`
  does this per fragment group; add new bound inputs there and to `page_signals()`.
- Endpoints return `updates('group', …)` / `everything()`, never hand-picked patches.
- File IO goes through `core/robustio.py` (retries WinError 6/32-style locks).
- Run Python with UTF-8 (`-X utf8`). Do not write files with PowerShell
  `Set-Content -Encoding UTF8` (BOM + mojibake).

## Runtime modes

- **desktop** (default): pywebview app window; closing it stops the server.
  Native open/save dialogs run in a short-lived subprocess
  (`--pick <kind> --out <file>` / `--save <src> --out <file>`) because tkinter
  needs its own main thread.
- **web** (`VE_WEB=1` / `--web`): browser-only. No dialogs; uploads via
  `/api/upload` (drag & drop or hidden file inputs), downloads via
  `/api/download/*`. **Per-browser sessions**: a `ve_sid` cookie selects an
  `AppState` held in RAM (LRU 16, 24 h TTL) through a ContextVar proxy
  (`STATE` reads route to the request's session). Nothing is ever written to
  disk in web mode — no state.json, no uploads dir; the container is
  `read_only: true`.
- `--browser` (default browser instead of the window), `--no-ui` (headless).

## State rules (break these and things fail subtly)

- Only opening `/` or a POST creates a web session. `/healthz`, `/static` and other
  cookie-less GETs must not: the container health check once pushed every real
  user out of the LRU within minutes.
- State-changing POSTs run one at a time per session (`AppState.alock`); heavy work
  goes through `asyncio.to_thread`.
- Filter rules belong to a column NAME; indices are re-resolved for every new log
  layout (`_bind_rules`). An unmatched rule is inactive (`col == -1`) and reported.
- ALL AppState defaults belong in `AppState.__init__`. Module-level
  `STATE.x = ...` assignments do NOT reach new sessions (they only mutate the
  desktop default instance) — this caused a real bug once.
- `_sync_channels` only applies client channel overrides when the browser's
  `channelsLog` fingerprint (sent with the channel signals) matches the hash
  of the current log header. A stale tab must never clobber server-side
  channel detection. Empty/out-of-range values are ignored; `-1` is honored
  (explicit "not available").
- `state_store_path()` honors `VE_DATA_DIR`; desktop persistence only.
- Uploads capped by `VE_MAX_UPLOAD_MB` (default 256), also without a Content-Length. In web mode
  Starlette's spool limit is raised above that cap, or uploads over 1 MB would touch the disk.
- Desktop copies of dropped files live in `uploads/<content hash>/<name>`; `_prune_uploads()` removes
  those without a recent-files entry. Never make such a folder the start folder of a dialog.

## Tuning semantics (do not change casually)

- Correction modes: `afr` = AFR/target; `afr+trim` = AFR/target × (1+trim/100)
  (the wideband reads the mixture after the trims, so both parts count; the
  former "trim priority" ignored a remaining lean error); `trim` = `1+trim/100`
  only. `err` (E sums) intentionally stays the pure-AFR error.
- `trim` mode: the `steady` switch only selects samples (`core/trims.py`) and adds the additive
  adaptation; off = every sample. The limits `maxLean`, `leanMap` and `bankSplit` hold either way.
- `trim_banks()` drops a bank whose STFT is not logged or never moves (one upstream sensor).
  Never average such a bank in: its zeros halve the correction.
- `STEADY_KEYS` channels are only used and shown with that switch on.
- The plausible window is stored in LAMBDA (`lamMin`/`lamMax`) and multiplied by stoich; a fixed AFR
  window biases every fuel but gasoline.
- `_eq_scale()` returns None for anything but a plain positive scale, and `load_xdf()` refuses such VE
  tables/axes. Never fall back to 1.0: that wrote near-zero VE.
- `apply()`: a written value never leaves ±max change; the XDF min/max only limits, it never forces.
- The active VE table is numbered 1–8 by the ECU (`ip_nr_ip_ve__vo`, raw/256). Other values are
  invalid, not 0-based: reject them.
- Convert units before judging plausibility (lambda → AFR, ms → s), judge every
  bank on its own before averaging, and never compare samples across two logs.
- The wideband delay defaults to 0; "Estimate" picks the shift with the smallest
  spread inside a cell and changes nothing if there is no clear minimum.
- `ledger` records (log, VE before, VE after) hashes on every save/download; a
  loaded log found on the ancestry of the loaded VE tables locks saving. So does a binary without a
  known version string while a bundled definition reads it (`version_blocked()`).
- The *active VE table* channel is fractional: 4.3 means 70% VE4 + 30% VE5
  (samples split between adjacent tables when `blend_tables` is on).
- Only VE bytes of the output binary differ from the input — tests assert
  exact byte diffs, keep that invariant.
- Seeded default rule is `accelerator pedal (%) > 1` (throttle-on samples);
  `rules_seed_ver` v2 migrates old v1 `<`-defaults in desktop state.

## Firmware versions and transfer (`core/firmware.py`)

- `STATE.builtin` names the bundled definition in use, `None` = the user's own XDF. It
  follows the version string of a newly loaded binary, never a choice made by hand.
  The parsed definitions are shared by all sessions: read-only.
- A default definition is not "data": `has_data()` must stay False for new visitors.
- A transfer starts from the stock binary of the TARGET version and copies item by item.
  Never copy by address alone: some addresses hold something else in the other version
  (`FULL_LOAD`). Never copy by title alone either (`WRONG_ADDRESS`).
- An equation that differs between two definitions can be a corrected definition instead
  of a changed unit (`ip_ti_add_dly__vb`, `c_*_af_tar*`). Compare the machine code that
  reads the item and the stock raw values before adding a conversion.
- 002 compares boost duty cycles as signed words: 0x8000 as `c_bc_pwm_max` makes its
  limiter return 100% always. Keep converted values at 0x7FFF or below.
- The version string is not enough: beta builds carry it too. `program_changes()`
  compares the program code.

## Testing

`python -X utf8 -m pytest tests` (needs pytest + httpx; runs in web mode, in
process). Fixtures are generated in `tests/conftest.py` — never commit real
ROMs/logs. Every bug fix gets a test there. Further manual checks:
- Full-flow smoke: run `python server.py --no-ui --web --port 8123` with
  `VE_DATA_DIR` pointed at an empty temp dir, upload XDF+BIN+CSV via
  `/api/upload`, POST `/api/analyze`, GET `/api/download/bin` and diff bytes
  against the input (must differ in VE region only).
- Session isolation: repeat the flow with two cookie jars; a fresh jar must
  see a clean state and 404 downloads.
- Container smoke: `deploy/build-container.sh` then hit `http://localhost:8080`.

## Build & release

- Windows exe: `build.bat` (PyInstaller onefile, packs `web/` and `firmware/`, collects
  uvicorn + webview submodules). Kill running `MS43XVEAutoTuner` processes
  before rebuilding (file locks).
- `VE_PUBLIC_URL` (from `deploy/.env`) makes an instance public: indexable, sitemap, link preview
  with `web/static/preview.png`. Without it every page is `noindex`.
- Docker: `deploy/build-container.sh|bat` (build + run on :8080).
- Releases: set `APP_VERSION` in server.py, add its section on top of `CHANGELOG.md` (shown in
  the app and used as the release notes; only the Markdown `changelog_frag()` knows), push the matching `v*` tag — the GitHub
  workflow tests, builds and smoke-tests the exe and attaches it to the release.
  A release is finished once the hosted instance runs it as well: push `master`, wait for the tests, push the
  tag, wait for the release workflow, then deploy (operator script and notes are private, not in the repo).
  `APP_VERSION` is also the cache buster of the static files behind the CDN. Keep release notes honest about what changed.
