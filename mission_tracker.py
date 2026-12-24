#!/usr/bin/env python3
"""Mission tracking for the status panel (approved by Fid, Dec 23 2026 6:51 PM CT).

Called by write-status.py on every 15-second pass. Reads the local chat search
index (read-only) and keeps the fleet-wide ledger missions.json.

Rules (design: designs/mission-objective-tracking.md, with the drafted defaults):
- A mission opens when Fid asks for or approves a new task: a typed "yes <task>"
  in a bot's main chat, a request relayed to the bot that does the work
  ("Fid typed ... Goal: ..."), or a request recorded from a call
  ("Fid said on a call ... Goal: ...").
- A relay does not create a second mission. When Chief of Staff relays Fid's
  typed request to another bot, that relay moves the mission's owner to the
  acting bot. Relays of the same request add a link only.
- Follow-ups ("in addition", "also", "follow-up") stay on the owner's latest
  open mission.
- A bot report ("Done.", "Completion summary", ...) never completes a mission.
  It can only move it to "waiting on Fid" and is stored as evidence.
- A mission completes only when Fid finalizes it (typed in chat, or said on a
  call recorded as his words) AND there is evidence the result is working.
- Each completion is counted once, keyed by mission id.
- Priority defaults to normal; high floats to the top. Priority, blocked,
  paused and dropped change only through explicit "mission <field>: <value>"
  lines in missions-overrides.txt or an explicit "Mission <id> blocked"-style
  chat message. Free text containing "blocked" never changes a mission.
- Personal or non-stream missions stay in the ledger and off the stream panel.
- Nothing before trackingStartedAt is read, so earlier missions are not invented.

Test overrides (environment): MISSIONS_LEDGER, MISSIONS_OVERRIDES, MISSIONS_INDEX.
"""
import json
import os
import re
from datetime import datetime, timezone, timedelta

CT = timezone(timedelta(hours=-6))
LEDGER = os.environ.get("MISSIONS_LEDGER", "/workspace/status-panel/missions.json")
HANDOFFS = os.environ.get("MISSIONS_HANDOFFS", "/workspace/status-panel/missions-handoffs.txt")
OVERRIDES = os.environ.get("MISSIONS_OVERRIDES", "/workspace/status-panel/missions-overrides.txt")
AGENTS_DIR = "/home/box/sand-data/agents"

STREAM_BOTS = {
    "039b9829-ff81-46f9-b6af-7ad15806d382": "Chief of Staff",
    "1daeb1d2-f9d8-4b31-83de-7e5754224d24": "Grok Bot",
    "092f5b1a-1d94-4d0f-ba0e-074dc6b5b3b8": "Game Studio",
    "1d578ada-76ce-4360-9a79-0193cf6c50b0": "XSB",
    "fd26db71-33ad-41b2-b4a5-a1ff290d4f90": "Content Engine",
}
SHORT = {
    "Chief of Staff": "cos", "Grok Bot": "gb", "Game Studio": "gs", "XSB": "xsb",
    "Content Engine": "ce",
}
PERSONAL = re.compile(
    r"creatine|calorie|lunch|dinner|breakfast|meal|yogurt|supplement|credit|debt|"
    r"billing|hair|finasteride|rent\b|doctor|appointment|workout|grocery|riftbound|"
    r"rift bound|tcgplayer|personal",
    re.I,
)
OPEN_STATES = ("open", "in-progress", "waiting on Fid", "blocked", "paused")
ALL_STATES = OPEN_STATES + ("completed", "dropped")

TYPED_FID = re.compile(r"^[\"“]?(yes|yeah|yep|ok|okay)\b", re.I)
RELAY_TYPED = re.compile(r"\bFid typed\b[^\"“]{0,60}[\"“]([^\"”]+)[\"”]", re.I)
CALL_REQ = re.compile(r"\bFid (?:said|asked) (?:on|during) (?:a|the|this) call\b", re.I)
GOAL = re.compile(r"\bGoal:\s*(.+)", re.S)
STATUS_CHECK = re.compile(
    r"^(?:please\s+)?(?:check|retry checking|report|confirm whether|verify whether)\b|"
    r"\b(?:check|report) (?:whether|if)\b|\bstatus check\b|\bwhat is the status\b",
    re.I,
)
REPORT_START = re.compile(
    r"^(?:completion summary|goal:|done\b|the title|revised|proof:|goal\b)", re.I
)
FOLLOW_UP = re.compile(r"\b(follow[- ]up (?:on|to)|same (?:task|mission)|adjustment to|tweak (?:to|on))\b", re.I)
DESIGN_ONLY = re.compile(r"\bdesign only\b|\bproposal only\b|\bdo not implement\b", re.I)
ASK = re.compile(r"\bask-[a-z0-9]+\b", re.I)

