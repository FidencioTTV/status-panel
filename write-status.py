#!/usr/bin/env python3
"""Write status-data.js from the local chat search index.

Reads /home/box/sand-data/search-index.db read-only. Does not wake a bot.
Writes /workspace/status-panel/status-data.js only when a queue row changed.
One pass, then exit. No background loop.
"""
import json
import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta

INDEX = "/home/box/sand-data/search-index.db"
OUT = "/workspace/status-panel/status-data.js"
LEDGER = "/workspace/status-panel/completions.json"
CT = timezone(timedelta(hours=-6))

BOTS = [
    ("cos", "Chief of Staff", "039b9829-ff81-46f9-b6af-7ad15806d382"),
    ("gb", "Grok Bot", "1daeb1d2-f9d8-4b31-83de-7e5754224d24"),
    ("gs", "Game Studio", "092f5b1a-1d94-4d0f-ba0e-074dc6b5b3b8"),
    ("xsb", "XSB", "1d578ada-76ce-4360-9a79-0193cf6c50b0"),
    ("ce", "Content Engine", "fd26db71-33ad-41b2-b4a5-a1ff290d4f90"),
]
# Work queue only. Not added to BOTS, so completion counting stays as it was.
QUEUE_BOTS = BOTS + [
    ("mr", "Mission Router", "f4f19ac1-7c9a-4d54-b39e-befa318bb105"),
]

WAITING = re.compile(
    r"waiting on you|waiting for fid|waits for fid|hasn't confirmed|haven't said yet|"
    r"you haven't said|still waits|waiting on fid|tell me if it looks",
    re.I,
)
BLOCKED = re.compile(r"\bblocked\b|could not continue|stopped because", re.I)
# Negated "blocked" is not a blocked status. Allows up to two words between
# the negation and "blocked", so "not actually blocked" is also ignored.
NEGATED_BLOCKED = re.compile(
    r"\b(?:isn['’]?t|aren['’]?t|wasn['’]?t|weren['’]?t|ain['’]?t|"
    r"is\s+not|are\s+not|was\s+not|were\s+not|not|never)"
    r"\s+(?:\w+\s+){0,2}blocked\b",
    re.I,
)


def is_blocked(text):
    cleaned = NEGATED_BLOCKED.sub(" ", text or "")
    return bool(BLOCKED.search(cleaned))
DONE = re.compile(
    r"\b(done|finished|completion summary|no new work was started|last job finished)\b",
    re.I,
)
REQUEST = re.compile(r"\bGoal:|Fid typed \"yes |Please ", re.I)
ACTIVE = re.compile(
    r"\bis working\b|\bis putting together\b|\bi'm asking\b|\bi am asking\b|"
    r"\bworking on\b|\bstill underway\b|\bhas the\b.*\brequest\b",
    re.I,
)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, CT).isoformat(timespec="seconds")


def clock(ms):
    return datetime.fromtimestamp(ms / 1000, CT).strftime("%-I:%M %p")


def first_sentence(text, limit=72):
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"^Completion summary for \S+\.\s*", "", text)
    part = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
    if len(part) > limit:
        part = part[: limit - 1].rstrip() + "…"
    return part or "Latest message"


def latest_rows(cur, agent_id):
    return cur.execute(
        """
        SELECT role, timestamp_ms, body
        FROM messages
        WHERE agent_id=?
        ORDER BY timestamp_ms DESC, seq DESC
        LIMIT 8
        """,
        (agent_id,),
    ).fetchall()



OTHER_MISSION_WAITING = re.compile(r"(?:all|still)\s+waiting on fid", re.I)
SELF_WAITING = re.compile(
    r"\b(?:i['’]?m|i am|i['’]?ve been|i have been)\s+(?:all\s+|still\s+)?waiting on fid\b",
    re.I,
)
TICKET_OR_MISSIONS = re.compile(r"\bM-\d+\b|\bmissions\b", re.I)


