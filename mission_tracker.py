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
RELAY_TYPED = re.compile(
    r"\bFid typed\s+(?:yes|approval)\b.{0,80}?(?:AM|PM)(?:\s*CT)?(?:\s+[A-Z][a-z]+\s+\d{1,2})?\s*:\s*([^\n]{8,220})"
    r"|\bFid typed\b[^\"“]{0,160}[\"“]([^\"”]+)[\"”]",
    re.I,
)


def relay_typed_text(match):
    """Quoted yes, or unquoted 'Fid typed yes at <time>: <task>'."""
    if not match:
        return ""
    text = (match.group(1) or match.group(2) or "").strip()
    text = text.strip("\"“”")
    text = re.split(r"\s+Goal:\s*", text, maxsplit=1, flags=re.I)[0]
    text = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
    return text.strip(" .")


def names_a_ticket(nums):
    """True only when an approve/finalize phrase names at least one real ticket."""
    return bool(nums) and any(n >= 1 for n in nums)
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
    m = RELAY_TYPED.search(text[:500])
    if m and (GOAL.search(text) or len(text) > 60) and not STATUS_CHECK.match(text):
        quoted = relay_typed_text(m)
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
            rq = RELAY_TYPED.search(text[:500])
            relay_said = relay_typed_text(rq)
            if rq and names_a_ticket(ticket_request(relay_said)):
                assign_tickets(ledger)
                apply_ticket_finalize(ledger, ticket_request(relay_said), ts, f"relay of Fid's words in {owner_name} chat", relay_said)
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
            if names_a_ticket(tn):
                assign_tickets(ledger)
                apply_ticket_finalize(ledger, tn, ts, f"typed in {owner_name} chat", text)
                continue
            if len(text) <= 120 and FID_FINAL.match(text):
                # Ticket rule: a phrase with no ticket number, such as "looks good", finalizes nothing.
                continue
            # A report from another bot delivered into this chat.
            if REPORT_START.match(text) or len(text) > 220:
                record_report(ledger, names, aid, eid, ts, text, delivered=True)
                # Delivered bot reports stored as user-role messages also get the close check.
                reported_done(ledger, names, aid, eid, ts, text)
            continue

        if role == "user" and mc == 0:
            tq = TICKET_CALL.search(text[:600])
            if tq and names_a_ticket(ticket_request(tq.group(1))):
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
            reported_done(ledger, names, aid, eid, ts, text)

        # Reported-done closing (design, Dec 23 2026 9:02 PM CT approval): a bot's own report
        # to Chief of Staff is stored as an agent-outbound message. Those were skipped before.
        if role == "assistant" and eid.startswith("agent-outbound-"):
            reported_done(ledger, names, aid, eid, ts, text)

    ledger["lastProcessedMs"] = last_ms
    ledger["seenEntries"] = sorted(seen)[-3000:]
    apply_overrides(ledger, now)
    apply_handoffs(ledger, now)
    apply_carried(ledger)
    assign_tickets(ledger)
    save_ledger(ledger)
    return ledger


# Item 1 (Nightly Audit Engineer suggestion, copy only, Dec 24 2026): a message is stored as a
# mission's botReport only if it reads like a completion report or is tied to that mission by its
# ask id, its ticket number, or its title. Handoff acknowledgements, nudges, in-progress replies,
# and requests are never stored and never move a mission to "waiting on Fid". A message that is not
# tied by ask or ticket never overwrites a report already stored on the mission.
RR_HANDOFF = re.compile(
    r"^\s*(?:got your (?:typed )?(?:yes|approval)|got it\b|your typed yes\b[^.]{0,80}\bcame through|"
    r"i(?:'m| am) (?:asking|sending|handing)|i(?:'ll| will) (?:ask|send|hand))", re.I)
RR_NUDGE = re.compile(r"\bfid is waiting\b|\bstill waiting on (?:you|fid)\b|\breminder\b|\bnudge\b", re.I)
RR_IN_PROGRESS = re.compile(
    r"\bstill (?:running|working|in progress|going)\b|\bin progress\b|\bnot (?:yet )?(?:started|picked up)\b|"
    r"\bi haven['’]?t (?:added|started|finished)\b|\bis working on\b|\bstarted working\b", re.I)
RR_REQUEST = re.compile(
    r"^\s*(?:fid (?:asked|typed|said)|please\b|can you\b|could you\b)|\bplease run\b", re.I)
RR_COMPLETION = re.compile(
    r"\bcompletion (?:summary|report)\b|\bsimulation summary\b|^\s*(?:done\b|goal:|proof:)|"
    r"\bis (?:now )?(?:built|installed|done|finished|complete|completed|published|live|in place|changed|set|fixed|removed|added|moved)\b|"
    r"\bare (?:now )?(?:built|installed|done|set|in place)\b|\b(?:is|are) now in effect\b|\bnow owns\b|"
    r"\bhas been (?:built|installed|published|changed|updated)\b|\bwas not published\b|\bwere (?:built|installed)\b|"
    r"\bcompiled\b|\bverified\b|\bi checked\b", re.I)
RR_TICKET = re.compile(r"\bM\s*-\s*(\d+)\b", re.I)
RR_STOP = set("the a an and or for to of in on at is it its with that this have has from by be as my me i you your "
             "fid grok bot chief staff mission router game studio make so can when only all one into".split())


