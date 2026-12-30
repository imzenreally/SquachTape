# Phase 2.8 — named stock recordings

One Manager owns the state directory, transport and collector. There is no new
transport, automatic start, reconnect, backfill or board command. Connect an idle
stock session explicitly. A recording uses the existing WHO / LOG refresh job;
manual refreshes during the run also count. Offline snapshots and management
sessions cannot start one. All routes retain the exact Host/Origin checks and
no-store response policy. These checks are not authentication: anyone with
approved network access can read names and reports and operate the collector.
Use non-sensitive names and keep exports private.

## HTTP

* `GET /api/recordings`: `{active,recordings,now}`. `active` is null or the
  first entry, also included in `recordings` (newest start first). `now` and
  report timestamps are UTC ISO strings ending in Z. Missing times are null.
* `POST /api/recordings/start` with exactly `{"name":"Trial","duration_seconds":3600,"interval_seconds":60}`.
  Name: 1–80 printable characters, trimmed, not blank; repeats allowed. Duration:
  integer 0 (manual) or 60–2592000. Interval: integer 15–3600, measured after
  each job; first refresh requested immediately. Start returns a list snapshot,
  not an assertion of a successful read.
* `POST /api/recordings/stop` with only `{"id":"…"}` from the current report.
  Returns the updated list snapshot. Stale IDs and conflicting starts get 409;
  invalid fields get 400. Legacy `/api/collection/start` stays unnamed and
  cannot overlap a recording. Legacy `/api/collection/stop` stops either kind.
* `GET /api/recordings/export?id=…` downloads one report as JSON, including
  category totals. Use the opaque 32-character lowercase hex ID, not a name.
  Unknown ID: 404. Active exports are point-in-time snapshots.
* `GET /api/analytics?hours=24` accepts exactly one of 1, 6, 24, 168, 720.
  See ANALYTICS.md for independent, rolling history semantics. Neither GET
  path triggers expiry, storage changes or transport requests.

## Comparison and limits

Compare any two list entries by `id`. Each has `name`, `started_at`, planned
`ends_at` (null for manual), actual `ended_at`, `duration_seconds`,
`interval_seconds`, `status`, `remaining_seconds` (rounded up for active timed
runs, otherwise null) and the following cumulative fields:

* `attempts`: committed read outcomes, including `accepted`, `incomplete`,
  locked and error. `incomplete` excludes locked and error. No invented reads
  on missing intervals, failed history writes, cancellation or stale callbacks.
  Compare accepted / attempts only when attempts is nonzero.
* `rows`: all accepted LOG rows, including repeats. `categories` counts these
  by known stock type, unrecognized labels grouped as OTHER. No addresses,
  raw LOG fields, free-form error text, aliases, notes or paths. Compare rows
  per accepted read only when accepted is nonzero. These are not device counts.
* `reasons`: sparse counts of `locked`, `incomplete`, `error`, `gap`,
  `disconnect`, `schedule`, `clock`, `storage`, `shutdown` or `restart`.
  Not all reasons represent attempts.
* `bytes_start` and `bytes_end`: main history SQLite file length before start
  and at latest checkpoint, excluding the report sidecar and journals. The
  difference reflects overall allocation, not exclusive recording size.

`active` becomes `stopped` on explicit stop, `completed` at the monotonic
limit, or `interrupted` on disconnect, shutdown, scheduling or persistence
failure, clock rejection or restart. Completion does not guarantee coverage.
A separate deadline timer works even with long intervals. The lock serializes
starts, stops, timer checks and result acceptance. A running transport request
cannot be withdrawn. Both late responses and late exceptions are discarded
without changing snapshot freshness, lock state, errors or totals. Expiry can await a pending
transaction; host clock changes can shift wall timestamps, not extend the timer.
A restart never resumes and leaves unknown interruption time null.

## Storage and rollback

`recordings.json` is a separate private 0600 aggregate file in the 0700 state
directory. Each start, committed outcome and close checkpoints by fsync and
atomic replacement. Preserve an unsafe or damaged file for manual repair;
startup validates every report before restart recovery and leaves inconsistent
files byte-for-byte intact. Attempts must reconcile with accepted, incomplete,
locked and error outcomes; positive row totals require accepted reads. Planned
ends match the duration and are absent for manual runs. Only active reports
and restart interruptions lack an actual end. Clock interruptions may record
a wall time earlier than the start. Latest 256 reports survive
history cutoff and restart; export before older entries rotate. SQLite and
JSON are not one transaction: a crash after database commit can omit the last
outcome from the recovered checkpoint. A failed checkpoint stops collection;
inspect status before retrying. Only the last durable report survives restart.

Recordings add no history tables, columns or schema versions. **This does not
make the entire candidate backward-compatible on disk**: analytics separately
extends the strict SQLite schema on write. Keep a verified stopped pre-upgrade
state backup. Preserve new state separately and restore the matching old
backup before running the older binary. Never run two managers on one state.

Run `python3 -B packaging/build.py --check` for offline checks. This does not test connected recording or hardware.
