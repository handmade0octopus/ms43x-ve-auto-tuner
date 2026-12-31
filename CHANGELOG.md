# Changelog

## Unreleased

Wideband with stock sensors ("AFR × fuel trims", switch **each sensor where it is accurate**, on by default).

- Closed loop is corrected from the stock sensors, so a wideband offset is no longer written into the VE tables.
- Open loop is corrected from the wideband; a negative trim does not remove fuel there, and samples right after a
  transition, a fuel cut or a quick load change are left out.
- The wideband is checked against the stock sensors; fuel removal is limited, more so at high load.
- A lambda input still logged in volts is refused. The MS4X ADX channel names of those inputs are recognised.

## v0.3.3 (29 Dec 2026)

Better tuning with the stock lambda sensors, based on a contribution by mikeskvlip. **Check your last tune again if you** used the fuel trims of a log made with the MS43X002 ADX, or "Fuel trims only" on an engine with one upstream lambda sensor.

### Wrong corrections

- **MS43X002 ADX:** only the long term trim of bank 1 was found, the other three trims were ignored without a message. This affected "Fuel trims only" and "AFR × fuel trims". More spellings of other loggers are recognised as well.
- **One upstream sensor:** with "Fuel trims only" and both banks selected, the constant zero of the missing sensor halved the correction. Such a bank is left out now, and the result says so.

### Fuel trims only

- **Steady closed loop only** is a new switch, on by default. It uses a sample only when the ECU was really correcting: warm engine, closed loop, no fuel cut, enrichment or misfire, and a steady operating point. Switch it off to use every sample as before. It needs a timestamp and the coolant temperature.
- **Removing fuel is limited**, because no wideband confirms the result: at most 5% per cell and pass, and nothing from 85 kPa on. Cells are left alone where the banks differ by more than 7%. All three values are settings, and they apply with the switch off as well.
- The overview says when the limits held changes back instead of calling the result close to target.

### Logs

- XDL: the additive adaptation and the status flags are read. CSV: status columns with ON and OFF are read.

## v0.3.2 (28 Dec 2026)

Fixes from a detailed review by a user. **Check your last tune again if you** used your own XDF, tuned with a stoich AFR far below 14.7 (E85), or used smoothing.

### Wrong corrections

- **Own XDF:** equations written as `X/1024` or `X*0.001` were read as "no scale" and could write almost zero into the VE tables. They work now. A definition whose VE tables or axes use anything but a plain scale is refused. The built-in definitions were not affected.
- **E85:** the window for plausible readings did not follow the stoich AFR. At 9.8 it rejected everything richer than lambda 1.02, so a correct map was made richer and full load was never tuned. The window is now entered in lambda and fits every fuel.
- **Maximum change** also holds for cells that are already outside the range of the definition. Before, they were pulled into it in one step.
- **Smoothing** considers how many samples a neighbour cell has. Before, a single stray sample could move a well covered cell.
- **Active VE table** values outside 1 to 8 are left out and reported instead of being counted for VE 1 or VE 8.
- **Manifold pressure:** mbar, hPa and psi are recognised, sensor voltage and setpoint columns are no longer picked, and pressures no engine can have are left out.
- **Delay estimate** includes the fuel trims in "AFR × fuel trims" mode.

### New warnings

- Fuel trims were active in the logs, but the mode "Wideband AFR" ignores them.
- The binary does not name a known MS43X version. Saving is locked until you confirm.

### Other fixes

- Logs with commas in the title line are read.
- Windows: files of the same name no longer replace each other when dropped, and a failed "Save as" shows the reason.
- Windows: an interrupted write can no longer destroy the record of logs already used. If that file is damaged anyway, you are told.
- Hosted version: large uploads stay in memory on every setup, and uploads of unknown size are stopped at the limit.
- "Revert all tables" no longer shows "close to target".
- Own instance: the build scripts read `deploy/.env`, and `build.bat` checks that all packages are installed.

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
