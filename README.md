# MS43X VE auto-tuner

Automatic tuning tool for the **BMW Siemens MS43** ECU running the
[MS43X custom firmware](https://www.ms4x.net/index.php?title=MS43X_Custom_Firmware)
in speed-density (MAP) mode. It reads your ROM binary and
CSV or TunerPro XDL datalogs, learns how far every cell of the eight MAP-based VE tables
(VANOS overlap steps 1–8) is off, and produces a ready-to-flash `.bin`.

Created by **[sorek.uk](https://sorek.uk)** · hosted instance:
**[ms43x.sorek.uk](https://ms43x.sorek.uk)**

## Stock lambda sensors (closed loop, no wideband)

Choose *Fuel trims only*. With **steady closed loop only** switched on (the default) the
correction is STFT + LTFT plus the additive adaptation, and a sample counts only when the
loop is closed (flags and a moving STFT), the engine is warm (75 °C), there is no fuel cut,
full load, enrichment or misfire, the loop has been undisturbed for 2 s and RPM, MAP and VE
table have been steady for 1.5 s. Switched off, every sample that passes the filters counts.

Both banks are used. A bank whose STFT is not logged or never moves, as on an engine with
one upstream sensor, is left out; a bank can also be chosen by hand.

By default at most 5 % fuel is removed from a cell per pass, nothing is removed at 85 kPa
and above, and a cell is left alone when the banks differ by more than 7 %. All three are
settings. Full load is **not** calibrated. Reset the fuel adaptations after flashing.

Log: RPM, MAP, active VE table, STFT and LTFT (multiplicative), coolant temperature and
time are required; additive adaptation, injection time, Lambda Control 1/2, Full Load, fuel
cut, warm-up, catalyst heating and misfire flags are recommended.

## The community behind it

This tool only makes sense together with the MS4x community's work:

- **[MS4x.net](https://www.ms4x.net/)** — the MS4x wiki and community; reverse-
  engineered documentation, definition files and tools for Siemens MS4x ECUs.
- **[MS43X Custom Firmware](https://www.ms4x.net/index.php?title=MS43X_Custom_Firmware)**
  ([GitHub](https://github.com/ms4x-net/MS43X-Custom-Firmware)) — the custom
  firmware that adds speed-density / MAP-based load with eight VANOS-dependent
  VE tables to the MS43. This tool tunes exactly those tables.
- **[MS4x Flasher](https://www.ms4x.net/index.php?title=MS4x_Flasher)** —
  read/write your MS43 over OBD; use it to read the baseline ROM and flash the
  tuned result back.

## What it does

- **MS43X001 and MS43X002 built in**: both official definitions are included and
  the right one is selected from the version named in your binary (512K or 64K).
  Your own XDF can be added to the same dropdown; its VE tables and axes
  must use a plain scale such as `0.5*X` or `X/1024`. The official stock binaries are
  included too.
- **Move a tune between MS43X001 and MS43X002**, in both directions: see
  [below](#updating-ms43x001-to-ms43x002).
- **XDF-driven**: finds the `.ve<N>.` table family + shared RPM/MAP axes in any
  MS43 definition automatically (base offset applied, byte order auto-detected).
- **3D histogram accumulation**: every log sample is attributed by the *active
  VE table* channel — fractional values (e.g. 4.3) split 70/30 between adjacent
  tables, matching the ECU's VANOS interpolation — and spread bilinearly over
  the four surrounding MAP × RPM cells.
- **Correction source** (per sample):
  - *Wideband AFR vs target* — `AFR ÷ AFR target`
  - *AFR × fuel trims* — wideband plus stock sensors. The basic relation is
    `AFR ÷ target × (1 + trims/100)`; with **each sensor where it is accurate** (default):
    closed loop takes `1 + trims` from the stock sensors, open loop takes
    `AFR ÷ target` from the wideband (only trims that add fuel count). The wideband is
    checked in closed loop: corrected if it reads rich, ignored if it is off by more
    than 8 %. Removing fuel is limited, and tighter at high load. Switched off, the
    basic relation is applied to every sample.
  - *Fuel trims only* — `1 + (STFT + LTFT)/100`, lambda/AFR channels disabled
- **Wideband handling**: AFR or lambda (detected from the values), any stoich AFR,
  and compensation of the exhaust transport and sensor delay. The delay can be
  estimated from the logs. A bank with an implausible reading is left out
  instead of being averaged in.
- **Filters**: RPM window, plausible-lambda window (fits every fuel), warm-engine coolant threshold,
  fuel cut, transient slew limiter, plus **arbitrary value rules** — any logged
  column with an operator (`< ≤ > ≥ = ≠`) and threshold. A seeded default
  `accelerator pedal (%) > 1` keeps only samples with the throttle applied.
- **Protection against tuning twice**: a log that already shaped the loaded
  binary is recognised and saving is locked until you confirm. Logs older than
  the binary file are pointed out.
- **Per-cell parameter previews**: measured AFR, target, lambda, sample count,
  or **any** logged column (knock, IAT, pedal …) averaged into the grid.
- **Multiple logs**: add multiple logs — they must share identical
  headers (mismatches are rejected). Channels are auto-detected and re-mappable.
- **Outputs**: the tuned binary (only VE bytes differ from your original —
  everything else is byte-identical) and a full CSV change report.

## Download & run

### Hosted

Nothing to install — open **[ms43x.sorek.uk](https://ms43x.sorek.uk)**.
Every browser session is isolated and RAM-only: your ROM and logs are never
stored on the server.

### Windows standalone

Grab `MS43XVEAutoTuner.exe` from the
[**Releases**](../../releases) page and double-click it. A dedicated app window
opens (backed by a local server); closing the window stops the server.
Nothing is installed; your recent files are remembered in `%LOCALAPPDATA%\MS4X-VE-AutoTune`.

XDL import supports the Logeditor MS43X layout (TunerPro XDL v3 with 73-byte DATAREPLY packets). The decoder uses the Logeditor ADX wideband calibration on both banks (7.3125 AFR + 2.375 AFR/V × input voltage). For a different layout or wideband calibration, export a CSV using the matching ADX.

### From source

```sh
pip install -r requirements.txt pywebview
python server.py            # app window; --browser or --no-ui also available
```

### Docker (your own instance)

```sh
# Linux / macOS
./deploy/build-container.sh

# Windows
deploy\build-container.bat
```

Either script builds the image and serves the web UI on
`http://localhost:8080` (another port: `build-container.sh 9000`). The container keeps **no data on
disk at all** — every browser session lives in RAM only, so your ROM and logs
never touch the server's filesystem. Point more browsers at the same server and
each gets its own isolated session.

An instance is hidden from search engines by default. To run a public one, put its
address into `deploy/.env` as `VE_PUBLIC_URL=https://…`; that also enables the preview
of shared links.

## Workflow

1. Read your ROM with [MS4x Flasher](https://www.ms4x.net/index.php?title=MS4x_Flasher).
2. Load your binary → one or more datalogs. The matching definition is selected for you.
3. Check the auto-detected channel mapping, pick a correction source, tune filters.
4. **Analyze** → inspect the change maps (red = was lean, blue = was rich).
   Let the tool estimate the wideband delay. Later setting changes apply at once.
5. Save/download the tuned binary, flash it, verify.
6. Iterate with the tuned binary and **new** logs until the average change is below
   ~3% everywhere you drive. Logs always belong to the binary they were recorded with.

Keyboard: `O` overview, `A` all tables, `1`–`8` single table, `←` `→` previous / next.

## Updating MS43X001 to MS43X002

Load your 512K binary and choose **Update to MS43X002**. The tool starts from the
stock MS43X002 file of your engine, because the program code differs as well, and
moves your calibration into it:

- Maps that moved to another address or were renamed are followed. Maps that were
  split into ron98 and E85 receive your values in the ron98 half.
- Boost controller duty cycles are converted, since MS43X002 stores them in another
  unit, and stay just below 100% because its limiter compares signed numbers.
- The full load thresholds are **not** copied: they are at the same address, but
  MS43X001 compares air mass and MS43X002 pedal travel.
- Boot sector, VIN and coding stay those of your file.

Before saving you see what was taken over, converted, left out or is new. Your logs
stay valid, because the VE tables are byte-identical. Beta versions of MS43X001 are
recognised by their program code and refused.

Write the **complete** file with the MS4x Flasher, which corrects the checksums. If
you use boost control, set it up again: MS43X002 calculates it differently. The
conversion was checked against the definitions and the program code of both versions,
not on every hardware combination.

## Safety / no warranty

> **This software is provided for off-road and closed-course use only.**
> Flashing a wrong binary can brick your ECU or damage your engine.
> Always verify the produced file, keep a backup of your original ROM, and
> review every changed cell before flashing.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED. See [LICENSE](LICENSE).

## Development

See [AGENTS.md](AGENTS.md) for architecture notes and build details. The
Dockerfile lives in [`deploy/`](deploy/). Continuous builds: the release
workflow packages the Windows exe for every `v*` tag.

## License

The files in [`firmware/`](firmware/) belong to the MS43X Custom Firmware and are
licensed under the GPL-3.0. Everything else: [MIT](LICENSE) © sorek.uk