WORKING = re.compile(
    r"\b(works|working|verified|confirmed|read back|reads back|reads|checked|hash(?:es)?|"
    r"sha-?256|stayed|in place|is set|are both set|is live|matches?|matched)\b",
    re.I,
)
NOT_WORKING = re.compile(
    r"\b(not working|doesn['’]?t work|didn['’]?t work|isn['’]?t done|is not done|not done|"
    r"isn['’]?t built|not built|stopped|failed|partly|partial|could not|couldn['’]?t)\b",
    re.I,
)
REVIEW = re.compile(
    r"waiting on (?:you|fid)|waiting for (?:you|fid)|needs? (?:your|fid['’]?s) (?:review|check|look)|"
    r"tell me if|let me know if|only after a refresh|before i call it done|for (?:you|fid) to review|"
    r"review (?:it|this)|your review",
    re.I,
)
FID_FINAL = re.compile(
    r"^(?:(?:yes|ok|okay|yep|yeah)[,!.]?\s+)?(?:(?:it|that|this|the \w+(?: \w+)?)(?:['’]s| is| looks)?\s+)?"
    r"(?:done|finali[sz]ed|approved|accepted|perfect|looks good|looks great|good to go|"
    r"that works|it works|works for me|love it|ship it)\b[.!]?\s*$",
    re.I,
)
FID_FINAL_CALL = re.compile(
    r"\bFid (?:said|typed)\b.{0,80}[\"“]([^\"”]*\b(?:done|finali[sz]ed|approved|accepted|perfect|"
    r"looks good|looks great|good to go|that works|it works|love it)\b[^\"”]*)[\"”]",
    re.I | re.S,
)
EXPLICIT = re.compile(
    r"\bmission\s+(?:[\"“]?([^\"”:]{2,80}?)[\"”]?\s+)?(?:is\s+|to\s+|as\s+)?"
    r"(blocked|paused|dropped|resumed|resume|reopened|priority\s+(?:high|normal|low)|high priority|low priority)\b",
    re.I,
)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, CT).isoformat(timespec="seconds")


def ms_of(isostr):
    return int(datetime.fromisoformat(isostr).timestamp() * 1000)


def agent_names():
    names = {}
    try:
        for d in os.listdir(AGENTS_DIR):
            p = os.path.join(AGENTS_DIR, d, "profile.json")
            if os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        names[d] = json.load(f).get("name") or d[:8]
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    names.update(STREAM_BOTS)
    return names


def norm(text):
    t = (text or "").lower().replace("’", "'")
    t = re.sub(r"^(?:yes|yeah|yep|ok|okay)[,!.]?\s+", "", t.strip())
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def slug(text, n=32):
    s = re.sub(r"[^a-z0-9]+", "-", norm(text)).strip("-")
    return (s[:n].rstrip("-")) or "task"


def short_title(text, limit=64):
    t = re.sub(r"\s+", " ", text or "").strip().strip(".\"“”")
    t = re.sub(r"^(?:yes|yeah|yep|ok|okay)[,!.]?\s+", "", t, flags=re.I)
    t = re.split(r"(?<=[.!?])\s+", t, maxsplit=1)[0].rstrip(".")
    if len(t) > limit:
        t = t[: limit - 1].rstrip() + "…"
    return (t[:1].upper() + t[1:]) if t else "Task"


def goal_title(body):
    m = GOAL.search(body or "")
    if not m:
        return None
    g = m.group(1).strip()
    first = re.split(r"(?<=[.!?])\s+|\n", g, maxsplit=1)[0]
    return first


def load_ledger(now):
    if os.path.exists(LEDGER):
        with open(LEDGER, encoding="utf-8") as f:
            return json.load(f), False
    started = now.isoformat(timespec="seconds")
    return {
        "version": 1,
        "trackingStartedAt": started,
        "note": "Mission tracking counts from trackingStartedAt. Earlier missions were not reconstructed.",
        "lastProcessedMs": ms_of(started) - 1,
        "missions": [],
        "counted": [],
        "events": [],
    }, True


def save_ledger(ledger):
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, LEDGER)


def log(ledger, ts, text):
    ledger["events"].append({"at": iso(ts) if isinstance(ts, int) else ts, "text": text})
    ledger["events"] = ledger["events"][-200:]


def find_by_key(ledger, key):
    for m in ledger["missions"]:
        if key and key in m.get("keys", []):
            return m
    return None


def fid_target(ledger, owner, text, ts):
    """Mission that Fid's finalizing words refer to.

    Fid usually finalizes in Chief of Staff's chat, whatever bot did the work.
    Order: a mission whose title words appear in his words; the latest mission
    owned by this chat's bot that is waiting on Fid or open; otherwise the only
    mission fleet-wide that is waiting on Fid.
    """
    cands = [m for m in ledger["missions"] if m["state"] in OPEN_STATES and m["openedAtMs"] <= ts]
    words = set(norm(text).split())
    named = [m for m in cands if len({w for w in norm(m["title"]).split() if len(w) > 3} & words) >= 2
             and not FID_FINAL.match(text)]
    if len(named) == 1:
        return named[0]
    own = [m for m in cands if m["owner"] == owner]
    waiting_own = [m for m in own if m["state"] == "waiting on Fid"]
    if waiting_own:
        return sorted(waiting_own, key=lambda m: m["openedAtMs"])[-1]
    if own:
        return sorted(own, key=lambda m: m["openedAtMs"])[-1]
    waiting = [m for m in cands if m["state"] == "waiting on Fid"]
    if len(waiting) == 1:
        return waiting[0]
    return None


def open_for_owner(ledger, owner, before_ms=None):
    cands = [m for m in ledger["missions"] if m["owner"] == owner and m["state"] in OPEN_STATES]
    if before_ms is not None:
        cands = [m for m in cands if m["openedAtMs"] <= before_ms]
    cands.sort(key=lambda m: m["openedAtMs"])
    return cands[-1] if cands else None