def rr_excluded_kind(text):
    head = text[:300]
    if RR_HANDOFF.search(head):
        return "handoff acknowledgement"
    if RR_NUDGE.search(head):
        return "nudge"
    if RR_IN_PROGRESS.search(head) and not RR_COMPLETION.search(head):
        return "in-progress reply"
    if RR_REQUEST.search(head) and not RR_COMPLETION.search(head):
        return "request, not a report"
    return None


def rr_title_match(m, text):
    tw = {w for w in norm(m["title"]).split() if len(w) > 3 and w not in RR_STOP}
    if not tw:
        return False
    words = set(norm(text[:600]).split())
    hit = len(tw & words)
    return hit >= 2 and hit / len(tw) >= 0.34


def rr_keyed(m, asks, text):
    """How the message is tied to the mission: 'ask', 'ticket', 'title', or None."""
    if asks & set(m.get("asks", [])):
        return "ask"
    tk = m.get("ticket")
    if tk and any(f"M-{n}" == tk.upper() for n in RR_TICKET.findall(text[:400])):
        return "ticket"
    if rr_title_match(m, text):
        return "title"
    return None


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
    # Item 1 guard (copy only).
    excluded = rr_excluded_kind(text)
    if excluded:
        return
    keyed = rr_keyed(target, asks, text)
    completion = bool(REPORT_START.match(text)) or bool(RR_COMPLETION.search(text[:400]))
    if not completion and keyed is None:
        return
    if target["evidence"].get("botReport") and keyed is None:
        return  # un-keyed chat never overwrites a report already stored on the mission
    for a in asks:
        if a not in target["asks"]:
            target["asks"].append(a)
    is_report = completion or keyed is not None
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



# ---- Reported-done closing, fulfilled-objective fix (design only, Fid typed yes Dec 23 2026 9:17 PM CT) ----
# Goes forward only on install: update() only reads messages newer than lastProcessedMs.
# A separate helper reevaluate_stored() supports dry-run simulation on a copy and is never called
# automatically on install.
#
# Four core rules (wording alone never closes):
#   1. Lead-first tying + approval wording variants + seconds-bug fix:
#      - Timestamps with seconds (e.g. "9:14:07 PM") are never misread as "14:07".
#      - Natural approval citations ("typed yes to install at 9:10 PM CT", "typed approval ... at 8:59 PM CT",
#        "Fid's 9:14 PM yes", "(7:38 PM CT)", "7:57 PM CT approval") are recognized.
#      - Check the report lead (opening summary + Goal line, before Proof/Changes/Missions opened) first.
#        If explicit approval citations (quoted request or cited approval minute) in the lead tie to
#        exactly 1 open mission, use it; else a single named ticket in the lead; else fall back to full text.
#        Multi-mission summaries still tie to >1 mission and close nothing.
#   2. Scoped hold-phrase checking:
#      - Split report into clauses/sentences.
#      - Ignore hold phrases inside clauses explicitly about another ticket (e.g. "M-13 ... not completed yet").
#      - Ignore constraint-compliance clauses confirming untouched out-of-scope systems ("didn't change completion rules",
#        "live panel, OBS, and the stream were not changed").
#      - For explicit simulation missions ("yes simulate ..."), "on a copy only" is expected, not a hold.
#        For live build/install/edit/publish missions, "on a copy only" / "design only" remains a hard hold.
#   3. Independent result confirmation (4 verifiers):
#      - 3A. Box file SHA-256: live file under /workspace/status-panel/{panel.html, mission_tracker.py, write-status.py}
#            (or an explicit /workspace/... file path named with a full 64-hex SHA-256) matches live SHA-256 now,
#            not a symlink, mtime >= openedAtMs, hash not labeled before/backup/unchanged.
#      - 3B. Ledger edit / read-position rewind: mission asks to move/rewind the read position or live ledger (not
#            a simulation); report names a backup JSON file under /workspace/ with its full 64-hex SHA-256; tracker
#            confirms backup exists, mtime >= openedAtMs, SHA-256 matches, backup lastProcessedMs was ahead/different,
#            and live ledger now reflects the rewind (lastProcessedMs no longer stuck at backup's future value or
#            newer missions/entries recorded).
#      - 3C. Simulation on a copy: mission explicitly asks to simulate (not install/apply/build live); report names
#            an output directory or file(s) under /workspace/; tracker confirms fresh (mtime >= openedAtMs),
#            non-empty, non-symlink artifact(s) exist on disk.
#      - 3D. Public GitHub publish (opt-in via MISSIONS_GITHUB_VERIFY=1, default off so tracker stays offline):
#            mission asks to publish a public GitHub repo; report gives https://github.com/<owner>/<repo> + commit SHA;
#            bounded 3s public API GET confirms repo is public and commit exists after openedAtMs.
#   4. Unverifiable results (OBS, Windows PC, websites, design-only):
#      - Never auto-close without Fid (wording alone never closes).
#      - Optional manual-finalize fix (in apply_ticket_finalize): an explicit typed "finalize M-n" for a single
#        non-blocked, non-paused mission completes M-n without requiring the heuristic working regex.
RD_SINCE_MS = 1798081320000  # Dec 23 2026 9:02 PM CT
RD_FILES = ("panel.html", "mission_tracker.py", "write-status.py")
RD_FILE_WORDS = re.compile(r"\bpanel\b|\btracker\b|mission rows?|overflow mark|worker name|status panel tool", re.I)
RD_NOT_FILE = re.compile(
    r"\bOBS\b|\bcapture\b|\bscene\b|live scout|\bgithub\b|\brepo\b|twitch|\blinktree\b|\bbio\b|"
    r"\bPC\b|DESKTOP-|\bpublish", re.I)