def ignore_other_mission_waiting(text):
    """Drop 'still/all waiting on Fid' only in a sentence about other missions."""
    text = text or ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    out = []
    for sent in parts:
        phrase = OTHER_MISSION_WAITING.search(sent)
        if not phrase:
            out.append(sent)
            continue
        bare = re.fullmatch(r"\s*(?:all|still)\s+waiting on fid[.!?]?\s*", sent, re.I)
        if bare or SELF_WAITING.search(sent) or not TICKET_OR_MISSIONS.search(sent):
            out.append(sent)
            continue
        out.append(OTHER_MISSION_WAITING.sub(" ", sent))
    return " ".join(out)


def classify(rows):
    if not rows:
        return "unknown", "No local message", None, "No local chat record was readable."
    role, ts, body = rows[0]
    body = body or ""
    latest_assistant = next((r for r in rows if r[0] == "assistant"), None)

    if role == "user" and REQUEST.search(body):
        job = "Work requested, no later reply yet"
        m = re.search(r'Fid typed "([^"]+)"', body)
        if m:
            job = "Working on: " + m.group(1)
        return "in-progress", job, ts, "Latest local message is a work request with no later reply. " + first_sentence(body, 180)

    text = body
    src_ts = ts
    if role != "assistant" and latest_assistant:
        text = latest_assistant[2] or ""
        src_ts = latest_assistant[1]

    # Narrow waiting-label rule, every row. A finished report about other
    # missions can say "still waiting on Fid" or "all waiting on Fid".
    # Ignore that phrase only when the same sentence names a ticket number
    # or the word "missions". Leave it when the bot is talking about itself,
    # such as "I'm still waiting on Fid" or a bare "Still waiting on Fid".
    wait_text = ignore_other_mission_waiting(text)
    if WAITING.search(wait_text):
        return "waiting", first_sentence(text), src_ts, first_sentence(text, 220)
    if is_blocked(text) and not DONE.search(text):
        return "blocked", first_sentence(text), src_ts, first_sentence(text, 220)
    if ACTIVE.search(text):
        return "in-progress", first_sentence(text), src_ts, first_sentence(text, 220)
    if role == "assistant" and DONE.search(text):
        return "idle", "Last job finished: " + first_sentence(text, 54), src_ts, first_sentence(text, 220)
    if role == "assistant" and len(text.strip()) >= 80:
        return "idle", "Last job finished: " + first_sentence(text, 54), src_ts, first_sentence(text, 220)
    if role == "assistant":
        return "unknown", "Latest message: " + first_sentence(text, 56), src_ts, "Latest local message did not show a clear status. " + first_sentence(text, 160)
    return "unknown", first_sentence(text), src_ts, "Latest local message did not show a clear status. " + first_sentence(text, 160)


def load_existing():
    import subprocess
    raw = subprocess.check_output(
        ["node", "-e", "const fs=require('fs'); const vm=require('vm'); const src=fs.readFileSync(process.argv[1],'utf8'); const ctx={window:{}}; vm.runInNewContext(src, ctx); process.stdout.write(JSON.stringify(ctx.window.STATUS_DATA));", OUT],
        text=True,
    )
    return json.loads(raw)


def row_key(row):
    return {
        "id": row.get("id"),
        "job": row.get("job"),
        "owner": row.get("owner"),
        "status": row.get("status"),
        "since": row.get("since"),
        "detail": row.get("detail"),
    }



# Daily completion counter. Counts finished-job reports from the working group
# after the counter started. Earlier today is not reconstructed.
ASK_ID = re.compile(r"\bask-[a-z0-9]+\b", re.I)
NOT_FINISHED = re.compile(
    r"stopped before|stopped without|stopped at|isn't done|is not done|not done yet|"
    r"\bpartial\b|only partly|haven't posted|isn't posted|not posted yet|"
    r"sent its completion summary",
    re.I,
)
FINISHED = re.compile(
    r"\b(done|finished|is set|are both set|is live|updated)\b",
    re.I,
)


