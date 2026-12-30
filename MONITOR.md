# Phase 2.81 — dashboard monitoring

Send `POST /api/monitor` with `Content-Type: application/json` and `{}` every
five seconds while viewing the dashboard. Exact Host and same Origin are
required. The response is HTTP 200, for example
`{"status":"monitoring","interval_seconds":30}`. The interval is the minimum
read spacing, **not** the heartbeat period.

- `monitoring`: eligible, either sufficiently fresh, cooling down after an
  attempt, or a stock WHO/LOG refresh just launched. This is not proof of a
  successful read. Use `/api/state` for age, connection, errors and records.
- `busy`: another operation already owns the worker. No work queues up.
- `collecting`: background collection or a named recording owns the cadence.
  Even if its interval exceeds the 60-second freshness threshold, monitoring
  never fills gaps, resets its timer or starts another collection.
- `unavailable`: disconnected, locked, offline snapshot, management profile,
  shutting down or unable to launch a worker. No automatic connect or unlock.
  After a lock, unlock on the board and refresh explicitly.

One in-memory 45-second monotonic lease covers all tabs. Each eligible
heartbeat checks under the manager lock whether both the last stock attempt
and accepted snapshot are absent or at least 30 seconds old. Failed launches
and refused reads also count as attempts. The existing asynchronous worker
uses the open transport; no heartbeat waits for a serial response. There is
no monitor timer. Closing or suspending tabs stops new requests; a command
already in flight can drain. Lease expiry prevents continuing to LOG or
publishing a late result. A subsequent heartbeat can start a fresh cycle.

`GET /api/live-hour` reports the last hour of stock read outcomes, aggregated by
UTC minute in memory. Each accepted snapshot counts once, regardless of how
many rows or viewers it had. Failed attempts are separate. Cancelled work,
offline snapshots, and page polls are not samples. No saved data is backfilled.
Restart or clock rollback clears the window. No addresses or rows are stored in it.

Monitoring updates the current snapshot and live counts, not saved history or reports. Existing
clock checks still consult history read-only. A refused read retains the last
good snapshot and marks it stale. Ordinary connection and manual refresh
controls retain their busy conflict while serial I/O is outstanding.

A collector or named recording **can start during a monitor read**. Its start
invalidates that lease immediately. The current command drains outside the
lock; its result or error cannot become a collection sample. If still running
and connected, the collector then issues its own first WHO/LOG and schedules
normally. A recording deadline runs from start, not from this first sample;
stop, expiry or shutdown during handoff cancels the pending first read.
Connection loss stops the collector without reopening the transport.

On a connected board, keep SCAN visible with collection off for two minutes.
Live read counts should update without adding saved history.