RD_DESIGN = re.compile(r"\bdesign[- ]only\b|\bnothing (?:was )?built\b|\breview only\b|\bproposal only\b", re.I)
RD_SIM_REQ = re.compile(r"\bsimulat(?:e|ion|ing)\b", re.I)
RD_LEDGER_REQ = re.compile(r"\bread position\b|\blastProcessedMs\b|\bledger\b", re.I)
RD_GITHUB_REQ = re.compile(r"\bgithub\b.*\bpublish|\bpublish\b.*\bgithub|\bcreate a public github repo", re.I)

RD_HOLD_CORE = re.compile(
    r"\bnot (?:yet )?(?:installed|built|done|finished|complete|completed|published|started)\b|"
    r"\bnothing (?:was |is )?(?:installed|changed|built|moved)\b|\bstopped\b|\bretract\w*\b|"
    r"\bdidn['\u2019]?t (?:install|change|start)\b|\bdid not (?:install|move|start|publish)\b|"
    r"\bhaven['\u2019]?t installed\b|\bnot picked up\b|\bstill (?:in progress|working on|blocked)\b|"
    r"\bisn['\u2019]?t done\b|\bnot yet\b|\bfailed\b|\bexplanation only\b",
    re.I)
RD_HOLD_COPY = re.compile(r"\bon a copy only\b|\btested on a copy\b|\bcopy only\b", re.I)
RD_REVIEW = re.compile(
    r"\bneeds? (?:your|fid['’]?s) (?:review|approval|check|yes)\b|\bfor (?:you|fid) to (?:review|approve|check)\b|"
    r"\btell me if\b|\blet me know if\b|\bbefore i call it done\b|\bonly after a refresh\b",
    re.I)
# Constraint-compliance clauses confirming out-of-scope systems were intentionally left untouched.
RD_OUT_OF_SCOPE_CLAUSE = re.compile(
    r"\b(?:didn['\u2019]?t|did not) change (?:completion rules|the live|panel|obs|any)|"
    r"\b(?:live panel|panel\.html|live tracker|obs|the stream|no panel files|no secrets|nothing was overwritten)\b[^.]{0,60}\b(?:not changed|unchanged|untouched|were not changed)\b|"
    r"\bno (?:mission|missions) closed\b|\binstall closed no mission\b|\bclosed no mission\b|"
    r"\bno stored reports were re-read\b|\bnothing was finalized by hand\b|"
    r"\bno handoff lines\b|"
    r"\bbefore creating it\b|"
    r"\b(?:didn['\u2019]?t|did not) change (?:Mission Router|dr eggbot)\b",
    re.I)

# Fixed approval-time regex: negative lookbehind (?<![\d:]) and negative lookahead (?!:\d\d) prevent
# misreading "9:14:07 PM" as "14:07", and support natural approval phrasing variants.
_HM = r"(?<![\d:])(\d{1,2}:\d\d)(?!:\d\d)"
RD_TIME = re.compile(
    rf"typed (?:yes|approval)(?:\s+(?:to\s+\w+){{0,4}})?(?:\s+is in your transcript)?\s+at\s+{_HM}\s*(?:AM|PM)"
    rf"|\b(?:from\s+)?fid['\u2019]?s\s+{_HM}\s*(?:AM|PM)(?:\s*CT)?\s+(?:typed\s+)?(?:yes|approval)"
    rf"|\({_HM}\s*(?:AM|PM)(?:\s*CT)?\)"
    rf"|{_HM}\s*(?:AM|PM)(?:\s*CT)?\s+(?:approval|typed yes)"
    rf"|both\s+{_HM}\s*(?:AM|PM)",
    re.I)
RD_HASH = re.compile(r"\b[0-9a-f]{64}\b", re.I)
RD_WS_PATH = re.compile(r"/workspace/[A-Za-z0-9_./-]+")
RD_GH_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
RD_GH_COMMIT = re.compile(r"\bcommit(?:\s+is|\s+sha)?\s+([0-9a-f]{7,40})\b", re.I)
RD_LEAD_CUT = re.compile(
    r"\b(?:Proof:|Messages re-read:|Changes the simulated|Missions opened:|Missions changed|"
    r"Missions closed:|Output location:|Open questions:|Problem found:|What changed)\b"
)


def _rd_norm(s):
    return re.sub(r"\s+", " ", (s or "").lower().replace("\u2019", "'")).strip()


def _rd_minute(m):
    return datetime.fromtimestamp(m["openedAtMs"] / 1000, CT).strftime("%-I:%M")


def _rd_bots(m):
    bots = {m.get("owner")}
    for r in m.get("relays", []):
        bots.add(r.get("to"))
        bots.add(r.get("from"))
    return bots


def _rd_lead(text):
    mm = RD_LEAD_CUT.search(text)
    cut = mm.start() if mm else len(text)
    return text[:min(cut, 650)]


