# SquachTape R4 · experimental CYD firmware

Unofficial GPLv3 derivative of [SquachWatch-CYD v1.56.0](https://github.com/skizzophrenic/SquachWatch-CYD/tree/d5179a1d687151c5efeec63547b54021617c265d) by skizzophrenic and contributors. See [notice](../NOTICE.md) and [license](LICENSE). This directory contains the build source for `cyd-next`, not a full upstream mirror or an installer. Other targets are not supported here.

## Build without flashing

With PlatformIO Core, run from the repository root:

```sh
cd firmware
pio run -e cyd-next
```

PlatformIO downloads the platform and dependencies. The application image is `.pio/build/cyd-next/firmware.bin`. This is **not** a merged flash image. Check your exact board and installed partition map, back up the full device privately and have a verified recovery path before installing. Never write this app at offset zero. Upstream updates can replace these changes.

## Connect the read-only reader

R4 uses 921600 baud, 8N1. With exclusive access to your own unlocked board, obtain the station identifier locally using a trusted serial terminal: send `SQD1 ` followed by 32 fresh uppercase hexadecimal characters and a newline. The `SQR1` reply contains the echoed challenge, station identifier, boot session, build and checksum. Check the echo and `office-r4` build. Save **only** the 32-character uppercase station identifier in a private file outside this repository, owner-readable only. Close the terminal before starting the companion. Opening USB may reboot the device.

From the repository root on Linux, substituting your own CH340 port:

```sh
python3 -B -m squachwatch --local-serial --serial-port /dev/ttyUSB0 \
  --r4-pin-file "$HOME/.config/squachtape/station.pin" --state-dir "$HOME/.local/share/squachtape-r4"
```

Open the printed loopback URL and choose Connect. Use one reader and one state directory per device. The station identifier helps detect a mix-up; it is not authentication or anonymization. Neither checksums nor a boot identifier authorize an operator. Keep captures, identifiers, history and backups private.

## Differences from upstream (SquachTape, 2026-12-31 UTC)

- The unlocked LOG and compact SQD2 rows share a frozen detection snapshot. It expires after 25 seconds; the host applies a shorter 15-second validation deadline. Settings and suppression state are sampled separately and can change.
- The reader checks identity, session, checksum, count and row agreement. Missing or contradictory data does not become verified enrichment. A successful basic LOG alone is not a complete R4 read.
- The quiet build suppresses unsolicited diagnostic output at the source, including SDK logging. Boot, panic or opaque library output can still occur. Background diagnostic visibility is reduced.
- The firmware includes model locks, console escaping and SQM management support for Ignore, Watch, alert filtering and autoquiet. **It is not write-protected.** The R4 dashboard path does not enable those operations. Do not expose serial access over a network. Local Trust is not onboard Ignore.
