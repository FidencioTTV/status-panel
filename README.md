# Status Panel

A small local status panel for a fleet of AI assistants. It shows what each bot is doing, which missions are open, and which missions were completed today. It is meant to sit on a stream as a narrow window, so the layout reflows when that window is resized.

This repository is the tool only. It does not include live status, mission records, or credentials.

## What it shows

- A work queue with one row per bot: the latest job line, and a status of in progress, blocked, waiting, idle, or unknown.
- Open missions, each with a ticket number such as `M-1`, a title, the owner, and the state.
- Completed today, with the daily count and the completed missions. A completed row opens its details.
- Weekly usage shares, when the snapshot includes them.
- A Live Map of current activity, bot avatars, and a now-playing line when the snapshot includes one.
- A Light | Dark | System theme switch, and a folded narrow view that expands to a wider window.
- Accept and Send back buttons for open review items. They appear only in the local interactive window, never in the read-only OBS view (`?readonly=1`) or when the page is opened as a file.

Long titles scroll sideways. Ticket numbers stay still beside the scrolling title. Open missions and Completed today each scroll on their own, and each list shows up to five rows.

## How it works

1. `write-status.py` reads a local chat search index, read-only, and writes `status-data.js`. It writes only when something the panel shows has changed.
2. `mission_tracker.py` is called by that writer. It opens missions from typed requests and relays, keeps the mission ledger, assigns ticket numbers, and decides when a mission is completed.
3. `panel.html` loads `status-data.js` and redraws when that file changes. It checks about every 15 seconds. A change to `panel.html` itself needs a reload of the open window.
4. `panel_server.py` serves the panel folder on `127.0.0.1` only. In the local interactive window it forwards Accept / Send back clicks as a signed HTTPS POST to a webhook. The webhook URL and signing secret are read from a config file kept outside the panel folder (see `review-bridge.secret.example.json`).
5. On Windows, `open-status-panel.ps1` opens the panel on the second monitor. When `host/StatusPanelHost.exe` has been built, it opens the panel in a small native window that uses the Edge WebView2 runtime, so the Windows 11 title bar follows the panel theme. Otherwise it falls back to a Chrome `--app=` window.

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
| `panel_server.py` | Localhost-only server and review-action bridge |
| `start-panel-server.ps1` | Starts `panel_server.py` on `127.0.0.1:8765` if it is not already running |
| `open-status-panel.ps1` | Opens the panel window (native host, or Chrome fallback) |
| `host/` | Native WebView2 window source, build script, icon, and the WebView2 SDK libraries it builds against |
| `approval-state.js` | Companion state loaded by the panel |
| `sample-status-data.js` | Sample snapshot, not live data |
| `review-bridge.secret.example.json` | Placeholder template for the webhook config |
| `README.md` | This description |
| `bots.config.example.json` | Template for local bot ids and machine paths |
| `.gitignore` | Keeps local config, secrets, live data, build output, backups, and logs out of the repository |

## Not included

Live `status-data.js`, `missions.json`, completion records, logs, backups, the webhook config (`review-bridge.secret.json`), and Drive or sign-in credentials are left out on purpose.

## Local bot configuration

Bot agent ids and machine-specific paths are not stored in the scripts. Before running `write-status.py`:

1. Copy `bots.config.example.json` to `bots.config.json`. `bots.config.json` is gitignored.
2. Replace each `REPLACE_WITH_..._AGENT_ID` placeholder with your own agent id, and set `agentsDir`, `profileAgentsDir`, and `searchIndex` to your local folders. Leave `panelDir` empty to use the folder that holds the scripts.
3. Or point `BOTS_CONFIG` at a config file elsewhere. `STATUS_PANEL_DIR`, `STATUS_AGENTS_DIR`, `STATUS_PROFILE_AGENTS_DIR`, and `STATUS_SEARCH_INDEX` override individual values.

If `bots.config.json` is missing, the scripts read `bots.config.example.json`, treat its placeholders as not set, and load no bot ids. `write-status.py` prints a short note to stderr in that case.

## Review-action bridge

1. Copy `review-bridge.secret.example.json` to a file outside the panel folder, for example `%LOCALAPPDATA%\status-panel-bridge\review-bridge.secret.json`.
2. Fill in your own webhook URL and signing secret. `start-panel-server.ps1` looks for the config in that folder, or pass `--config` to `panel_server.py`.
3. Until the config exists, the panel still loads and review actions stay unavailable.

## Native Windows host

`host/build-host.ps1` builds `host/StatusPanelHost.exe` with the .NET Framework 4.x C# compiler that ships with Windows (`csc.exe`). It needs no .NET SDK and no downloads, because the WebView2 SDK libraries are included in `host/lib/`. The Edge WebView2 runtime must be installed on the PC. `host/HostProtocolTests.cs` holds the protocol checks for the messages the page sends to the host.