def _rd_match_scope(opens, scope_text):
    low = _rd_norm(scope_text)
    quoted = [m for m in opens if len(_rd_norm((m.get("source") or {}).get("text"))) >= 12
              and _rd_norm(m["source"]["text"]) in low]
    times = {next(g for g in mm.groups() if g) for mm in RD_TIME.finditer(scope_text)}
    timed = [m for m in opens if _rd_minute(m) in times] if times else []
    if times and len(timed) != len(times):
        timed = []  # a cited approval time fits 0 or >1 open missions
    # Explicit approval citations (quoted request or approval minute) take priority over passing ticket mentions.
    explicit = {}
    for m in quoted + timed:
        explicit[m["id"]] = m
    if explicit:
        return list(explicit.values())
    tickets = {f"M-{n}" for n in TICKET_REF.findall(scope_text)}
    named = [m for m in opens if m.get("ticket") in tickets] if len(tickets) == 1 else []
    return named


RD_DONE_LEAD = re.compile(
    r"\bnow owns\b|\bis now in effect\b|\bis changed to\b|\bcompiled cleanly\b|"
    r"\bis installed\b|\bis created\b|\bnow owns the status panel\b",
    re.I)

RD_TITLE_STOP = {
    "the", "and", "for", "with", "from", "that", "this", "into", "onto", "only",
    "yes", "have", "has", "was", "were", "are", "its", "not", "now", "then",
    "under", "after", "before", "about", "what", "when", "your", "you",
}


def _rd_title_words(m):
    words = re.findall(r"[a-z0-9][a-z0-9+-]*", _rd_norm(m.get("title") or ""))
    return {w for w in words if len(w) > 2 and w not in RD_TITLE_STOP}


