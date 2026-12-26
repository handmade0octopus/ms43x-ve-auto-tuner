# MS43X Custom Firmware files

Unmodified, gzip-compressed copies of the official definitions and stock binaries
of the [MS43X Custom Firmware](https://github.com/ms4x-net/MS43X-Custom-Firmware)
by the MS4X developers, taken from commit `6079a713ac877a0a76ac9de613fd2f8f2a07e3e2`
(24 Dec 2026). The source code of the firmware's modifications is in that repository.

They are licensed under the **GPL-3.0** ([LICENSE](LICENSE)), not under the MIT
license of the auto-tuner, which only reads them as data. `SHA256SUMS` lists the
checksums of the uncompressed files.

To add a new firmware version, put its 512K definition and stock binaries here
(`gzip -9n`), extend `SHA256SUMS`, and work through `core/firmware.py`: which maps
were renamed, rescaled or changed their meaning has to be checked by hand, in the
definitions **and** in the program code.
