# Phase 2.9 · host Trust Center and live SCAN

Open **SCAN → Trust** (`#trust`), or use **Trust Center** on a LOG record or group. The latter scopes the view to an exact pair; clear that scope to browse other pairs. This is a shared dashboard-host annotation, not a browser-private preference or a board setting. It does not identify a physical device, establish safety, suppress notifications or set board Watch/Ignore. Hardware state is unknown; synchronization and writes are unavailable.

- The list combines current LOG (including hidden rows) with existing trust entries. New = no entry; unknown includes new, explicit unknown and expired trust. Search is textual. Selection, writes, audit and LOG navigation compare literal type **and** address, including case. Duplicate rows are one target. Selection is pruned to displayed matches, with 48 more available at a time. Review the exact targets before submitting (255 max). Malformed addresses are preserved and not eligible for trusted or known.
- **Edit / link** changes a label and optional evidence. Only trusted accepts an expiry; enter UTC, not browser local time. Blank means no expiry. Bulk edits replace expiry; blank bulk evidence preserves each reason, and bulk never changes inventory. Revoke writes unknown without clearing links or evidence. Clear these explicitly in a single edit.
- **Add inventory** uses the existing equipment editor and requires manual verification. Then **Edit / link** → choose compatible equipment → confirm the link → save. Neither creation nor a matching address assigns trust. Choose No link to unlink. **Alias / LOG** opens the exact LOG group; aliases still apply across types by address. **Sessions** searches recent saved host sessions by type and address text, not an identity assertion. **History** filters the retained trust audit by exact pair.
- GET `/api/trust` supplies server time, effective labels, revision and retained audit. Refresh on entry, visibility, every 15 seconds while visible and at pending expiry. Save uses the frozen revision and target list. No automatic write retries. If another client changes the revision, copy any draft text before canceling and reopening. Failed reads withhold active labels.

## SCAN live graph

The existing station refresh reads `/api/live-hour` on SCAN entry and at the visible 15-second cadence. No extra USB read or collection start. Bars show accepted **read counts** per UTC minute, partial edges included. Pink = failed attempts only; stripes = no attempts. Empty and unavailable are distinct. Counts are in memory since service start, not saved analytics. **Saved analytics (separate data)** opens the persisted one-hour window; it can legitimately be empty while SCAN shows activity.

## Offline verification

In a fresh offline demo, open Trust, choose a synthetic record, add a temporary Trusted label and verify History. Revoke it and confirm that the label returns to Unknown. No physical board or alert setting is involved.