def _rd_title_tie(opens, text):
    """If no approval citation or ticket names a mission, tie by title words.
    Use the lead only, and only when exactly one open mission shares at least
    three distinctive title words and no other open mission shares as many."""
    lead = _rd_norm(_rd_lead(text))
    lead_words = set(re.findall(r"[a-z0-9][a-z0-9+-]*", lead))
    scored = []
    for m in opens:
        shared = _rd_title_words(m) & lead_words
        if len(shared) >= 3:
            scored.append((len(shared), m))
    if not scored:
        return []
    scored.sort(key=lambda x: x[0], reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return []
    return [scored[0][1]]


def rd_candidates(ledger, text):
    opens = [m for m in ledger["missions"] if m["state"] in OPEN_STATES]
    lead = _rd_lead(text)
    cands = _rd_match_scope(opens, lead)
    if cands:
        return cands
    cands = _rd_match_scope(opens, text)
    if cands:
        return cands
    tied = _rd_title_tie(opens, text)
    if len(tied) == 1 and not RD_DONE_LEAD.search(_rd_lead(text)):
        return []
    return tied


def _rd_kind(m):
    req = ((m.get("source") or {}).get("text") or "") + " " + (m.get("title") or "")
    if RD_SIM_REQ.search(req) and not re.search(r"\binstall\b|\bapply\b", req, re.I):
        return "simulation"
    if RD_DESIGN.search(req) or (re.search(r"\bdesign\b", req, re.I) and not re.search(r"\bbuild\b|\binstall\b", req, re.I)):
        return "design"
    if RD_LEDGER_REQ.search(req) and not RD_NOT_FILE.search(req):
        return "ledger"
    if RD_GITHUB_REQ.search(req):
        return "github"
    if RD_NOT_FILE.search(req):
        return "external"
    return "box-file"


def rd_file_change(m, text=""):
    req = ((m.get("source") or {}).get("text") or "") + " " + (m.get("title") or "")
    if _rd_kind(m) != "box-file":
        return False
    return bool(RD_FILE_WORDS.search(req)) or bool(re.search(r"\bbuild\b|\binstall\b", req, re.I)
                                                and any(f in text for f in RD_FILES))


RD_OTHER_CONT = re.compile(r"^(?:its|it\s+(?:is|was|has|does|did|would)|this one|that one|the event log)\b", re.I)

def rd_has_hold(m, text, kind):
    """Scoped hold check: ignore clauses about other tickets (including immediate pronoun
    follow-ups like 'M-30 is waiting. Its stored botReport ...') and out-of-scope constraint
    statements. For simulation missions, 'on a copy only' is expected; for live missions, it is a hard hold."""
    my_tk = str(m.get("ticket", "")).upper()
    if kind != "simulation" and RD_DESIGN.search(text[:300]):
        return True, "report says design-only or review-only"
    clauses = re.split(r"(?<=[.!?])\s+|\n+", text)
    other_topic = False
    for cl in clauses:
        s = cl.strip()
        if not s:
            continue
        tks = {f"M-{n}" for n in TICKET_REF.findall(s)}
        if tks and my_tk not in tks:
            other_topic = True
            continue  # clause is explicitly about another mission (e.g. M-13, M-30)
        if other_topic and not tks and RD_OTHER_CONT.match(s):
            continue  # immediate pronoun continuation of that other mission
        other_topic = False
        if RD_OUT_OF_SCOPE_CLAUSE.search(s):
            continue  # constraint-compliance statement about untouched out-of-scope systems
        if RD_HOLD_CORE.search(s):
            return True, f"hold phrase in report clause: {s[:90]}"
        if kind != "simulation" and RD_HOLD_COPY.search(s):
            return True, f"copy-only phrase on non-simulation mission: {s[:90]}"
        if RD_REVIEW.search(s):
            return True, f"report asks for Fid's review/approval: {s[:90]}"
    return False, ""


RD_LABELS = (
    ("panel.html", re.compile(r"panel\.html|\bpanel\b", re.I)),
    ("mission_tracker.py", re.compile(r"mission_tracker\.py|\btracker\b", re.I)),
    ("write-status.py", re.compile(r"write-status\.py", re.I)),
)
RD_BEFORE = re.compile(r"\b(?:before|backup|unchanged|starting)\b", re.I)


def rd_confirm_box_file(m, text):
    """Rule 3A: confirm live SHA-256 of panel.html, mission_tracker.py, write-status.py, or an explicit /workspace path."""
    checked = []
    for h in RD_HASH.finditer(text):
        pre = text[max(0, h.start() - 180): h.start()]
        best = None
        for fname, rx in RD_LABELS:
            for lab in rx.finditer(pre):
                if best is None or lab.start() > best[0]:
                    best = (lab.start(), lab.end(), "/workspace/status-panel/" + fname)
        for pm in RD_WS_PATH.finditer(pre):
            p = pm.group(0).rstrip(".,;:)")
            if best is None or pm.start() > best[0]:
                best = (pm.start(), pm.end(), p)
        if best is None:
            continue
        between = pre[best[1]:]
        if RD_BEFORE.search(between) or RD_BEFORE.search(pre[max(0, best[0] - 25): best[0]]):
            continue
        path = best[2]
        real = os.path.realpath(path)
        if not real.startswith("/workspace/") or os.path.islink(path) or not os.path.isfile(real):
            continue
        if int(os.path.getmtime(real) * 1000) < int(m.get("openedAtMs") or 0):
            checked.append(f"{path} was not changed after the mission opened")
            continue
        if _sha256(real) == h.group(0).lower():
            return True, f"box-file: {path} sha256 {h.group(0)[:12].lower()} confirmed"
    return False, "no file hash in the report matches the live file" + (f" ({checked[0]})" if checked else "")


def rd_confirm_ledger(ledger, m, text):
    """Rule 3B: confirm a live ledger / read-position edit via verified backup file + live ledger state."""
    hashes = [h.group(0).lower() for h in RD_HASH.finditer(text)]
    if not hashes:
        return False, "ledger edit report has no full SHA-256 for its backup"
    paths = [p.rstrip(".,;:)") for p in RD_WS_PATH.findall(text)]
    backup_candidates = [p for p in paths if "backup" in p.lower() or "before-" in p.lower()]
    for bp in backup_candidates:
        real = os.path.realpath(bp)
        if not real.startswith("/workspace/") or os.path.islink(bp) or not os.path.isfile(real):
            continue
        if int(os.path.getmtime(real) * 1000) < int(m.get("openedAtMs") or 0):
            continue
        bhash = _sha256(real)
        if bhash not in hashes:
            continue
        try:
            with open(real, encoding="utf-8") as f:
                bdata = json.load(f)
        except Exception:
            continue
        old_pos = int(bdata.get("lastProcessedMs") or 0)
        cur_pos = int(ledger.get("lastProcessedMs") or 0)
        old_n = len(bdata.get("missions") or [])
        cur_n = len(ledger.get("missions") or [])
        # Confirm live ledger moved off the backup's state (e.g. rewound from future timestamp or processed new missions).
        if cur_pos != old_pos or cur_n > old_n:
            return True, f"ledger-edit: backup {bp} sha256 {bhash[:12]} confirmed; live ledger moved (pos {old_pos} -> {cur_pos}, missions {old_n} -> {cur_n})"
    return False, "ledger edit could not be confirmed from backup hash and live ledger state"


def rd_confirm_simulation(m, text):
    """Rule 3C: confirm a simulation-on-a-copy mission produced fresh non-empty artifacts under /workspace/."""
    opened_ms = int(m.get("openedAtMs") or 0)
    paths = [p.rstrip(".,;:)") for p in RD_WS_PATH.findall(text)]
    fresh = []
    for p in paths:
        real = os.path.realpath(p)
        if not real.startswith("/workspace/") or os.path.islink(p):
            continue
        if os.path.isfile(real):
            if os.path.getsize(real) > 0 and int(os.path.getmtime(real) * 1000) >= opened_ms:
                fresh.append(real)
        elif os.path.isdir(real):
            for entry in sorted(os.listdir(real)):
                ep = os.path.join(real, entry)
                if not os.path.islink(ep) and os.path.isfile(ep) and os.path.getsize(ep) > 0:
                    if int(os.path.getmtime(ep) * 1000) >= opened_ms:
                        fresh.append(ep)
    if fresh:
        return True, f"simulation: {len(fresh)} fresh artifact(s) confirmed under {os.path.dirname(fresh[0])}"
    return False, "no fresh simulation artifact under /workspace/ confirmed on disk"


def _default_github_verifier(owner, repo, sha, opened_ms):
    """Bounded 3s public GitHub API check. Only called when MISSIONS_GITHUB_VERIFY=1."""
    import urllib.request
    hdrs = {"User-Agent": "mission-tracker", "Accept": "application/vnd.github+json"}
    req1 = urllib.request.Request(f"https://api.github.com/repos/{owner}/{repo}", headers=hdrs)
    with urllib.request.urlopen(req1, timeout=3) as r1:
        rdata = json.loads(r1.read().decode("utf-8"))
    if rdata.get("private") is not False:
        return False, "GitHub repo is not public"
    req2 = urllib.request.Request(f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}", headers=hdrs)
    with urllib.request.urlopen(req2, timeout=3) as r2:
        cdata = json.loads(r2.read().decode("utf-8"))
    if not str(cdata.get("sha", "")).lower().startswith(sha.lower()):
        return False, "GitHub commit SHA mismatch"
    return True, f"github: public {owner}/{repo} commit {sha[:7]} confirmed"


def rd_confirm_github(m, text, verifier=None):
    """Rule 3D: opt-in public GitHub publish check (default off unless MISSIONS_GITHUB_VERIFY=1 or verifier injected)."""
    if verifier is None and os.environ.get("MISSIONS_GITHUB_VERIFY", "0") != "1":
        return False, "GitHub publish verification is opt-in (offline by default; stays manual)"
    gm = RD_GH_URL.search(text)
    cm = RD_GH_COMMIT.search(text)
    if not gm or not cm:
        return False, "GitHub report missing public repo URL or commit SHA"
    fn = verifier or _default_github_verifier
    try:
        return fn(gm.group(1), gm.group(2), cm.group(1), int(m.get("openedAtMs") or 0))
    except Exception as e:
        return False, f"GitHub API check failed: {e}"


DEEPKEEP_LIVE = "/home/fid/Unity/Projects/Deepkeep/Assets/Scripts/DeepkeepM1Bootstrap.cs"
DEEPKEEP_NAME = "DeepkeepM1Bootstrap.cs"
# The tracker runs on the box and cannot read WSL directly. This mirror is a copy of the
# live WSL file. It is only trusted while its SHA-256 is the hash being confirmed, and a
# stale mirror cannot confirm a newer live file.
DEEPKEEP_MIRROR = os.environ.get(
    "DEEPKEEP_MIRROR", "/workspace/status-panel/deepkeep-live/DeepkeepM1Bootstrap.cs")


def rd_confirm_deepkeep(m, text):
    """Confirm a Deepkeep result only when the report names the script and a SHA-256 that matches the mirrored live file."""
    if DEEPKEEP_NAME not in text and DEEPKEEP_LIVE not in text:
        return False, "report does not name DeepkeepM1Bootstrap.cs"
    hashes = [h.group(0).lower() for h in RD_HASH.finditer(text)]
    if not hashes:
        return False, "report names the Deepkeep script but gives no SHA-256"
    path = DEEPKEEP_MIRROR
    if not os.path.isfile(path) or os.path.islink(path):
        return False, "Deepkeep live mirror is not readable"
    got = _sha256(path)
    if got in hashes:
        return True, f"deepkeep: {DEEPKEEP_NAME} sha256 {got[:12]} matches the mirrored live file"
    return False, f"Deepkeep hash {got[:12]} does not match the hash in the report"


def rd_is_deepkeep_change(m):
    """True only when the mission's own request is a Deepkeep change, not a tracker fix that mentions Deepkeep."""
    req = ((m.get("source") or {}).get("text") or "") + " " + (m.get("title") or "")
    if not re.search(r"deepkeep", req, re.I):
        return False
    if re.search(r"\btracker\b|mission_tracker\.py", req, re.I):
        return False
    return True


GB_PROFILE = "/home/box/agent-data/agents/1daeb1d2-f9d8-4b31-83de-7e5754224d24/profile.json"
COS_PROFILE = "/home/box/agent-data/agents/039b9829-ff81-46f9-b6af-7ad15806d382/profile.json"
GATE_V4 = "/workspace/approval-gate-draft/unified-approval-gate-v4-in-effect.md"
GATE_SILENCE = "/workspace/approval-gate-draft/unified-approval-gate-v4-silence-in-effect.md"
HYBRID_NOTES = "/workspace/nightly-audit-proposal/hybrid-audit-draft-notes.md"
HYBRID_REGISTRY = "/workspace/nightly-audit-proposal/scanned-missions-registry.json"


def _rd_read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _rd_fresh(path, m):
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    return int(os.path.getmtime(path) * 1000) >= int(m.get("openedAtMs") or 0)


def rd_nonfile_kind(m):
    req = _rd_norm(((m.get("source") or {}).get("text") or "") + " " + (m.get("title") or ""))
    if "assign the status panel and mission tracker" in req:
        return "profile-assign"
    if "nightly audit engineer routine" in req and "hybrid" in req:
        return "routine-hybrid"
    if "silence revision" in req:
        return "gate-silence"
    if "approval-gate draft version 4" in req or "approval gate draft version 4" in req:
        return "gate-v4"
    return None


def rd_confirm_nonfile(m, text):
    """Confirm profile, routine, or approval-gate work from the saved file, not from wording."""
    kind = rd_nonfile_kind(m)
    if kind == "profile-assign":
        body = _rd_read(GB_PROFILE)
        if body is None:
            return False, "Grok Bot profile is not readable"
        if not _rd_fresh(GB_PROFILE, m):
            return False, "Grok Bot profile was not changed after the mission opened"
        if "owns the status panel and mission tracker" not in body.lower():
            return False, "Grok Bot profile does not say it owns the status panel and mission tracker"
        return True, "profile: Grok Bot profile says it owns the status panel and mission tracker, sha256 " + _sha256(GB_PROFILE)[:12]
    if kind == "routine-hybrid":
        # The saved routine is not a file this tracker can read. Notes and the
        # registry are not the routine itself, so this stays unconfirmed.
        return False, "saved Nightly Audit Engineer routine is not readable from the box, so the hybrid change cannot be confirmed"
    if kind == "gate-v4":
        body = _rd_read(COS_PROFILE) or ""
        gate = _rd_read(GATE_V4) or ""
        if not _rd_fresh(COS_PROFILE, m):
            return False, "Chief of Staff profile was not changed after the mission opened"
        if "yes approve approval-gate draft version 4" not in body.lower():
            return False, "Chief of Staff profile does not record the version 4 approval"
        if "version 4" not in gate.lower():
            return False, "approval-gate version 4 in-effect file is missing"
        return True, "approval-gate: Chief of Staff profile records version 4, profile sha256 " + _sha256(COS_PROFILE)[:12]
    if kind == "gate-silence":
        body = _rd_read(COS_PROFILE) or ""
        gate = _rd_read(GATE_SILENCE) or ""
        if not _rd_fresh(COS_PROFILE, m):
            return False, "Chief of Staff profile was not changed after the mission opened"
        if "silence after the 30-second echo lets the action proceed" not in body.lower():
            return False, "Chief of Staff profile does not say silence after the echo lets the action proceed"
        if "silence" not in gate.lower():
            return False, "silence in-effect file is missing"
        return True, "approval-gate: Chief of Staff profile records the silence revision, profile sha256 " + _sha256(COS_PROFILE)[:12]
    return False, "not a non-file result this check covers"


DEEPKEEP_SCRIPT_RESULT = re.compile(
    r"\binstall\w*\b[^.]{0,80}\b(?:live\s+)?(?:deepkeep\s+)?script\b|"
    r"\b(?:live\s+)?(?:deepkeep\s+)?script\b[^.]{0,40}\binstall\w*\b|"
    r"\b(?:change|update|edit|modify|replace|rewrite)\w*\s+(?:the\s+)?live\s+(?:deepkeep\s+)?script\b|"
    r"\bput\w*\b[^.]{0,80}\binto\s+the\s+live\s+(?:deepkeep\s+)?script\b",
    re.I)
DEEPKEEP_NOT_SCRIPT_RESULT = re.compile(
    r"\bwithout\s+(?:changing|touching|modifying)\s+the\s+live\s+script\b|"
    r"\b(?:create|creating)\s+(?:a\s+)?(?:private\s+|public\s+)?(?:\w+\s+)?repo\b|\bcompile\w*\b",
    re.I)


def rd_is_deepkeep_script_result(m):
    """True only when the Deepkeep mission's own completion is the live script (a script hash).
    Repo creation, compile-and-report, and other Deepkeep work that says the live script was not
    changed are not script-hash results, so a later script hash must not hold them."""
    if not rd_is_deepkeep_change(m):
        return False
    req = ((m.get("source") or {}).get("text") or "") + " " + (m.get("title") or "")
    if DEEPKEEP_NOT_SCRIPT_RESULT.search(req):
        return False
    return bool(DEEPKEEP_SCRIPT_RESULT.search(req))


def rd_confirm(m, text, ledger=None, github_verifier=None):
    # A report can name the Deepkeep script while the mission is something else,
    # such as a tracker fix. Use the Deepkeep hash check only for a Deepkeep change.
    if (DEEPKEEP_NAME in text or DEEPKEEP_LIVE in text) and rd_is_deepkeep_script_result(m):
        return rd_confirm_deepkeep(m, text)
    if rd_nonfile_kind(m):
        return rd_confirm_nonfile(m, text)
    kind = _rd_kind(m)
    if kind == "box-file":
        if not rd_file_change(m, text):
            return False, "result is not a box file change the tracker can check"
        return rd_confirm_box_file(m, text)
    if kind == "ledger":
        if ledger is None:
            return False, "ledger state unavailable for confirmation"
        return rd_confirm_ledger(ledger, m, text)
    if kind == "simulation":
        return rd_confirm_simulation(m, text)
    if kind == "github":
        return rd_confirm_github(m, text, verifier=github_verifier)
    if kind == "design":
        return False, "design-only mission stays manual until Fid approves"
    return False, "external result (OBS, PC, or website) cannot be confirmed from the box; stays manual"


def _rd_close(ledger, m, ts, text, why):
    ev = m["evidence"]
    ev["autoFinalized"] = {"at": iso(ts), "text": text[:160], "verification": why, "rule": "fulfilled objective"}
    if not ev.get("working"):
        ev["working"] = {"at": iso(ts), "text": text[:220], "by": "fulfilled-objective check"}
    m["state"] = "completed"
    m["completedAt"] = iso(ts)
    m["completedAtMs"] = ts
    m["history"].append({"at": iso(ts), "state": "completed", "why": "closed, fulfilled objective: " + why})
    if m["id"] not in {c["id"] for c in ledger["counted"]}:
        ledger["counted"].append({"id": m["id"], "completedAt": m["completedAt"], "completedAtMs": ts,
                                  "showOnPanel": m["showOnPanel"]})
        m["counted"] = True
    log(ledger, ts, f"closed {m.get('ticket', m['id'])}, fulfilled objective: {why}")


def reported_done(ledger, names, aid, eid, ts, text, dry=False, github_verifier=None):
    """Try to close the one mission this report is about. Returns (ticket or None, reason)."""
    if ts < RD_SINCE_MS and not dry:
        return None, "report is from before 9:02 PM CT"
    bot = names.get(aid, aid[:8])
    outbound = eid.startswith("agent-outbound-")
    if not outbound and bot != "Chief of Staff":
        return None, "not a bot report"
    if outbound and bot == "Chief of Staff" and re.match(r"^(?:fid typed|fid asked|fid said|stop\b|for the copy-only|this is part of|addition to the)", text, re.I):
        return None, "Chief of Staff relay, not a report"
    cands = rd_candidates(ledger, text)
    cands = [m for m in cands if m["openedAtMs"] <= ts]
    if len(cands) != 1:
        return None, f"report is tied to {len(cands)} open missions" + (
            " (" + ", ".join(sorted(x.get("ticket", "") for x in cands)) + ")" if cands else "")
    m = cands[0]
    if m.get("stale"):
        return m.get("ticket"), "mission is flagged stale; left for review, not closed"
    if bot not in _rd_bots(m) and not (m.get("provisionalOwner") and bot == "Mission Router"):
        return m.get("ticket"), f"report is from {bot}, which is not the mission's owner or a bot it was relayed to"
    tk = m.get("ticket", m["id"])
    if m["state"] in ("blocked", "paused"):
        return tk, f"mission is {m['state']}"
    kind = _rd_kind(m)
    held, hold_why = rd_has_hold(m, text, kind)
    if held:
        return tk, hold_why
    ok, why = rd_confirm(m, text, ledger=ledger, github_verifier=github_verifier)
    if not ok:
        return tk, why
    mode, tickets = auto_settings()
    if mode == "on" and (not tickets or str(tk).upper() in tickets):
        return tk, "safety check is on"
    if not dry:
        _rd_close(ledger, m, ts, text, why)
    return tk, "would close: " + why


def reevaluate_stored(ledger, cur, dry=True, github_verifier=None, apply_explicit_finalized=False):
    """Explicit one-time re-evaluation helper (NEVER called automatically by update()).
    Replays stored outbound bot reports & CoS replies since trackingStartedAt against open missions."""
    names = agent_names()
    start_ms = ms_of(ledger["trackingStartedAt"])
    rows = cur.execute(
        """
        SELECT agent_id, entry_id, role, timestamp_ms, body, in_main_chat, seq
        FROM messages
        WHERE timestamp_ms >= ? AND role = 'assistant'
        ORDER BY timestamp_ms, seq
        """,
        (start_ms,),
    ).fetchall()
    per_ticket = {}
    for aid, eid, role, ts, body, mc, seq in rows:
        text = re.sub(r"\s+", " ", body or "").strip()
        tk, why = reported_done(ledger, names, aid, eid, ts, text, dry=dry, github_verifier=github_verifier)
        if tk:
            prev = per_ticket.get(tk)
            if prev is None or why.startswith("would close:"):
                per_ticket[tk] = {"at": iso(ts), "entry": eid, "bot": names.get(aid, aid[:8]), "result": why}
    if apply_explicit_finalized:
        for m in ledger["missions"]:
            if m["state"] in OPEN_STATES and m["state"] not in ("blocked", "paused"):
                if (m.get("evidence") or {}).get("fidFinalized"):
                    tk = m.get("ticket", m["id"])
                    why = "would close: explicit Fid typed finalize already recorded (working-mark gate removed)"
                    if tk not in per_ticket or not per_ticket[tk]["result"].startswith("would close:"):
                        per_ticket[tk] = {"at": m["evidence"]["fidFinalized"].get("at", ""), "entry": "fidFinalized", "bot": "Fid", "result": why}
                    if not dry:
                        _rd_close(ledger, m, int(datetime.now(CT).timestamp() * 1000), "explicit Fid finalize", "explicit Fid finalize")
    return per_ticket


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


# Item 3 (Nightly Audit Engineer suggestion, copy only, Dec 24 2026): a "finalize M-n" does not
# complete or count a mission whose stored report says the requested result was not delivered
# (for example "was not published"). The mission keeps its state and is logged for review.
ND_NOT_DELIVERED = re.compile(
    r"\b(?:was|were|is|are) not (?:yet )?published\b|\bnot published\b|\bpublishing is still blocked\b|"
    r"\bno public repo(?:sitory)? url\b|\b(?:did not|didn['’]t) deliver\b|\bnot delivered\b|"
    r"\bwas not delivered\b", re.I)
ND_PUBLISH_REQ = re.compile(r"\bpublish|\bgithub repo|\bpublic repo", re.I)


def nd_report_not_delivered(m):
    req = (m.get("title") or "") + " " + ((m.get("source") or {}).get("text") or "")
    if not ND_PUBLISH_REQ.search(req):
        return None
    ev = m.get("evidence") or {}
    for k in ("botReport", "working"):
        t = (ev.get(k) or {}).get("text") or ""
        hit = ND_NOT_DELIVERED.search(t)
        if hit:
            return f"{k} says '{hit.group(0)}'"
    return None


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
    nd = nd_report_not_delivered(m)
    if nd:
        m["evidence"]["fidFinalized"] = {"at": iso(ts), "text": text[:160], "ticket": t, "by": where,
                                         "notCounted": nd}
        log(ledger, ts, f"{t} finalized by Fid but not completed or counted: {nd}")
        return
    m["evidence"]["fidFinalized"] = {"at": iso(ts), "text": text[:160], "ticket": t, "by": where}
    if m["state"] in ("blocked", "paused"):
        log(ledger, ts, f"{t} finalized by Fid but mission is {m['state']}")
        return
    # Explicit human finalize (e.g. "finalize M-13") completes a non-blocked, non-paused mission
    # without getting stuck on a missing heuristic working mark.
    if not m["evidence"].get("working"):
        m["evidence"]["working"] = {"at": iso(ts), "text": text[:160], "by": "explicit Fid finalize"}
    try_complete(ledger, m, ts)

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
