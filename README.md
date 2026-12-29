# SquachTape

A local flight recorder for SquachWatch. Browse the observation log, pin rows, annotate familiar signals, and review changes over time. SquachTape counts observations, not people or physical devices.

This unofficial companion reads the board over USB. Its dashboard, SQLite history and watchlists run on your computer. No cloud account or custom firmware is required for stock WHO/LOG reads.

![SquachTape Command Center showing six sample observations, signal meters and the inspector for a pinned beacon](docs/command-center.png)

*Offline preview with synthetic observations and addresses.*

### Docker quick start

```sh
docker compose up -d --build
```

Open [the local demo](http://127.0.0.1:8797/) using that exact address. It uses synthetic data and has no USB access. For Linux serial setup and volume handling, see [the deployment guide](DISTRIBUTION.md).

## Try the offline demo first

From the extracted directory use Python 3.9+ with SQLite (standard library; no package install):

```sh
python3 -B -m squachwatch --snapshot packaging/demo.txt --state-dir .demo-state --port 0
```

Open the exact `http://127.0.0.1:…` printed in the terminal. Stop with Ctrl-C. The **OFFLINE SNAPSHOT** contains two invented observations. This command has no SSH or USB transport. Snapshots never feed collection; an empty history is expected. Try saving an equipment name and restarting with the same demo directory. Never reuse that directory for hardware.

## What persists

One server per private `--state-dir` (default `~/.local/share/squachwatch-usb-manager`). Storage belongs to the dashboard computer, not your browser or board.

- `aliases.json` stores names. `workspace.json` holds notes, tags, pins, hidden flags and saved filters. Hiding is reversible, does not delete records and never suppresses alerts. Save before reloading; browser drafts are temporary. Export all includes hidden and filtered records.
- `collection.sqlite3` holds history, events, local watches and equipment inventory. Verification is your assertion. Addresses can rotate or be shared; a Find My / AirTag-like row does not identify a physical device or owner. Exact watches compare received type and address, category watches compare type. Neither changes the board.
- **History retention:** `--retention-days 30` by default, integer 1–365, set on each launch. Up to 10,000 observation signatures and 2,000 events. Age uses the last dashboard observation or event, not the board's raw time. Expired rows disappear from reads and are pruned on a subsequent successful write, not securely erased. Shortening retention can permanently remove history. Watches, inventory, aliases, workspace, exports and backups do **not** expire with history.
- Protect the entire directory, screenshots and exports as private. Stop before backing up; include SQLite sidecars. Do not put data into source archives or images.

## Hardware is separate

Only with permission, an exclusively available Linux CH340 (1a86:7523) and compatible stock WHO/LOG firmware: use `--local-serial` on Linux or `--ssh-host` with your own trusted, noninteractive Linux SSH alias. Check `python3 -m squachwatch --help` and verify the serial path first. Opening the port via Connect can reboot the board. Stock mode is read-only. Never enable the experimental management profile on stock devices; it requires separate firmware and safety review. Demo success proves neither hardware compatibility nor management acceptance.

Collection starts **off**. On a connected stock session, starting requests a fresh read, then repeats at 15–3600 second intervals. Manual refreshes while running count too. Disconnect stops collection; no automatic reconnect or backfill. A stale snapshot is not a new sighting. Counts describe retained row signatures, not unique devices. Reads count accepted snapshots containing a signature; board hits are not summed. Stock confidence and match reasons are unknown.

**No authentication or TLS.** Keep loopback. A reachable client can read/export private records, change local data and operate connection controls. Host/Origin checks are not access control. Do not expose publicly.

See [DISTRIBUTION.md](DISTRIBUTION.md) for checks, rebuilding and optional container demo. [GPLv3](LICENSE) applies to this unofficial derivative; see [NOTICE.md](NOTICE.md) for upstream sources, art, modifications and separate font licenses. No endorsement.
