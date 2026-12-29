# SquachTape

A local flight recorder for SquachWatch. View live USB reads, review saved sessions and annotate familiar signals without a cloud account or custom firmware. This unofficial companion counts observations, not people or physical devices.

![R4 telemetry showing a synthetic camera vendor and confidence in the inspector](docs/r4-telemetry.png)

*Offline previews use synthetic observations, addresses and simulated read activity.*

<details><summary>Preview the SCAN dashboard, observation log and Trust Center</summary>

![SCAN home screen with signal meters and the last hour of reads](docs/scan-2.9.png)

![SquachTape log and observation inspector](docs/command-center.png)

![Trust Center with a demo beacon and local decisions](docs/trust.png)

</details>

### Docker quick start

Run `docker compose up -d --build` from the source root. Open [the offline demo](http://127.0.0.1:8797/) at that exact address. It has no USB access. For a Linux device and volume setup see [the deployment guide](DISTRIBUTION.md).

**Upgrading?** Stop recording, shut down the companion, then back up and verify the entire private state directory or volume before replacing the application. The first history write can upgrade SQLite. Older versions cannot open an upgraded database. To roll back, stop the new version, preserve its state separately, then restore the complete matching pre-upgrade backup and previous application together. Do not point two instances at one volume or USB port.

Named recordings store the latest 256 reports in `recordings.json` independently of database expiry. Keep this file private alongside SQLite and workspace files. A restart interrupts a recording; it never starts a new one. New detail charts do not reconstruct earlier observations. See [Scanner and groups](UI28.md), [Analytics](ANALYTICS.md) and [Recording reports](RECORDINGS.md).

## Trust Center

Trust is a local decision about a reported type and exact address, not proof of the physical device or who owns it. A different address does not inherit trust. Review the observation and link it manually to equipment you recognize. An alias alone is not a trust decision. See [Trust Center](TRUST_UI.md) and [storage and API](TRUST.md).

The dashboard cannot change the board's Ignore or Watch lists. Local labels do not silence the board. Keep the entire state directory private and back it up together. Anyone with access to this unauthenticated interface can view and change local decisions. Keep it on loopback or a restricted network; do not use these labels to grant access.

## Viewing versus saving

- **Live monitoring** refreshes the current snapshot while the dashboard is visible and already connected in stock mode. Tabs share a single reader, targeting a 30-second cadence. Pause in each tab to stop requesting refreshes. A read already underway may finish. Monitoring does not save readings, connect USB, or start a recording.
- **Background collection** saves history on the host even when the browser is closed. Start or stop it explicitly. Pausing live viewing does not stop collection.
- **Named recordings** use that same collector for a manual or timed session with a report. Stop background collection before starting a recording. The live viewer follows the collector's chosen interval instead of inserting extra reads. A connected board may still have an old snapshot, particularly with a long interval or a failed read.

See [Monitoring](MONITOR.md) for the refresh rules.

## Try the offline demo first

From the extracted directory use Python 3.9+ with SQLite (standard library; no package install):

```sh
python3 -B -m squachwatch --snapshot packaging/demo.txt --state-dir .demo-state --port 0
```

Open the exact `http://127.0.0.1:…` printed in the terminal. Stop with Ctrl-C. The **OFFLINE SNAPSHOT** contains two invented observations. This command has no SSH or USB transport. Snapshots never feed collection; an empty history is expected. Try saving an equipment name and restarting with the same demo directory. Never reuse that directory for hardware.

## What persists

`trust.json` holds up to 4,096 local decisions and the latest 1,024 edits, including evidence and inventory references. Expiration or revocation does not erase evidence or audit history. Trust applies to one state directory; use a separate directory per scanner.

One server per private `--state-dir` (default `~/.local/share/squachwatch-usb-manager`). Storage belongs to the dashboard computer, not your browser or board.

- `aliases.json` stores names. `workspace.json` holds notes, tags, pins, hidden flags and saved filters. Hiding is reversible, does not delete records and never suppresses alerts. Save before reloading; browser drafts are temporary. Export all includes hidden and filtered records.
- `collection.sqlite3` holds history, events, local watches and equipment inventory. Verification is your assertion. Addresses can rotate or be shared; a Find My / AirTag-like row does not identify a physical device or owner. Exact watches compare received type and address, category watches compare type. Neither changes the board.
- **History retention:** `--retention-days 30` by default, integer 1–365, set on each launch. Up to 10,000 observation signatures and 2,000 events. Age uses the last dashboard observation or event, not the board's raw time. Expired rows disappear from reads and are pruned on a subsequent successful write, not securely erased. Shortening retention can permanently remove history. Watches, inventory, aliases, workspace, exports and backups do **not** expire with history.
- Protect the entire directory, screenshots and exports as private. Stop before backing up; include SQLite sidecars. Do not put data into source archives or images.

## Optional R4 telemetry

[Build the R4 firmware and connect a matching reader](https://github.com/imzenreally/SquachTape/tree/main/firmware). Stock mode and the demo do not require a flash. R4 pairs a frozen detection list with verified manufacturer labels and reports USB health separately from basic LOG success. A clean recording stop preserves fresh labels, not stale ones. A late response cannot override a newer lock or offline state.

The R4 reader does not send management writes. **The firmware itself still accepts USB management commands** when unlocked. Protect physical and serial access. This experimental build is not a reliability guarantee.

## Hardware is separate

Only with permission, an exclusively available Linux CH340 (1a86:7523) and compatible stock WHO/LOG firmware: use `--local-serial` on Linux or `--ssh-host` with your own trusted, noninteractive Linux SSH alias. Check `python3 -m squachwatch --help` and verify the serial path first. Opening the port via Connect can reboot the board. Stock mode is read-only. Never enable the experimental management profile on stock devices; it requires separate firmware and safety review. Demo success proves neither hardware compatibility nor management acceptance.

Collection starts **off**. On a connected stock session, starting requests a fresh read, then repeats at 15–3600 second intervals. Manual refreshes while running count too. Disconnect stops collection; no automatic reconnect or backfill. A stale snapshot is not a new sighting. Counts describe retained row signatures, not unique devices. Reads count accepted snapshots containing a signature; board hits are not summed. Stock confidence and match reasons are unknown.

**No authentication or TLS.** Keep loopback. A reachable client can read/export private records, change local data and operate connection controls. Host/Origin checks are not access control. Do not expose publicly.

See [DISTRIBUTION.md](DISTRIBUTION.md) for checks, rebuilding and optional container demo. [GPLv3](LICENSE) applies to this unofficial derivative; see [NOTICE.md](NOTICE.md) for upstream sources, art, modifications and separate font licenses. No endorsement.