def completion_kind(body):
    text = re.sub(r"\s+", " ", body or "").strip()
    if not text:
        return None
    head = text[:420]
    if NOT_FINISHED.search(head):
        return None
    if text.startswith("Completion summary"):
        return "completion-summary"
    if text.startswith("Done.") or text.startswith("Done "):
        return "done"
    if text.startswith("Goal:") and FINISHED.search(head):
        return "goal-done"
    if re.search(r"\bi haven't\b|\bi have not\b|\bhaven't cleared\b", head, re.I):
        return None
    unquoted = re.sub(r'"[^"]*"', " ", text)
    unquoted = re.sub(r"“[^”]*”", " ", unquoted)
    first = re.split(r"(?<=[.!?])\s+", unquoted, maxsplit=1)[0]
    if re.search(r"\buntil\b|\bhaven't\b|\bhave not\b|\bnot yet\b|\bis not\b|\basked to\b", first, re.I):
        return None
    if re.search(r"\b(is done|are done|both set|is set|is live)\b", first, re.I) and len(text) >= 40:
        return "stated-done"
    return None


def load_ledger():
    if not os.path.exists(LEDGER):
        return None
    with open(LEDGER, encoding="utf-8") as f:
        return json.load(f)


def save_ledger(ledger):
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, LEDGER)


def update_completions(cur, now):
    today = now.date().isoformat()
    ledger = load_ledger()
    if ledger is None:
        started = now.isoformat()
        ledger = {
            "day": today,
            "startedAt": started,
            "startedFromNow": True,
            "note": "Earlier completions today were not reconstructed. Counting starts at startedAt.",
            "counted": [],
        }
    elif ledger.get("day") != today:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        ledger = {
            "day": today,
            "startedAt": midnight.isoformat(),
            "startedFromNow": False,
            "note": "Reset at midnight CT.",
            "counted": [],
        }

    start_ms = int(datetime.fromisoformat(ledger["startedAt"]).timestamp() * 1000)
    day_start = datetime.fromisoformat(today).replace(tzinfo=CT)
    day_end_ms = int((day_start + timedelta(days=1)).timestamp() * 1000)
    seen_keys = {c["key"] for c in ledger["counted"]}
    seen_asks = set()
    for c in ledger["counted"]:
        seen_asks.update(c.get("asks") or [])
    last_by_bot = {}
    for c in ledger["counted"]:
        last_by_bot[c["bot"]] = c["ts_ms"]

    for rid, owner, aid in BOTS:
        rows = cur.execute(
            """
            SELECT entry_id, timestamp_ms, body
            FROM messages
            WHERE agent_id=? AND role='assistant' AND timestamp_ms>? AND timestamp_ms<?
            ORDER BY timestamp_ms, seq
            """,
            (aid, start_ms, day_end_ms),
        ).fetchall()
        for entry_id, ts, body in rows:
            kind = completion_kind(body)
            if not kind:
                continue
            # Chief of Staff often restates another bot's finished job to Fid.
            # Count a Chief of Staff completion only when it is its own report form.
            if rid == "cos" and kind == "stated-done":
                continue
            asks = sorted(set(a.lower() for a in ASK_ID.findall(body or "")))
            key = f"{rid}:{entry_id}"
            if key in seen_keys:
                continue
            if asks and any(a in seen_asks for a in asks):
                continue
            prev = last_by_bot.get(rid)
            if prev is not None and 0 <= ts - prev <= 60000:
                continue
            snippet = re.sub(r"\s+", " ", body or "").strip()[:140]
            ledger["counted"].append({
                "key": key,
                "bot": rid,
                "owner": owner,
                "ts_ms": ts,
                "at": iso(ts),
                "kind": kind,
                "asks": asks,
                "snippet": snippet,
            })
            seen_keys.add(key)
            seen_asks.update(asks)
            last_by_bot[rid] = ts

    save_ledger(ledger)
    return ledger