def new_mission(ledger, names, owner_id, title, key, ts, source, provisional=False):
    owner = names.get(owner_id, owner_id[:8])
    base = f"{SHORT.get(owner, slug(owner, 10))}-{slug(title)}-{datetime.fromtimestamp(ts/1000, CT).strftime('%Y%m%d-%H%M')}"
    mid, n = base, 2
    ids = {m["id"] for m in ledger["missions"]}
    while mid in ids:
        mid = f"{base}-{n}"
        n += 1
    personal = owner_id not in STREAM_BOTS or bool(PERSONAL.search(title + " " + (source.get("text") or "")))
    m = {
        "id": mid,
        "title": title,
        "owner": owner,
        "ownerId": owner_id,
        "state": "open",
        "priority": "normal",
        "openedAt": iso(ts),
        "openedAtMs": ts,
        "completedAt": None,
        "completedAtMs": None,
        "source": source,
        "doneWhen": "Fid has finalized it and the result is working.",
        "evidence": {"botReport": None, "working": None, "fidFinalized": None},
        "keys": [key] if key else [],
        "asks": [],
        "links": [],
        "relays": [],
        "provisionalOwner": provisional,
        "showOnPanel": not personal,
        "counted": False,
        "history": [{"at": iso(ts), "state": "open", "why": "opened from chat"}],
    }
    ledger["missions"].append(m)
    log(ledger, ts, f"opened {mid} ({owner}): {title}")
    return m


def set_state(m, state, ts, why):
    if m["state"] == state:
        return
    m["state"] = state
    m["history"].append({"at": iso(ts), "state": state, "why": why})


def link(m, ts, aid, names, entry, text, kind):
    m["links"].append({"at": iso(ts), "chat": names.get(aid, aid[:8]), "entry": entry, "kind": kind,
                       "text": re.sub(r"\s+", " ", text or "")[:160]})


def try_complete(ledger, m, ts):
    ev = m["evidence"]
    if m["state"] == "completed" or m["state"] == "dropped":
        return
    if ev.get("fidFinalized") and ev.get("working"):
        m["state"] = "completed"
        m["completedAt"] = iso(ts)
        m["completedAtMs"] = ts
        m["history"].append({"at": iso(ts), "state": "completed", "why": "Fid finalized it and the result is working"})
        if m["id"] not in {c["id"] for c in ledger["counted"]}:
            ledger["counted"].append({"id": m["id"], "completedAt": m["completedAt"], "completedAtMs": ts,
                                      "showOnPanel": m["showOnPanel"]})
            m["counted"] = True
        log(ledger, ts, f"completed {m['id']}")


def find_target(ledger, ref, owner=None):
    ref_n = norm(ref or "")
    ms = ledger["missions"]
    if ref_n:
        for m in ms:
            if m["id"] == (ref or "").strip() or ref_n in norm(m["title"]) or ref_n in m.get("keys", []):
                return m
    if owner:
        return open_for_owner(ledger, owner)
    opens = [m for m in ms if m["state"] in OPEN_STATES]
    return opens[-1] if len(opens) == 1 else None


def apply_explicit(ledger, ref, action, ts, why):
    action = action.lower()
    m = find_target(ledger, ref)
    if not m:
        return
    if action == "blocked":
        if m["state"] in OPEN_STATES:
            set_state(m, "blocked", ts, why)
    elif action == "paused":
        if m["state"] in OPEN_STATES:
            set_state(m, "paused", ts, why)
    elif action == "dropped":
        if m["state"] != "completed":
            set_state(m, "dropped", ts, why)
    elif action in ("resumed", "resume", "reopened"):
        if m["state"] in ("blocked", "paused", "dropped"):
            set_state(m, "open", ts, why)
    elif "priority" in action:
        pr = "high" if "high" in action else "low" if "low" in action else "normal"
        m["priority"] = pr
        m["history"].append({"at": iso(ts), "state": m["state"], "why": f"priority {pr}: {why}"})


CARRIED = os.environ.get("MISSIONS_CARRIED", "/workspace/status-panel/missions-carried.json")


def apply_carried(ledger):
    """Re-add completions Fid approved carrying over (missions-carried.json).

    Runs every writer pass, so the carry persists. Each carried id is added at
    most once. Nothing else in the ledger is changed.
    """
    if not os.path.exists(CARRIED):
        return
    with open(CARRIED, encoding="utf-8") as f:
        data = json.load(f)
    have = {m["id"] for m in ledger["missions"]}
    counted = {c["id"] for c in ledger["counted"]}
    for it in data.get("items", []):
        mid = it["id"]
        if mid not in have:
            ledger["missions"].append({
                "id": mid, "title": it["title"], "owner": it["owner"], "ownerId": it.get("ownerId"),
                "state": "completed", "priority": "normal",
                "openedAt": it["completedAt"], "openedAtMs": it["completedAtMs"],
                "completedAt": it["completedAt"], "completedAtMs": it["completedAtMs"],
                "source": {"kind": "carried", "from": "completions.json", "key": it.get("sourceKey"),
                           "approved": data.get("approvedAt")},
                "doneWhen": "Carried into the live count by Fid's typed yes at 6:57 PM CT.",
                "evidence": {"botReport": None, "working": None, "fidFinalized": {"text": "yes carry the three older completions into the live daily count"}},
                "keys": [], "asks": [], "links": [], "relays": [], "provisionalOwner": False,
                "showOnPanel": True, "counted": True, "carried": True,
                "history": [{"at": it["completedAt"], "state": "completed", "why": "carried from completions.json"}],
            })
            have.add(mid)
            log(ledger, it["completedAtMs"], f"carried {mid}")
        if mid not in counted:
            ledger["counted"].append({"id": mid, "completedAt": it["completedAt"],
                                      "completedAtMs": it["completedAtMs"], "showOnPanel": True, "carried": True})
            counted.add(mid)


