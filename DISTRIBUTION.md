# SquachTape · source distribution and Docker setup

This unofficial companion ships as source, not a prebuilt image or firmware. The default is a **synthetic OFFLINE SNAPSHOT** with two invented observations. No SSH client configuration, credentials, device grants or auto-connect are needed. Keep your state volume separate from the source. Back up the stopped service before upgrading; see README for rollback.

## Assemble and check offline

From the source root, after edits have stopped, regenerate the local source ZIP:

```sh
python3 -E -B packaging/build.py
```

This replaces `dist/squachwatch-source.zip` only after testing a fresh extraction. Add `--check` for the same verification without retaining a ZIP. The fixed manifest must match the literal `.dockerignore` exceptions; no recursive source copy. Only use reviewed source. Checks include license digests, font notices, generated data, ephemeral loopback demo, static assets, Host/Origin rejection, native CLI retention bounds and SQLite inventory persistence across process restarts. No Docker, hardware, personal state or published ports needed. These checks cannot detect every secret, certify migrations or test Docker networking. Inspect every included file before sharing. Build images from the clean extraction only.

The container defaults to 30 days. To change it, set service `command: ["--retention-days", "7"]` (1–365); combine with any authorized device arguments in the same list. History limits and pruning do not delete inventory or other personal metadata; see README. The demo cannot collect hardware history.

## Local demo (only on an approved local engine)

Use a current patched Docker Engine (28+ for localhost publishing) and Compose v2 or newer, default NAT bridge with no direct routing. Confirm the selected daemon and builder are local, the port and subnet are free, and no external build/cache/export integrations are active. Use an already trusted local `python:3.13-slim-bookworm` with a local builder. Build steps use network none; this does **not** block registry metadata resolution or missing base pulls. For offline use disconnect external access, verify the cached base first and stop if unavailable. No pip/apt steps. Do not use a remote builder.

```sh
docker image inspect python:3.13-slim-bookworm --format '{{.Id}}'
demo() { docker compose --env-file /dev/null -p squach-demo -f compose.yaml "$@"; }
demo build --pull=false
demo up -d --no-build --pull never --wait
demo port companion 8797
# Continue only if exactly 127.0.0.1:8797 and this is your synthetic instance.
python3 -E -B packaging/smoke.py --published
demo exec -T companion sh -ec 'test "$(id -u)" = 10001 && test ! -w /opt/companion && test -w /data && stat -c "%u:%g %a" /data'
```

Open **http://127.0.0.1:8797** (not localhost). Save a synthetic alias, `demo restart`, then reload and confirm persistence. `demo down` stops the project but keeps its named volume. Never delete a volume as routine troubleshooting.

The container launcher uses the same Manager, PersistentTransport and make_server as the native CLI, not a proxy. It binds only `172.30.249.2:8797` on a dedicated `172.30.249.0/29` bridge. Before accepting requests it replaces the internal authority with **only** `127.0.0.1:8797`. The existing Handler requires that exact single Host and for POST the exact single Origin `http://127.0.0.1:8797`. No forwarded headers or request-derived configuration. Native CLI behavior is untouched. Do not use host networking, wildcard publishes, LAN proxies or direct routing. If addressing conflicts, stop and review compose and launcher constants together; never relax validation. The bridge isn't an egress firewall. This is unauthenticated HTTP: local processes, Docker administrators and peers able to route to the bridge can forge headers. Keep other containers off it.

The app is root-owned, runtime UID:GID 10001:10001, read-only root filesystem, no added capabilities or privilege escalation. The named volume mounts at `/data`, the Manager state directory (equivalent to `--state-dir /data`). Docker normally initializes a fresh local volume from the image directory, 10001:10001 mode 0700. Expect that ownership and mode inside the container. For a bind mount or nonstandard driver, provision a dedicated empty private directory for the mapped UID/GID first; account for user namespaces. Wrong ownership: stop, inspect, back up and correct only the dedicated directory, never run as root or chmod 777. Keep one writer. Treat all state and exports as private. Stop cleanly before backing up the whole volume, including SQLite journals/WAL and sidecars; test restores separately. Never mix demo and live volumes.

## Optional Linux serial (separate authorization required)

Only after verifying exclusive ownership, Linux ttyUSB number, CH340 1a86:7523, access and matching readable sysfs, use a separate Compose project and fresh state with the demo stopped. Example **override fragment**, placeholders only; substitute the same verified numeric suffix and the device's dedicated numeric group. Do not include this override in the distribution:

```yaml
services:
  companion:
    devices: ["/dev/ttyUSB<N>:/dev/ttyUSB<N>:rw"]
    group_add: ["<device-gid>"]
    command: ["--local-serial", "/dev/ttyUSB<N>"]
```

This launcher option takes the device directly, replacing the snapshot. Stock WHO/LOG requests need both read and write permission; kernel access itself does not filter commands. Do not pass all of /dev, mount writable sysfs, grant privileged mode, forward agents or bypass identity checks. Revalidate after unplug/replug. If namespaces, permissions or sysfs prevent verification, stop. Opening can reboot hardware; no management profile is exposed. Docker Desktop on macOS runs a Linux VM, not a native Linux ttyUSB host. No supported Mac USB passthrough or SSH mode in this kit. Separately authorized native CLI SSH use needs an independently configured trusted host key and noninteractive credentials outside this image. Never bake or mount personal SSH material here.

## Checklist for redistribution and derivative images

- [ ] Obtain separate authorization and review all source, image layers, metadata and build provenance for personal identifiers, examples, secrets and private addresses. Exclude local overrides, environment files, captures, state, exports, caches, diffs, reports, screenshots, historical trees and repository metadata. `.dockerignore` is not an archive filter.
- [ ] Preserve GPLv3 LICENSE, NOTICE.md, upstream copyright and modification notices, exact pinned source paths/commit, original mascot and vendored classifier sources. Record dated changes, including this unofficial container adaptation (2026-12-28). Keep the three unmodified fonts with their individual SIL OFL 1.1 notices and reserved names. No endorsement implied.
- [ ] Provide recipients matching complete Corresponding Source under applicable GPLv3 terms, including preferred editable app/static sources, generator and inputs, build/run/install scripts, configuration and any required installation information. Include this packaging under GPLv3; do not substitute an image, hashes or upstream links for modified source. Review any additional source dependencies before shipping.
- [ ] Pin and record reviewed base digest/platform and final image digest; inventory Python, OS and transitive components, their licenses, required notices and source obligations separately. Rebuild from the clean source, run both checks, verify state persistence and review independently. This checklist is not clearance to publish.