def main():
    con = sqlite3.connect(f"file:{INDEX}?mode=ro", uri=True)
    cur = con.cursor()
    existing = load_existing()
    old_by_id = {r["id"]: r for r in existing.get("queue", [])}

    queue = []
    feed = []
    notes = []
    for rid, owner, aid in QUEUE_BOTS:
        rows = latest_rows(cur, aid)
        status, job, ts, detail = classify(rows)
        since = iso(ts) if ts else old_by_id.get(rid, {}).get("since")
        row = {
            "id": rid,
            "job": job,
            "owner": owner,
            "status": status,
            "since": since,
            "detail": detail + " Source: local search index, latest message.",
        }
        # Fid asked to clear Content Engine's finished-title line.
        # Keep the row idle, but do not show "Last job finished: The title is set."
        # This runs on every writer pass, so the line does not come back.
        if rid == "ce" and "The title is set." in (row.get("job") or ""):
            row["job"] = "Idle"
            job = "Idle"
            if "The title is set." in (row.get("detail") or ""):
                row["detail"] = "Idle. Source: local search index, latest message."
        # Mission Router only. A finished report can say other missions
        # "all waiting on Fid" or "still waiting on Fid". That is not
        # Mission Router itself waiting, so show idle when those are the
        # only waiting phrases and the latest message is its own report.
        if rid == "mr" and status == "waiting" and rows and rows[0][0] == "assistant":
            latest_assistant = next((r for r in rows if r[0] == "assistant"), None)
            text = (latest_assistant[2] if latest_assistant else "") or ""
            stripped = re.sub(r"(?:all|still)\s+waiting on fid", " ", text, flags=re.I)
            if latest_assistant and not WAITING.search(stripped):
                status = "idle"
                job = "Last job finished: " + first_sentence(text, 54)
                row["status"] = status
                row["job"] = job
        queue.append(row)
        if ts:
            feed.append((ts, f"{clock(ts)}", f"{owner}: {status}, {job}"))
        notes.append(f"{owner}: {status}")

    feed.sort(key=lambda x: x[0], reverse=True)
    new_feed = [{"t": t, "text": text} for _, t, text in feed[:4]]

    now = datetime.now(CT).replace(microsecond=0)
    # Daily counter now counts completed missions from the fleet-wide mission
    # ledger (missions.json), not wording-based finishes. completions.json is
    # left as it was and is no longer counted.
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mission_tracker
    mledger = mission_tracker.update(cur, now)
    con.close()
    missions, completed = mission_tracker.panel_view(mledger, now)

    old_queue = [row_key(r) for r in existing.get("queue", [])]
    new_queue = [row_key(r) for r in queue]
    changed = old_queue != new_queue or existing.get("completedToday") != completed or existing.get("missions") != missions
    if not changed:
        print("unchanged")
        for n in notes:
            print(n)
        print("completedToday", completed["count"], "openMissions", len(missions["open"]))
        return
    data = {
        "sample": False,
        "snapshot": now.isoformat(),
        "queue": queue,
        "spend": existing.get("spend", []),
        "spendNote": existing.get("spendNote", "Token spend is not shown. Per-bot token counts were not readable."),
        "feed": new_feed,
        "completedToday": completed,
        "missions": missions,
    }
    header = (
        "// Shared status list for the panel. Real snapshot, not sample data.\n"
        "// Written by write-status.py from the local chat search index.\n"
        "// No bot is woken to read these messages.\n"
        "// Daily Upkeep bots: Chief of Staff, Grok Bot, XSB, Game Studio, and Content Engine.\n"
        "// A bot is \"in-progress\" only when the latest local message is a work request with no later reply.\n"
        "// \"waiting\" means that latest message shows it waiting on Fid.\n"
        "// \"idle\" means the latest assistant message shows the last job finished or no work underway.\n"
        "// \"unknown\" means the current state could not be confirmed.\n"
        "// Token spend is left as it was.\n"
        "window.STATUS_DATA = "
    )
    body = json.dumps(data, indent=2, ensure_ascii=False)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(header + body + ";\n")
    os.replace(tmp, OUT)
    print("updated")
    for n in notes:
        print(n)


if __name__ == "__main__":
    main()