def apply_overrides(ledger, now):
    if not os.path.exists(OVERRIDES):
        return
    applied = set(ledger.setdefault("overridesApplied", []))
    with open(OVERRIDES, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            mm = re.match(r"mission\s+(.+?)\s*:\s*(.+)$", line, re.I)
            if not mm:
                continue
            ref, val = mm.group(1).strip(), mm.group(2).strip().lower()
            key = f"{ref}|{val}"
            if key in applied:
                continue
            target = next((m for m in ledger["missions"] if m["id"] == ref), None)
            if target is None:
                continue
            ts = int(now.timestamp() * 1000)
            if val.startswith("priority"):
                apply_explicit(ledger, ref, val, ts, "missions-overrides.txt")
            elif val in ("blocked", "paused", "dropped", "resumed", "resume", "reopened"):
                apply_explicit(ledger, ref, val, ts, "missions-overrides.txt")
            elif val in ("show", "hide"):
                target["showOnPanel"] = val == "show"
            elif val.startswith("fid finalized"):
                target["evidence"]["fidFinalized"] = {"at": iso(ts), "text": line, "by": "missions-overrides.txt (Fid)"}
                try_complete(ledger, target, ts)
            elif val.startswith("working"):
                target["evidence"]["working"] = {"at": iso(ts), "text": line, "by": "missions-overrides.txt"}
                try_complete(ledger, target, ts)
            else:
                continue
            applied.add(key)
            ledger["overridesApplied"] = sorted(applied)
            log(ledger, ts, f"override: {line}")


def classify_request(aid, role, mc, eid, body):
    """Return (kind, key, title) for a mission-opening request, else None."""
    text = re.sub(r"\s+", " ", body or "").strip()
    if role != "user" or mc != 1:
        return None
    if text.lower().startswith("completion summary"):
        return None
    # Fid typed directly in this bot's main chat.
    if len(text) <= 220 and TYPED_FID.match(text) and len(norm(text)) >= 4 and "?" not in text and not FID_FINAL.match(text):
        return "fid-typed", norm(text), short_title(text)
    # Request relayed to the bot that does the work, quoting Fid's typed words.
    m = RELAY_TYPED.search(text[:400])
    if m and (GOAL.search(text) or len(text) > 60) and not STATUS_CHECK.match(text):
        quoted = m.group(1)
        title = goal_title(text) or quoted
        return "relay", norm(quoted), short_title(title)
    # Request recorded from a call, with a stated goal.
    if CALL_REQ.search(text[:300]) and GOAL.search(text) and not STATUS_CHECK.match(text) and not DESIGN_ONLY.search(text[:200]):
        g = goal_title(text)
        return "call-request", "goal:" + norm(g), short_title(g)
    return None


def update(cur, now):
    ledger, created = load_ledger(now)
    names = agent_names()
    start_ms = ms_of(ledger["trackingStartedAt"])
    rows = cur.execute(
        """
        SELECT agent_id, entry_id, role, timestamp_ms, body, in_main_chat, seq
        FROM messages
        WHERE timestamp_ms >= ? AND timestamp_ms > ?
        ORDER BY timestamp_ms, seq
        """,
        (start_ms, ledger.get("lastProcessedMs", start_ms - 1)),
    ).fetchall()
    seen = set(ledger.setdefault("seenEntries", []))
    last_ms = ledger.get("lastProcessedMs", start_ms - 1)
    for aid, eid, role, ts, body, mc, seq in rows:
        last_ms = max(last_ms, ts)
        tag = f"{aid}:{eid}:{role}"
        if tag in seen:
            continue
        seen.add(tag)
        text = re.sub(r"\s+", " ", body or "").strip()
        owner_name = names.get(aid, aid[:8])

        # Explicit mission state / priority messages (never free-text "blocked").
        ex = EXPLICIT.search(text[:300])
        if ex and role == "user":
            apply_explicit(ledger, ex.group(1), ex.group(2), ts, f"explicit message in {owner_name} chat")
            continue

        if role == "user" and mc == 1:
            rq = RELAY_TYPED.search(text[:300])
            if rq and ticket_request(rq.group(1)) is not None:
                assign_tickets(ledger)
                apply_ticket_finalize(ledger, ticket_request(rq.group(1)), ts, f"relay of Fid's words in {owner_name} chat", rq.group(1))
                continue

        req = classify_request(aid, role, mc, eid, body)
        if req:
            kind, key, title = req
            src = {"chat": owner_name, "entry": eid, "at": iso(ts), "kind": kind, "text": text[:200]}
            existing = find_by_key(ledger, key)
            if existing:
                if kind == "relay" and existing.get("provisionalOwner") and existing["ownerId"] != aid:
                    existing["relays"].append({"from": existing["owner"], "to": owner_name, "at": iso(ts)})
                    existing["owner"], existing["ownerId"] = owner_name, aid
                    existing["provisionalOwner"] = False
                    existing["history"].append({"at": iso(ts), "state": existing["state"],
                                                "why": f"relay: owner set to {owner_name}, the bot doing the work"})
                else:
                    link(existing, ts, aid, names, eid, text, "relay of same request")
                continue
            if FOLLOW_UP.search(text[:500]):
                parent = open_for_owner(ledger, owner_name, ts)
                if parent:
                    parent["keys"].append(key)
                    link(parent, ts, aid, names, eid, text, "follow-up")
                    continue
            new_mission(ledger, names, aid, title, key, ts, src, provisional=(aid in STREAM_BOTS and owner_name == "Chief of Staff" and kind == "fid-typed"))
            if kind == "relay":
                for a in ASK.findall(text):
                    ledger["missions"][-1]["asks"].append(a.lower())
            continue

        if role == "user" and mc == 1:
            # Fid's own words in a main chat.
            tn = ticket_request(text) if len(text) <= 120 else None
            if tn is not None:
                assign_tickets(ledger)
                apply_ticket_finalize(ledger, tn, ts, f"typed in {owner_name} chat", text)
                continue
            if len(text) <= 120 and FID_FINAL.match(text):
                # Ticket rule: a phrase with no ticket number, such as "looks good", finalizes nothing.
                continue
            # A report from another bot delivered into this chat.
            if REPORT_START.match(text) or len(text) > 220:
                record_report(ledger, names, aid, eid, ts, text, delivered=True)
            continue

        if role == "user" and mc == 0:
            tq = TICKET_CALL.search(text[:600])
            if tq and ticket_request(tq.group(1)) is not None:
                assign_tickets(ledger)
                apply_ticket_finalize(ledger, ticket_request(tq.group(1)), ts, f"call note in {owner_name} chat", tq.group(1))
                continue
            fc = FID_FINAL_CALL.search(text[:600])
            if False and fc and FID_FINAL.match(fc.group(1).strip()):
                quoted = norm(fc.group(1))
                m = find_target(ledger, None, owner_name)
                # Prefer an open mission whose title words appear in the call note.
                for cand in ledger["missions"]:
                    if cand["state"] in OPEN_STATES and any(w in norm(text) for w in norm(cand["title"]).split() if len(w) > 4):
                        m = cand
                        break
                if m:
                    m["evidence"]["fidFinalized"] = {"at": iso(ts), "chat": owner_name, "entry": eid,
                                                     "text": text[:200], "said": fc.group(1)}
                    try_complete(ledger, m, ts)
            continue

        if role == "assistant" and not eid.startswith("agent-outbound-"):
            record_report(ledger, names, aid, eid, ts, text, delivered=False)

    ledger["lastProcessedMs"] = last_ms
    ledger["seenEntries"] = sorted(seen)[-3000:]
    apply_overrides(ledger, now)
    apply_handoffs(ledger, now)
    apply_carried(ledger)
    assign_tickets(ledger)
    save_ledger(ledger)
    return ledger


def record_report(ledger, names, aid, eid, ts, text, delivered):
    owner_name = names.get(aid, aid[:8])
    asks = {a.lower() for a in ASK.findall(text)}
    target = None
    if asks:
        target = next((m for m in ledger["missions"] if asks & set(m.get("asks", []))), None)
    if target is None and not delivered:
        target = open_for_owner(ledger, owner_name, ts)
    if target is None:
        # Delivered report in another bot's chat: match by title words.
        words = set(norm(text[:400]).split())
        best, score = None, 0
        for m in ledger["missions"]:
            if m["state"] not in OPEN_STATES or m["openedAtMs"] > ts:
                continue
            tw = {w for w in norm(m["title"]).split() if len(w) > 3}
            s = len(tw & words) / max(1, len(tw))
            if s > score:
                best, score = m, s
        if score >= 0.5:
            target = best
    if target is None:
        return
    for a in asks:
        if a not in target["asks"]:
            target["asks"].append(a)
    is_report = bool(REPORT_START.match(text)) or len(text) >= 80
    if not is_report:
        return
    rep = {"at": iso(ts), "chat": owner_name, "entry": eid, "text": text[:220]}
    target["evidence"]["botReport"] = rep
    if WORKING.search(text) and not NOT_WORKING.search(text[:600]):
        target["evidence"]["working"] = rep
    if target["state"] in ("open", "in-progress"):
        set_state(target, "waiting on Fid", ts, "bot reported; waiting for Fid to finalize")
    try_complete(ledger, target, ts)
    auto_finalize(ledger, target, ts, text)



# ---- Auto-finalize (approved by Fid, Dec 23 2026 8:00 PM CT) ----
# When a bot report is recorded on a mission, the tracker checks it once on that same
# 15-second pass. Since the 8:07 PM CT tightening, only a verification line whose file hash
# the tracker confirms itself can complete the mission.
# Optional safety check: the file missions-autofinalize.json.
#   missing or {"safetyCheck": "off"}  -> auto-finalize on (default)
#   {"safetyCheck": "on"}             -> nothing auto-finalizes; Fid finalizes as before
#   {"safetyCheck": "on", "tickets": ["M-22"]} -> only those tickets wait for Fid
# Only reports that arrive after AUTO_SINCE_MS are considered, so missions already open when
# this was built are not closed from evidence recorded earlier.
AUTO_CONFIG = os.environ.get("MISSIONS_AUTOFINALIZE", "/workspace/status-panel/missions-autofinalize.json")
AUTO_SINCE_MS = 1798077720000  # Dec 23 2026 8:02 PM CT
# Tightened rule (Fid typed yes, Dec 23 2026 8:07 PM CT): wording in a report never closes a
# mission. The report must carry one verification line that names this mission's ticket and a
# file with its expected SHA-256, and the tracker itself re-hashes that file:
#   verify M-22 sha256 <64 hex characters> <absolute path under /workspace>
# All of these must hold, or the mission stays open:
#   1. the line names this mission's own ticket (a report filed on the wrong mission can't close it)
#   2. the path is an absolute file under /workspace, not a symlink, and can be read
#   3. the file was changed after the mission opened (an untouched old file proves nothing)
#   4. the file's SHA-256, computed now by the tracker, equals the hash in the line
#   5. the report does not say the work is unfinished, failed, or waiting on Fid
# Files that live only on the PC cannot be hashed here, so those missions stay open for Fid.
import hashlib
AUTO_NOT_DONE = re.compile(
    r"\b(?:not|isn['’]?t|aren['’]?t|wasn['’]?t)\s+(?:done|built|installed|finished|complete|completed|started|confirmed)\b|"
    r"\b(?:working on|in progress|still|will report|not yet|pending|blocked|failed|partly|partial)\b",
    re.I)
AUTO_HOLD = re.compile(
    r"\bwaiting on (?:you|fid)\b|\bneeds? (?:your|fid['’]?s) (?:review|approval|check|yes)\b|"
    r"\bfor (?:you|fid) to (?:review|approve|check)\b|\bopen questions?\b",
    re.I)
AUTO_VERIFY = re.compile(
    r"\bverify\s+(M-\d+)\s+sha256\s+([0-9a-fA-F]{64})\s+(/workspace/\S+)", re.I)
AUTO_ROOT = "/workspace/"


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_result(m, text):
    """Return (ok, why). The tracker checks the file itself; the report's wording is not proof."""
    ticket = str(m.get("ticket", "")).upper()
    lines = AUTO_VERIFY.findall(text)
    if not lines:
        return False, "no verification line"
    mine = [(h.lower(), p.rstrip(".,;:)")) for tk, h, p in lines if tk.upper() == ticket]
    if not mine:
        return False, "verification line names a different ticket"
    for want, path in mine:
        real = os.path.realpath(path)
        if not real.startswith(AUTO_ROOT) or os.path.islink(path) or not os.path.isfile(real):
            return False, f"{path} is not a readable file under /workspace"
        if int(os.path.getmtime(real) * 1000) < int(m.get("openedAtMs") or 0):
            return False, f"{path} was not changed after the mission opened"
        got = _sha256(real)
        if got != want:
            return False, f"{path} hash {got[:12]} does not match {want[:12]}"
    return True, "; ".join(f"{p} sha256 {h[:12]} confirmed" for h, p in mine)


def auto_settings():
    try:
        with open(AUTO_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return "off", set()
    mode = str(cfg.get("safetyCheck", "off")).strip().lower()
    tickets = {str(t).upper() for t in cfg.get("tickets", [])}
    return ("on" if mode in ("on", "true", "yes") else "off"), tickets


def auto_finalize(ledger, m, ts, text):
    if ts < AUTO_SINCE_MS or m["state"] not in OPEN_STATES:
        return
    if m["state"] in ("blocked", "paused"):
        return
    head = text[:4000]
    if AUTO_NOT_DONE.search(head) or AUTO_HOLD.search(head) or NOT_WORKING.search(head):
        return
    ok, why = verify_result(m, head)
    if not ok:
        if AUTO_VERIFY.search(head):
            log(ledger, ts, f"{m.get('ticket', m['id'])} not auto-finalized: {why}")
        return
    mode, tickets = auto_settings()
    if mode == "on" and (not tickets or str(m.get("ticket", "")).upper() in tickets):
        log(ledger, ts, f"{m.get('ticket', m['id'])} passed auto-finalize checks but safety check is on; waiting for Fid")
        return
    ev = m["evidence"]
    ev["autoFinalized"] = {"at": iso(ts), "text": text[:160], "verification": why}
    if not ev.get("working"):
        ev["working"] = {"at": iso(ts), "text": text[:220], "by": "auto-finalize"}
    m["state"] = "completed"
    m["completedAt"] = iso(ts)
    m["completedAtMs"] = ts
    m["history"].append({"at": iso(ts), "state": "completed",
                         "why": "auto-finalized: " + why})
    if m["id"] not in {c["id"] for c in ledger["counted"]}:
        ledger["counted"].append({"id": m["id"], "completedAt": m["completedAt"], "completedAtMs": ts,
                                  "showOnPanel": m["showOnPanel"]})
        m["counted"] = True
    log(ledger, ts, f"auto-finalized {m.get('ticket', m['id'])}")

PRIO = {"high": 0, "normal": 1, "low": 2}
STATE_LABEL = {"open": "Open", "in-progress": "In progress", "waiting on Fid": "Waiting on Fid",
               "blocked": "Blocked", "paused": "Paused"}


def _short(text, n=220):
    t = re.sub(r"\s+", " ", text or "").strip()
    return t if len(t) <= n else t[: n - 1].rstrip() + "\u2026"


def completed_entry(m):
    """Completed-mission item for the panel, with the details shown on click."""
    ev = m.get("evidence") or {}
    src = m.get("source") or {}
    carried = bool(m.get("carried"))
    d = {
        "owner": m["owner"],
        "state": "Completed",
        "completedAt": m["completedAt"],
        "openedAt": m.get("openedAt"),
        "priority": m.get("priority", "normal"),
        "doneWhen": m.get("doneWhen", ""),
        "carried": carried,
    }
    if carried:
        d["source"] = "Carried from the earlier daily counter (completions.json) after Fid's typed yes at 6:57 PM CT."
    else:
        d["source"] = _short((src.get("chat", "") + ": " if src.get("chat") else "") + (src.get("text") or ""))
    fin = ev.get("fidFinalized") or {}
    d["fidFinalized"] = _short(fin.get("said") or fin.get("text") or "")
    d["working"] = _short((ev.get("working") or {}).get("text") or "")
    d["botReport"] = _short((ev.get("botReport") or {}).get("text") or "")
    # Completed worker name (Dec 23, 7:58 PM CT approval): a completed mission that had a worker
    # shows the worker's name on its row through displayOwner. The stored owner is unchanged and
    # stays in the details as "Owner".
    worker = (m.get("assignedTo") or {}).get("label")
    if worker:
        d["workingOnIt"] = worker
    return dict({"id": m["id"], "ticket": m.get("ticket", ""), "title": m["title"], "owner": m["owner"],
            "completedAt": m["completedAt"], "detail": d}, **({"displayOwner": worker} if worker else {}))



# ---- Overflow routing to sub-agents (approved by Fid, Dec 23 2026 7:34 PM CT) ----
# Handoff file lines, exact forms only (ticket then action):
#   M-9 overflow            mark an open mission owned by Grok Bot as overflow
#   M-9 overflow clear      unmark, only while no worker is assigned
#   M-9 assign <label>      assign an overflow mission to a sub-agent (label is a short job description)
#   M-9 unassign            return the work to Grok Bot
# The stored owner never changes. Free text never marks or assigns anything.
# Each line is applied once; lines are identified by position and text, so the file is append-only.
HANDOFF_LINE = re.compile(r"^(M-\d+)\s+(overflow clear|overflow|unassign|assign\s+\S.*)$", re.I)
GROK_BOT_OWNER = "Grok Bot"


def apply_handoffs(ledger, now):
    if not os.path.exists(HANDOFFS):
        return
    try:
        with open(HANDOFFS, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    applied = ledger.setdefault("handoffsApplied", [])
    applied_set = set(applied)
    ts = int(now.timestamp() * 1000)
    for i, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key = f"{i}|{line}"
        if key in applied_set:
            continue
        applied.append(key)
        applied_set.add(key)
        mm = HANDOFF_LINE.match(line)
        if not mm:
            log(ledger, ts, f"handoff ignored (not an exact handoff line): {line[:80]}")
            continue
        ticket = mm.group(1).upper()
        action = re.sub(r"\s+", " ", mm.group(2).strip())
        m = next((x for x in ledger["missions"] if str(x.get("ticket", "")).upper() == ticket), None)
        if m is None:
            log(ledger, ts, f"handoff ignored ({ticket} does not exist): {line[:80]}")
            continue
        if m.get("owner") != GROK_BOT_OWNER:
            log(ledger, ts, f"handoff ignored ({ticket} is not owned by Grok Bot): {line[:80]}")
            continue
        if m.get("state") not in OPEN_STATES:
            log(ledger, ts, f"handoff ignored ({ticket} is {m.get('state')}): {line[:80]}")
            continue
        low = action.lower()
        if low == "overflow":
            if m.get("overflow"):
                continue
            m["overflow"] = {"markedAt": iso(ts), "markedBy": "handoff file"}
            log(ledger, ts, f"{ticket} marked overflow")
        elif low == "overflow clear":
            if m.get("assignedTo"):
                log(ledger, ts, f"handoff ignored ({ticket} has a worker assigned; unassign first)")
                continue
            if m.get("overflow"):
                m.pop("overflow", None)
                log(ledger, ts, f"{ticket} overflow cleared")
        elif low == "unassign":
            if m.get("assignedTo"):
                old = m.pop("assignedTo")
                m.setdefault("assignmentHistory", []).append({"at": iso(ts), "action": "unassign", "label": old.get("label")})
                log(ledger, ts, f"{ticket} returned to Grok Bot")
        elif low.startswith("assign"):
            label = action[len("assign"):].strip()[:60]
            if not m.get("overflow"):
                log(ledger, ts, f"handoff ignored ({ticket} is not marked overflow): {line[:80]}")
                continue
            if not label:
                continue
            prev = m.get("assignedTo")
            if prev and prev.get("label") == label:
                continue
            m["assignedTo"] = {"label": label, "kind": "sub-agent", "assignedAt": iso(ts), "assignedBy": "handoff file"}
            m.setdefault("assignmentHistory", []).append({"at": iso(ts), "action": "assign", "label": label})
            log(ledger, ts, f"{ticket} assigned to {label}")


def display_owner(m):
    a = m.get("assignedTo") or {}
    return a.get("label") or m["owner"]


# ---- Ticket numbers (approved by Fid, Dec 23 2026 7:09 PM CT) ----
# M-1, M-2, ... assigned when a mission opens. Never reused, never reset at midnight.
# Existing missions are numbered once, in the order they opened.
TICKET_PHRASE = re.compile(r"^(?:yes[,\s]+)?(?:finalize|approve)\b[\s:]*(.*?)\s*[.!]?$", re.I)
TICKET_REF = re.compile(r"\bM\s*-?\s*(\d+)\b", re.I)
TICKET_CALL = re.compile(r"\bFid (?:typed|said)\b[^\"\u201c]{0,80}[\"\u201c]([^\"\u201d]+)[\"\u201d]", re.I)


def assign_tickets(ledger):
    missions = ledger["missions"]
    used = [int(m["ticket"][2:]) for m in missions if str(m.get("ticket", "")).startswith("M-")]
    nxt = max([ledger.get("nextTicket", 1) - 1] + used) + 1
    missing = [m for m in missions if not m.get("ticket")]
    # Number missions that existed before tickets in the order they opened.
    missing.sort(key=lambda m: (m.get("openedAtMs") or 0, m.get("completedAtMs") or 0))
    for m in missing:
        m["ticket"] = f"M-{nxt}"
        nxt += 1
        log(ledger, m.get("openedAtMs") or 0, f"ticket {m['ticket']} -> {m['id']}")
    ledger["nextTicket"] = nxt


def ticket_request(text):
    """Return list of ticket numbers if text is a finalize/approve phrase, else None."""
    m = TICKET_PHRASE.match(text.strip())
    if not m:
        return None
    rest = m.group(1)
    nums = [int(n) for n in TICKET_REF.findall(rest)]
    leftover = TICKET_REF.sub(" ", rest)
    if re.search(r"\d", leftover):
        nums.append(-1)  # a bare number is not a ticket reference
    return nums


def apply_ticket_finalize(ledger, nums, ts, where, text):
    if len(nums) != 1 or nums[0] < 1:
        log(ledger, ts, f"ticket finalize ignored ({where}): phrase did not name exactly one ticket: {text[:80]}")
        return
    t = f"M-{nums[0]}"
    m = next((x for x in ledger["missions"] if x.get("ticket") == t), None)
    if m is None:
        log(ledger, ts, f"ticket finalize ignored ({where}): {t} does not exist")
        return
    if m["state"] == "completed":
        return  # already completed; never counted twice
    if m["state"] == "dropped":
        log(ledger, ts, f"ticket finalize ignored ({where}): {t} is dropped")
        return
    m["evidence"]["fidFinalized"] = {"at": iso(ts), "text": text[:160], "ticket": t, "by": where}
    if m["state"] in ("blocked", "paused"):
        log(ledger, ts, f"{t} finalized by Fid but mission is {m['state']}")
    try_complete(ledger, m, ts)
    if m["state"] != "completed":
        if m["state"] not in ("blocked", "paused"):
            set_state(m, "waiting on Fid", ts, f"Fid finalized {t}; waiting for evidence the result works")
        log(ledger, ts, f"{t} finalized by Fid, not completed yet: result not shown working")

def panel_view(ledger, now):
    today = now.date().isoformat()
    started = datetime.fromisoformat(ledger["trackingStartedAt"])
    same_day = started.date().isoformat() == today
    opens = [m for m in ledger["missions"] if m["state"] in OPEN_STATES and m["showOnPanel"]]
    opens.sort(key=lambda m: (PRIO.get(m["priority"], 1), m["openedAtMs"]))
    by_id = {m["id"]: m for m in ledger["missions"]}
    done = []
    for c in ledger["counted"]:
        m = by_id.get(c["id"])
        if not m or m["state"] != "completed" or not m["showOnPanel"]:
            continue
        if datetime.fromtimestamp(c["completedAtMs"] / 1000, CT).date().isoformat() != today:
            continue
        done.append(m)
    done.sort(key=lambda m: m["completedAtMs"], reverse=True)
    clock = started.strftime("%-I:%M:%S %p")
    note = (f"Mission count since {clock} CT, when mission tracking started. Earlier missions were not reconstructed."
            if same_day else "Mission completions today, CT.")
    missions = {
        "trackingStartedAt": ledger["trackingStartedAt"],
        "open": [dict({"id": m["id"], "ticket": m.get("ticket", ""), "title": m["title"], "owner": m["owner"], "state": m["state"],
                  "stateLabel": STATE_LABEL.get(m["state"], m["state"]), "priority": m.get("priority", "normal"),
                  "openedAt": m.get("openedAt")},
                 # Overflow mark (Dec 23, 7:57 PM CT approval): an open mission marked overflow
                 # carries overflow: true to the panel right away, before any worker is assigned.
                 **({"overflow": True} if m.get("overflow") else {}),
                 **({"displayOwner": display_owner(m),
                     "detail": {"owner": m["owner"], "workingOnIt": m["assignedTo"].get("label"),
                                "state": STATE_LABEL.get(m["state"], m["state"]), "openedAt": m.get("openedAt")}}
                    if m.get("assignedTo") else {})) for m in opens],
        "completedToday": [completed_entry(m) for m in done],
    }
    completed = {
        "day": today,
        "count": len(done),
        "startedAt": ledger["trackingStartedAt"] if same_day else datetime.combine(now.date(), datetime.min.time(), CT).isoformat(),
        "startedFromNow": same_day,
        "note": note,
        "source": "completed missions",
    }
    return missions, completed
