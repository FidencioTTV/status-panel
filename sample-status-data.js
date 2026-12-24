// Sample data only. Not a live snapshot. Copy this file to status-data.js to open the panel.
window.STATUS_DATA = {
  "sample": true,
  "updatedAt": "2026-12-23T13:15:00-06:00",
  "queue": [
    {"id": "cos", "owner": "Chief of Staff", "job": "Sample: waiting on a typed yes", "status": "waiting", "since": "2026-12-23T13:10:00-06:00", "detail": "Example row."},
    {"id": "gb", "owner": "Grok Bot", "job": "Sample: in progress", "status": "in-progress", "since": "2026-12-23T13:05:00-06:00", "detail": "Example row."},
    {"id": "gs", "owner": "Game Studio", "job": "Sample: idle", "status": "idle", "since": "2026-12-23T12:40:00-06:00", "detail": "Example row."},
    {"id": "xsb", "owner": "XSB", "job": "Sample: idle", "status": "idle", "since": "2026-12-23T12:20:00-06:00", "detail": "Example row."},
    {"id": "ce", "owner": "Content Engine", "job": "Sample: idle", "status": "idle", "since": "2026-12-23T12:00:00-06:00", "detail": "Example row."}
  ],
  "missions": {
    "open": [
      {"id": "sample-4", "ticket": "M-4", "title": "Sample open mission", "owner": "Grok Bot", "state": "waiting on Fid", "stateLabel": "Waiting on Fid", "priority": "normal"},
      {"id": "sample-5", "ticket": "M-5", "title": "Sample mission handed to a worker", "owner": "Grok Bot", "displayOwner": "panel worker", "state": "open", "stateLabel": "Open", "priority": "normal"}
    ],
    "completedToday": [
      {"id": "sample-1", "ticket": "M-1", "title": "Sample completed mission", "owner": "Grok Bot", "completedAt": "2026-12-23T12:47:00-06:00"}
    ]
  },
  "completedToday": {"count": 1, "note": "Sample count."},
  "spend": [],
  "spendNote": "Token spend is not shown."
};
