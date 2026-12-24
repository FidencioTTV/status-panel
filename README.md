# Status Panel

A small local status panel for a fleet of AI assistants. It shows what each bot is doing, which missions are open, and which missions were completed today. It is meant to sit on a stream as a narrow window, so the layout reflows when that window is resized.

This repository is the tool only. It does not include live status, mission records, or credentials.

## What it shows

- A work queue with one row per bot: the latest job line, and a status of in progress, blocked, waiting, idle, or unknown.
- Open missions, each with a ticket number such as `M-1`, a title, the owner, and the state.
- Completed today, with the daily count and the completed missions. A completed row opens its details.
- Weekly usage shares, when the snapshot includes them.

Long titles scroll sideways. Ticket numbers stay still beside the scrolling title. Open missions and Completed today each scroll on their own, and each list shows up to five rows.

## How it works

1. `write-status.py` reads a local chat search index, read-only, and writes `status-data.js`. It writes only when something the panel shows has changed.
2. `mission_tracker.py` is called by that writer. It opens missions from typed requests and relays, keeps the mission ledger, assigns ticket numbers, and decides when a mission is completed.
3. `panel.html` loads `status-data.js` and redraws when that file changes. It checks about every 15 seconds. A change to `panel.html` itself needs a reload of the open window.

The writer and tracker expect a local chat index and local ledger files. Those live data files are not in this repository. To look at the panel without live data, copy `sample-status-data.js` to `status-data.js` and open `panel.html`. `approval-state.js` is a small companion file the panel loads; in this copy it has no pending approval.

## Ticket numbers

Each mission gets a ticket when it opens: `M-1`, `M-2`, `M-3`, and so on. Ticket numbers are never reused and are not reset at midnight. The ticket stays fixed on the left of the row while the title scrolls.

Fid can finalize one mission by its ticket, for example by typing `finalize M-4`. The lookup uses the ticket number only.

## SHA-256 verification line

A bot report does not complete a mission just by saying the work is done. To support auto-finalize, the report must include one verification line in this form:

```text
verify M-22 sha256 <64 hex characters> <absolute path under /workspace>
```

The tracker does not trust the wording. It re-hashes the named file itself and compares that hash with the 64-character SHA-256 in the line.

## When auto-finalize closes a mission

Auto-finalize runs when a bot report is recorded on a mission. It closes the mission only when all of these are true:

- The report arrived after auto-finalize was turned on. Missions already open before that are not closed from older evidence.
- The mission is open, and it is not blocked or paused.
- The report does not say the work is unfinished, failed, still in progress, or waiting on Fid.
- The verification line names this mission's own ticket.
- The path is a readable file under `/workspace`, and it is not a symlink.
- The file was changed after the mission opened.
- The SHA-256 computed by the tracker matches the hash in the verification line.

If any check fails, the mission stays open for Fid to finalize. Files that exist only on another computer cannot be hashed by the tracker, so those missions stay open.

An optional file, `missions-autofinalize.json`, can turn a safety check on:

- Missing, or `{"safetyCheck": "off"}`: auto-finalize is on.
- `{"safetyCheck": "on"}`: nothing auto-finalizes. Fid finalizes as before.
- `{"safetyCheck": "on", "tickets": ["M-22"]}`: only the listed tickets wait for Fid.

Without auto-finalize, a mission completes only when Fid finalizes it and there is evidence the result is working.

## Files

| File | Role |
| --- | --- |
| `panel.html` | The panel page |
| `write-status.py` | Builds `status-data.js` from the local chat index |
| `mission_tracker.py` | Mission ledger, ticket numbers, and auto-finalize |
| `approval-state.js` | Companion state loaded by the panel |
| `sample-status-data.js` | Sample snapshot, not live data |
| `README.md` | This description |

## Not included

Live `status-data.js`, `missions.json`, completion records, logs, backups, and Drive or sign-in credentials are left out on purpose.
