# Changelog

## v0.3.1 (26 Dec 2026)

- **Changelog in the app:** click the version number at the bottom right.
- The hosted version shows a preview when its link is shared (Discord, WhatsApp, forums) and can be found with search engines. Your own instance stays unlisted unless you set `VE_PUBLIC_URL`.

## v0.3.0 (26 Dec 2026)

- **MS43X001 and MS43X002 definitions are built in.** The right one is selected from the version of the binary you load (512K or 64K). You can still add your own XDF.
- **Official stock binaries** of both versions can be used directly or saved.
- **Move a tune from MS43X001 to MS43X002, or back.** Your calibration goes onto the stock program of the other version; boot sector, VIN and coding stay yours. Before saving you see what was taken over, converted, left out or is new.

### Before you flash a moved tune

- Write the **complete** file (program and calibration) with the MS4x Flasher, which corrects the checksums. Keep a backup.
- Full load thresholds are not copied: MS43X001 compares air mass, MS43X002 pedal travel. They start with stock values.
- If you use boost control, set it up again from low boost. MS43X002 calculates it differently.
- With a flex fuel sensor: the new E85 maps of MS43X002 start with stock values.
- Beta versions of MS43X001 are refused, because their program code differs.
- The conversion was checked against the definitions and the program code of both versions. It has **not** been tested on an ECU yet.

## v0.2.0 (26 Dec 2026)

**If you used "AFR + fuel trims" or a lambda log with an earlier version, check that tune again.** Results of plain AFR mode change only where one of two widebands gave an implausible reading.

### Corrections

- **AFR + fuel trims:** both parts are now multiplied, `AFR / target * (1 + trims)`. Before, any non-zero trim made the tool ignore a remaining lean or rich error.
- **Lambda logs** work. Before, every sample was rejected. AFR or lambda is detected automatically, and stoich AFR can go down to 5 (E85 was refused).
- **Transient filter** works with millisecond timestamps and no longer compares the end of one log with the start of the next.
- **Two widebands:** an implausible reading from one bank is left out instead of averaged in. Selecting one bank also uses that bank's trims.
- **Filter rules** follow their column by name. Before, loading a different type of log could silently move a rule to another column.
- Sessions of the hosted version no longer disappear after a few minutes.

### New

- **Wideband delay compensation**, with a button that estimates the delay from your logs. Off by default.
- **Fuel cut filter** based on injection time (on by default, below 0.5 ms).
- **Protection against tuning twice:** saving is locked if a loaded log already shaped the loaded binary. Logs older than the binary are pointed out.
- **New interface:** progress steps, collapsible sections, an overview with a thumbnail of every table, keyboard navigation and a phone layout.
- TunerPro XDL import and loading files next to the exe, by [@Ohdeeeer](https://github.com/handmade0octopus/ms43x-ve-auto-tuner/pull/1). XDL files recorded with another ADX layout still need a CSV export.
- CSV files with semicolons and decimal commas.

## v0.1.1 (20 Oct 2026)

- TunerPro CSV exports can be read.
- The recent files list no longer shows the same file several times.

## v0.1.0 (19 Oct 2026)

- First public release.
