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
import copy
import json
import os
import re

# ---- Local bot configuration (public copy) ----
# Bot agent ids and machine-specific paths are not stored in this file. They are read from
# bots.config.json next to this script (gitignored), or from the file named by BOTS_CONFIG.
# If bots.config.json is missing, bots.config.example.json is read; its REPLACE_WITH_...
# placeholders count as "not set", so no bot ids are loaded until you fill in your own copy.
HERE = os.path.dirname(os.path.abspath(__file__))


def _load_bots_config():
    candidates = [os.environ.get("BOTS_CONFIG"), os.path.join(HERE, "bots.config.json"),
                  os.path.join(HERE, "bots.config.example.json")]
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data["_loadedFrom"] = path
                    return data
            except (OSError, ValueError):
                pass
    return {}


def _cfg_value(cfg, key, env=None):
    if env and os.environ.get(env):
        return os.environ[env]
    v = cfg.get(key)
    if not isinstance(v, str) or not v.strip() or v.strip().startswith("REPLACE_"):
        return ""
    return v.strip()


def _cfg_bots(cfg, key):
    out = []
    for b in cfg.get(key) or []:
        if not isinstance(b, dict):
            continue
        aid, name = str(b.get("agentId") or "").strip(), str(b.get("name") or "").strip()
        if not aid or aid.startswith("REPLACE_") or not name:
            continue
        out.append((str(b.get("key") or "").strip(), name, aid))
    return out


BOTS_CONFIG = _load_bots_config()
PANEL_DIR = _cfg_value(BOTS_CONFIG, "panelDir", "STATUS_PANEL_DIR") or HERE
from datetime import datetime, timezone, timedelta

CT = timezone(timedelta(hours=-6))
LEDGER = os.environ.get("MISSIONS_LEDGER", os.path.join(PANEL_DIR, "missions.json"))
HANDOFFS = os.environ.get("MISSIONS_HANDOFFS", os.path.join(PANEL_DIR, "missions-handoffs.txt"))
OVERRIDES = os.environ.get("MISSIONS_OVERRIDES", os.path.join(PANEL_DIR, "missions-overrides.txt"))
AGENTS_DIR = _cfg_value(BOTS_CONFIG, "agentsDir", "STATUS_AGENTS_DIR")
PROFILE_AGENTS_DIR = _cfg_value(BOTS_CONFIG, "profileAgentsDir", "STATUS_PROFILE_AGENTS_DIR")

_STREAM = _cfg_bots(BOTS_CONFIG, "streamBots")
STREAM_BOTS = {aid: name for _, name, aid in _STREAM}
SHORT = {name: key for key, name, _ in _STREAM if key}


def _profile_path(name):
    for _, n, aid in _STREAM:
        if n == name and PROFILE_AGENTS_DIR:
            return os.path.join(PROFILE_AGENTS_DIR, aid, "profile.json")
    return ""
_DEFAULT_PERSONAL_KEYWORDS = ("personal", "private", "medical", "billing", "appointment")


def _build_personal_regex(cfg):
    raw = cfg.get("personalKeywords") if isinstance(cfg, dict) else None
    words = [str(w).strip() for w in raw if isinstance(w, str) and w.strip()] if isinstance(raw, list) else []
    if not words:
        words = list(_DEFAULT_PERSONAL_KEYWORDS)
    return re.compile("|".join(re.escape(w) for w in words), re.I)


PERSONAL = _build_personal_regex(BOTS_CONFIG)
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


def clear_stale_on_complete(m):
    """A completed mission is no longer stale: drop a leftover stale flag and its note."""
    if m.get("state") != "completed":
        return
    if m.get("stale"):
        m["stale"] = False
    m.pop("staleNote", None)


def try_complete(ledger, m, ts):
    ev = m["evidence"]
    if m["state"] == "completed" or m["state"] == "dropped":
        return
    if ev.get("fidFinalized") and ev.get("working"):
        m["state"] = "completed"
        clear_stale_on_complete(m)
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


CARRIED = os.environ.get("MISSIONS_CARRIED", os.path.join(PANEL_DIR, "missions-carried.json"))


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



# Fix 1B (draft only, trilateral review Dec 24 2026 4:00 PM CT): short conversational/approval
# replies and bare handoff/routing instructions from Fid never open a new mission.
CN_LEAD = re.compile(
    r"^(?:(?:yes|yeah|yep|ok|okay|alright|all right|sure|well|so|and|right)[,!.]?\s+)+", re.I)
CN_ACK_ONLY = re.compile(
    r"^(?:sounds? good|perfect|looks good|looks great|awesome|great|nice|cool|thanks|thank you|good|fine|"
    r"love it|got it|understood|agreed|that works|works for me|good to go|ship it|no,? it is verified|"
    r"it is verified|it['\u2019]s verified|verified|correct|exactly)"
    r"(?:[,!.\s]+(?:sounds? good|perfect|looks good|awesome|great|thanks|thank you|that works|good to go|ship it))*[\s.!]*$",
    re.I)
CN_ACK_START = re.compile(
    r"^(?:sounds? good|perfect|looks good|looks great|awesome|great|nice|cool|thanks|thank you|love it)\b", re.I)
CN_CONFIRM_SHIP = re.compile(
    r"\b(?:we|you|i)\s+(?:can|could|should|will)\s+(?:go ahead and\s+)?(?:ship|install|apply|publish|push|do)\s+(?:this|that|it)\b"
    r"|\b(?:go ahead and\s+)?(?:ship|install|apply)\s+(?:this|that|it)\b", re.I)
CN_HANDOFF = re.compile(
    r"^(?:go ahead and\s+)?(?:send|pass|hand|forward|route|kick)\s+(?:it|this|that|these|them)\s+"
    r"(?:over\s+|along\s+|on\s+)?to\b",
    re.I)
CN_VERIFY_REPLY = re.compile(r"^(?:no|yes)[,!.]?\s+(?:it|that|this)(?:\s+is|['\u2019]s)\s+(?:verified|fine|correct|good|right)\b", re.I)

# Problem B (copy-only draft, Dec 24 2026 5:10 PM CT): a go-ahead/continuation reply whose every
# word is a lead-in, a continuation verb, a pronoun, or filler ("Yeah, go ahead and continue.",
# "Yes go ahead and start that process.", "Okay, let's try one of them right now and just go ahead
# and start testing both.") names no deliverable, object, or target, so it never opens a mission.
# Any concrete word (post, panel, fixes, draft, Deepkeep, a file name, ...) keeps the message a real ask.
CN_GOAHEAD_CUE = re.compile(
    r"\b(?:go ahead|continue|proceed|carry on|keep going|move forward|let'?s|start|try|"
    r"do (?:it|that|this|them|both))\b", re.I)
CN_GOAHEAD_FILLER = frozenset("""
    yes yeah yep ok okay alright sure well so and right just please now then also too actually i guess
    go ahead continue proceeding proceed carry carrying on keep going move moving forward along
    start starting started begin try trying tried do doing lets let us
    it that this these them those one ones both either process thing things stuff
    the a an of to with from there here again all everything testing test tests
""".split())


# Problem D (copy-only draft, Dec 24 2026 8:55 PM CT): a short casual chat answer that starts with
# yes/yeah/yep/ok/okay but asks for no work ("yeah just keep it for now", "yeah QR code") never
# opens a mission. Two narrow shapes, both requiring the yes-lead and a non-empty remainder:
#   (a) a status-quo / no-change reply that is the WHOLE remainder ("just keep it for now",
#       "leave it as is", "never mind", "later", ...); any follow-up clause keeps it a real ask;
#   (b) a tiny verbless choice/label answer (<= 4 words) with no action verb and no ticket id,
#       file name, hash, or URL ("QR code", "option 1", "the first one", "dark mode").
# Bare "yes"/"okay"/"yeah" (no remainder) are left exactly as before, so relayed bare-"yes"
# approvals (M-49) are untouched.
CN_YES_LEAD = re.compile(r"^(?:yes|yeah|yep|ok|okay)\b", re.I)
CN_STATUS_QUO = re.compile(
    r"^(?:(?:just|please)\s+)?(?:"
    r"(?:keep|leave)\s+(?:it|this|that|them|things|everything)"
    r"(?:\s+(?:as\s+is|as\s+it\s+is|like\s+that|like\s+this|the\s+same|alone|for\s+now|for\s+later))?"
    r"|skip\s+(?:it|this|that)(?:\s+for\s+now)?"
    r"|hold\s+off(?:\s+on\s+(?:it|this|that))?(?:\s+for\s+now)?"
    r"|never\s*mind(?:\s+(?:it|that))?"
    r"|forget\s+(?:it|that)"
    r"|not\s+(?:right\s+now|now|yet)"
    r"|maybe\s+later|later"
    r")(?:\s+for\s+now)?[\s.!]*$",
    re.I)
CN_ACTION_VERB = frozenset("""
    install installs reinstall ship ships post posts push pushes build builds create creates make makes
    fix fixes add adds remove removes delete deletes update updates sync syncs apply applies approve approves
    close closes finalize finalizes rename renames draft drafts send sends run runs check checks audit audits
    set sets open opens start starts stop stops pause pauses resume resumes move moves merge merges
    publish publishes schedule schedules deploy deploys backup restore clean cleans implement implements
    test tests playtest playtests verify verifies refactor split export enable enables disable disables
    connect login sign have has keep leave skip hold change changes use uses put puts try tries go do does
    show shows hide hides include includes assign assigns save saves simulate widen widens write writes
    review reviews pick picks choose chooses select selects replace replaces revert redo retry rerun
    reload refresh restart launch upload download record stream clip edit trim crop generate design plan
    prepare setup switch toggle turn give gives get gets take takes bring find finds look looks see
    continue proceed carry begin cancel cancels undo mark marks flag tag pin unpin mute unmute ban kick
    reply respond answer tell ask notify remind call message dm invite join
""".split())
CN_REFERENCE = re.compile(
    r"\bM-\d+\b|https?://|www\.|\b[\w-]+\.(?:com|gg|tv|io|net|org)\b"
    r"|\b[\w-]+\.(?:py|cs|txt|json|md|html|js|css|png|jpe?g|csv|exe|dll|unity|asset|prefab|ps1|sh|zip)\b"
    r"|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b",
    re.I)


def casual_yes_answer(text):
    """Why a yes-led message is a casual chat answer rather than a work request, or None."""
    t = re.sub(r"\s+", " ", text or "").strip().strip("\"\u201c\u201d")
    if not t or "?" in t or len(t) > 220 or not CN_YES_LEAD.match(t):
        return None
    body = CN_LEAD.sub("", t, count=1).strip()
    if not body or body == t:
        return None  # bare "yes"/"okay": unchanged behavior
    if CN_STATUS_QUO.match(body):
        return "status-quo/no-change reply after yes/okay"
    words = re.findall(r"[a-z0-9']+", body.lower().replace("\u2019", "'"))
    if (0 < len(body.split()) <= 4 and words
            and not any(w in CN_ACTION_VERB for w in words)
            and not CN_REFERENCE.search(body)):
        return "tiny verbless choice/label answer after yes/okay"
    return None


def generic_goahead(text):
    """True when text is only a go-ahead/continuation with no concrete object."""
    t = re.sub(r"\s+", " ", text or "").strip().strip("\"\u201c\u201d")
    if not t or "?" in t or len(t) > 220 or not CN_GOAHEAD_CUE.search(t):
        return False
    words = re.findall(r"[a-z0-9]+", t.lower().replace("\u2019", "'").replace("let's", "lets"))
    return bool(words) and all(w in CN_GOAHEAD_FILLER for w in words)


# Problem G (copy-only draft, Dec 25 2026 2:10 PM CT): bare pronoun-only go-ahead execution replies
# ("Yes, go ahead and launch it.", "Yeah, go ahead and clear it.", "Yes, go ahead and sync them.")
# and generic go-aheads followed only by conversational praise ("Yes, let's go ahead and do that.
# sounds like a great idea.") name no concrete deliverable, object, or target, so they never open a
# new mission. Any concrete noun/target or follow-up instruction keeps the message a real ask.
CN_GOAHEAD_PRONOUN_EXEC = re.compile(
    r"^(?:let['\u2019]?s\s+)?(?:just\s+)?go ahead\s+and\s+"
    r"(?:launch|clear|sync|run|execute|apply|install|ship|push|publish|deploy|close|drop|archive|"
    r"delete|remove|merge|send|post|do|handle|make)\s+"
    r"(?:it|that|this|them|these|those|both)(?:\s+(?:now|please|for me|for now))?[\s.!]*$",
    re.I)
CN_TRAILING_ACK = re.compile(
    r"^(?:that\s+)?(?:sounds?|looks?)\s+(?:like\s+a\s+)?(?:great|good|awesome|nice|solid|smart|cool|perfect|fine)(?:\s+idea|\s+plan|\s+to\s+me)?[\s.!]*$"
    r"|^(?:great|good|awesome|nice|perfect|cool|thanks|thank you|love it|works for me|good to go)[\s.!]*$",
    re.I)


def conversational_noise(text):
    """Why Fid's words are chat noise rather than a new mission, or None."""
    t = re.sub(r"\s+", " ", text or "").strip().strip("\"\u201c\u201d")
    if not t or "?" in t:
        return None
    if CN_VERIFY_REPLY.match(t):
        return "verification/confirmation reply"
    if generic_goahead(t):  # Problem B
        return "generic go-ahead/continuation reply with no concrete object"
    casual = casual_yes_answer(t)  # Problem D
    if casual:
        return casual
    body = CN_LEAD.sub("", t, count=1).strip()
    if CN_GOAHEAD_PRONOUN_EXEC.match(body):  # Problem G
        return "bare pronoun-only go-ahead execution reply with no concrete object"
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", t) if p.strip()]
    if len(parts) >= 2 and all(CN_TRAILING_ACK.match(p) or CN_ACK_ONLY.match(p) for p in parts[1:]):
        lead_body = CN_LEAD.sub("", parts[0], count=1).strip()
        if generic_goahead(parts[0]) or CN_GOAHEAD_PRONOUN_EXEC.match(lead_body):  # Problem G
            return "generic go-ahead reply with trailing conversational praise"
    if CN_HANDOFF.match(body):
        return "bare handoff/routing instruction"
    if CN_ACK_ONLY.match(body):
        return "short conversational/approval reply"
    if CN_ACK_START.match(body):
        first = re.split(r"(?<=[.!?])\s+", body, maxsplit=1)[0]
        rest = body[len(first):]
        if CN_CONFIRM_SHIP.search(rest) or CN_CONFIRM_SHIP.search(first):
            return "approval/confirmation to ship existing work"
    return None


def classify_request(aid, role, mc, eid, body):
    """Return (kind, key, title) for a mission-opening request, else None."""
    text = re.sub(r"\s+", " ", body or "").strip()
    if role != "user" or mc != 1:
        return None
    if text.lower().startswith("completion summary"):
        return None
    # Fid typed directly in this bot's main chat.
    if len(text) <= 220 and TYPED_FID.match(text) and len(norm(text)) >= 4 and "?" not in text and not FID_FINAL.match(text):
        if conversational_noise(text):  # Fix 1B
            return None
        return "fid-typed", norm(text), short_title(text)
    # Request relayed to the bot that does the work, quoting Fid's typed words.
    m = RELAY_TYPED.search(text[:500])
    if m and (GOAL.search(text) or len(text) > 60) and not STATUS_CHECK.match(text):
        quoted = relay_typed_text(m)
        if conversational_noise(quoted):  # Fix 1B
            return None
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
            if mc == 1:
                cos_verified_close(ledger, names, aid, eid, ts, text)

        # Reported-done closing (design, Dec 23 2026 9:02 PM CT approval): a bot's own report
        # to Chief of Staff is stored as an agent-outbound message. Those were skipped before.
        if role == "assistant" and eid.startswith("agent-outbound-"):
            reported_done(ledger, names, aid, eid, ts, text)
            # Draft only, review loop 1:40 PM CT. Not installed.
            # An outbound specialist report can carry a verification line that the
            # delivered copy never gets. Run the hash check for the one ticket that
            # line names. Do not file the outbound message as a report.
            outbound_verify(ledger, names, aid, eid, ts, text)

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
    r"i(?:'m| am) (?:asking|sending|handing)|i(?:'ll| will) (?:ask|send|hand)|"
    # Fix 1A (draft only, Dec 24 2026 4:00 PM CT): short acknowledgements and handoff notices.
    r"on it\b|working on it\b|checking(?: on)? (?:it|now)\b|looking (?:into it|now)\b|"
    r"(?:i(?:'ve| have) |i )?sent (?:it|this|that|the \w+)?\s*(?:over )?to\b|sent to\b|"
    r"(?:i(?:'ve| have) |i )?(?:passed|handed|forwarded|routed) (?:it|this|that)\b|"
    r"(?:sounds good|will do|understood|noted)\b)", re.I)
RR_NUDGE = re.compile(r"\bfid is waiting\b|\bstill waiting on (?:you|fid)\b|\breminder\b|\bnudge\b", re.I)
RR_IN_PROGRESS = re.compile(
    r"\bstill (?:running|working|in progress|going)\b|\bin progress\b|\bnot (?:yet )?(?:started|picked up)\b|"
    r"\bi haven['’]?t (?:added|started|finished)\b|\bis working on\b|\bstarted working\b|\bstatus check\b|\b(?:i(?:'ll| will)|i(?:'m| am)) (?:check|verify|report|post|send)\w*\b.{0,60}\b(?:when|once|after)\b", re.I)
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


# Audit Suggestion #1 (draft only, copy, Dec 24 2026 11:00 PM CT): approval-relay install/dispatch
# instructions and "Backing up ... installing ... now" / "Applying ... now" in-progress lines are
# never stored as a mission's botReport.
RR_APPROVAL_RELAY = re.compile(
    r"^\s*(?:fid (?:gave|has given) (?:his |her |their )?(?:explicit |typed )*(?:approval|typed yes)\b|"
    r"fid approved (?:starting|the|this)\b|"
    r"fid (?:locked in|greenlit|green-lit)\b|"
    r"fid (?:typed|replied|said) (?:in|to) (?:the )?chief of staff(?:'s)? chat\b)", re.I)
RR_RELAY_INSTRUCTION = re.compile(
    r"\breport back (?:one|a|with)\b|\bscope\s*\(|\bdo not\b|\bdon['\u2019]t\b|\bsteps:|\bdeliverables\b", re.I)
RR_DONE_PROOF = re.compile(
    r"\binstalled hashes\b|\binstalled (?:live|and verified)\b|\bis (?:now )?(?:installed|live|applied|done|complete)\b|"
    r"\bcompletion (?:summary|report)\b|\bsha-?256\b|\bbackup:", re.I)
RR_GOAL_PROOF = re.compile(r"\binstalled hashes\b|\bsha-?256\b|\bbackup:", re.I)
RR_IN_PROGRESS_NOW = re.compile(
    r"^\s*(?:backing up\b[^\n]{0,200}?\binstalling\b[^\n]{0,160}?\bnow\b[.!]?\s*$|"
    r"applying\b[^\n]{0,160}?\bnow\b)", re.I)


# "Goal: Back up ..." / "Goal: Install ..." dispatch instructions. A "Goal: Back up ..." completion
# report carries its proof (Backup:, Installed hashes:, SHA-256) and is not excluded.
RR_GOAL_DISPATCH = re.compile(r"^\s*goal:\s*(?:back up|install|apply|deploy|publish)\b", re.I)


def rr_approval_relay(text):
    head = text[:300]
    if not RR_APPROVAL_RELAY.search(head):
        return False
    # An instruction relayed to a worker: carries scope/steps/"report back" and no completion proof up front.
    return bool(RR_RELAY_INSTRUCTION.search(text)) and not RR_DONE_PROOF.search(text[:160])


def rr_excluded_kind(text):
    head = text[:300]
    if rr_approval_relay(text):
        return "approval-relay instruction"
    if RR_IN_PROGRESS_NOW.search(head):
        return "in-progress status line"
    if RR_GOAL_DISPATCH.search(head) and RR_RELAY_INSTRUCTION.search(text) and not RR_GOAL_PROOF.search(text):
        return "dispatch instruction"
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



# Fix 1A (draft only, trilateral review Dec 24 2026 4:00 PM CT).
# A message tied to a mission only by being the newest open mission of the chat's bot
# (open_for_owner fallback) is stored as that mission's botReport only when it is a structured
# report (Completion summary, Goal:/Proof:, Draft only, Review request, Simulation summary) or it
# reads as a completion AND shares meaningful title/subject words with the mission.
# Loose completion words alone ("verified", "is done", "checked") on unrelated chat are not enough.
RR_STRUCTURED = re.compile(
    r"^\s*(?:completion (?:summary|report)|simulation summary|review request|draft only|goal:|proof:|done\b)|"
    r"\bcompletion (?:summary|report)\b|\bdraft only, on a copy\b", re.I)


def rr_structured(text):
    return bool(RR_STRUCTURED.search(text[:300]))


def rr_subject_match(m, text):
    # Title match, also counting the mission's source text words (subject).
    if rr_title_match(m, text):
        return True
    src = ((m.get("source") or {}).get("text") or "")
    sw = {w for w in norm(src[:300]).split() if len(w) > 3 and w not in RR_STOP}
    if not sw:
        return False
    words = set(norm(text[:600]).split())
    hit = len(sw & words)
    return hit >= 2 and hit / len(sw) >= 0.34

# Audit Backstop #1 (draft only, copy, Dec 25 2026 2:00 AM CT): "Draft only" / "Review request,
# draft only" messages, trilateral review sign-offs, and trilateral code-proposal messages are never
# stored as a mission's botReport, even when tied by ask id or ticket, unless the message carries
# real live completion proof or the mission itself asks for a draft/proposal/design deliverable.
RR_DRAFT_ONLY_LEAD = re.compile(
    r"^\s*(?:draft[ -]only\b|review request\b[^.\n]{0,60}?\bdraft[ -]only\b|"
    r"(?:completion summary|done)\b[^\n]{0,80}?\bdraft[ -]only\b)", re.I)
RR_REVIEW_SIGNOFF = re.compile(
    r"^\s*(?:signed off on|sign off on|hold\s*[\u2014\u2013-]\s*needs a rebase)\b", re.I)
RR_TRILATERAL_PROPOSAL = re.compile(
    r"\bagreed trilateral (?:tracker )?fix\b|\bagreed tracker fix ready\b|"
    r"\bagreed trilateral proposal\b|\btrilateral proposal for fid\b", re.I)
RR_DRAFT_MARKER = re.compile(
    r"\bdraft[ -]only\b|\bon (?:a copy|copies)\b|\bnothing (?:live )?(?:was |has been |is )?(?:changed|touched|installed)\b|"
    r"\bnothing (?:installed|live)\b|\bnot(?:hing)? (?:yet )?installed\b|\bwant me to install\b|"
    r"\bwhenever you want to install\b|\bdraft(?:ed)? (?:fix )?on a copy\b|/draft-[\w-]+/", re.I)
RR_NOT_LIVE_DONE = re.compile(
    r"\bnothing (?:was |has been |is )?installed\b|\bnot(?:hing)? (?:yet )?installed\b|\bnothing live\b|"
    r"\bnot (?:yet )?(?:installed|applied|changed) live\b|\bnothing (?:live )?(?:was |has been )?(?:changed|touched)\b|"
    r"\bwill (?:auto-)?(?:close|install)\b|\bwhenever you want to install\b|\bwant me to install\b|"
    r"\bready for fid(?:'s|\u2019s)? (?:single )?typed yes\b", re.I)
RR_LIVE_DONE_PROOF = re.compile(
    r"\binstalled\b[^\n]{0,100}?\blive\b[^\n]{0,40}?\bverified\b|\binstalled live and verified\b|"
    r"\binstalled hashes\b|\bis (?:now )?installed live\b|\binstalled live\b[^\n]{0,60}?\bsha-?256\b", re.I)
RR_DRAFT_DELIVERABLE = re.compile(
    r"\b(?:draft|drafts|proposal|proposals|propose|mockup|mock-up|design|simulate|simulation)\b", re.I)
RR_LIVE_ACTION = re.compile(
    r"^\s*(?:yes[,.]?\s+|yeah[,.]?\s+|ok(?:ay)?[,.]?\s+)?(?:install|apply|post|publish|push|deploy|ship)\b", re.I)


def rr_draft_or_proposal(text):
    """Kind string when the message is a draft-only / review / trilateral proposal without live proof."""
    head = text[:300]
    kind = None
    if RR_DRAFT_ONLY_LEAD.search(head):
        kind = "draft-only message"
    elif RR_REVIEW_SIGNOFF.search(head) and RR_DRAFT_MARKER.search(text):
        kind = "trilateral review sign-off"
    elif RR_TRILATERAL_PROPOSAL.search(head) and RR_DRAFT_MARKER.search(text):
        kind = "trilateral proposal"
    if kind is None:
        return None
    # Real live completion proof keeps the message, but only when it does not also say the change
    # is not installed / nothing live changed (draft hashes and test counts are not proof).
    if RR_LIVE_DONE_PROOF.search(text) and not RR_NOT_LIVE_DONE.search(text):
        return None
    return kind


def rr_draft_deliverable_mission(m):
    """The mission itself asks for a draft/proposal/design/simulation deliverable (not a live install)."""
    title = m.get("title") or ""
    src = ((m.get("source") or {}).get("text") or "")
    if RR_LIVE_ACTION.search(src) or re.match(r"^\s*(?:install|apply|post|publish|push|deploy|ship)\b", title, re.I):
        return False
    return bool(RR_DRAFT_DELIVERABLE.search(title) or RR_DRAFT_DELIVERABLE.search(src[:300]))


def rr_unposted_draft_for_post_mission(m, text):
    # Audit S1: "... draft saved ... Drafts only — nothing posted ..." is not evidence for a mission
    # whose objective is to ship/post (M-102 "Ship the first post").
    if not re.search(r"\bnothing (?:was |got |has been )?posted\b", text[:600], re.I):
        return False
    return bool(re.search(r"\b(?:ship|post)\b", m.get("title") or "", re.I))


def record_report(ledger, names, aid, eid, ts, text, delivered):
    owner_name = names.get(aid, aid[:8])
    asks = {a.lower() for a in ASK.findall(text)}
    target = None
    via_owner_fallback = False
    if asks:
        target = next((m for m in ledger["missions"] if asks & set(m.get("asks", []))), None)
    if target is None and not delivered:
        target = open_for_owner(ledger, owner_name, ts)
        via_owner_fallback = target is not None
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
    # Audit Backstop #1: draft-only / proposal messages are excluded on every match path
    # (ask id, ticket, title, fallback), unless this mission's own deliverable is a draft.
    if rr_draft_or_proposal(text) and not rr_draft_deliverable_mission(target):
        return
    keyed = rr_keyed(target, asks, text)
    if keyed not in ("ask", "ticket") and rr_unposted_draft_for_post_mission(target, text):
        return
    completion = bool(REPORT_START.match(text)) or bool(RR_COMPLETION.search(text[:400]))
    structured = rr_structured(text)
    if via_owner_fallback and keyed not in ("ask", "ticket"):
        # Fix 1A: newest-open-mission fallback needs strong relevance or a structured report.
        relevant = keyed == "title" or rr_subject_match(target, text)
        if structured:
            if not relevant:
                return  # Audit S1: structured report with no subject/title relevance to this mission
        elif not relevant:
            return  # unrelated chat tied only by newest-open-mission fallback
        # relevant by title/subject: keep live behaviour (stored if it reads as a completion or is keyed)
        if keyed is None and relevant:
            keyed = "title"
    if not completion and not structured and keyed is None:
        return
    existing = target["evidence"].get("botReport")
    if existing and keyed not in ("ask", "ticket"):
        # Fix 1A: a message not tied by ask or ticket never overwrites a stored report unless it is
        # a newer structured report that is relevant to this mission.
        relevant = keyed == "title" or rr_subject_match(target, text)
        if not (structured and relevant):
            return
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
RD_REVIEW_DRAFT = re.compile(r"^\s*review request\b|\bdraft only\b|\bplease review\b|\bon a copy\b", re.I)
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
    r"\bis installed\b|\bis created\b|\bnow owns the status panel\b|"
    # Problem A (copy only, Dec 24 2026 4:52 PM CT): completion reports phrase the result as
    # "installed live and verified", "Installed and verified:", or a leading "Completion summary".
    # None of those matched above, so a unique title tie was thrown away and the report was
    # tied to 0 missions. Tying still only selects the mission; holds and the on-disk hash
    # confirmation below are unchanged.
    r"\binstalled(?:\s+live)?\s+and\s+verified\b|^\s*completion summary\b|\binstalled hashes:",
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
    # A review request or a draft is not this mission's completion report.
    # "review only" does not match "Review request", and "draft only" was not a hold.
    if kind != "simulation" and RD_REVIEW_DRAFT.search(text[:300]):
        return True, "report is a review request or a draft, not a completion report"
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


RD_BOX_PROOF = re.compile(r"box-file: (\S+) sha256 ([0-9a-f]{12}) confirmed")


def rd_consumed_box_proofs(ledger, m):
    """(realpath, sha256 prefix) pairs already used to close a different completed mission.

    Read from each completed mission's stored close reason (autoFinalized.verification and the
    history 'why' text), so no ledger migration is needed. The mission being checked is skipped."""
    used = {}
    if not ledger:
        return used
    for other in ledger.get("missions") or []:
        if other is m or other.get("id") == m.get("id") or other.get("state") != "completed":
            continue
        texts = [str(((other.get("evidence") or {}).get("autoFinalized") or {}).get("verification") or "")]
        texts += [str(h.get("why") or "") for h in other.get("history") or [] if isinstance(h, dict)]
        for t in texts:
            for path, pref in RD_BOX_PROOF.findall(t):
                used.setdefault((os.path.realpath(path), pref.lower()), other.get("ticket", other.get("id")))
    return used


def rd_confirm_box_file(m, text, ledger=None):
    """Rule 3A: confirm live SHA-256 of panel.html, mission_tracker.py, write-status.py, or an explicit /workspace path.

    A (path, sha256) pair that already closed a different completed mission cannot close this one."""
    checked = []
    consumed = rd_consumed_box_proofs(ledger, m)
    for h in RD_HASH.finditer(text):
        pre = text[max(0, h.start() - 180): h.start()]
        best = None
        for fname, rx in RD_LABELS:
            for lab in rx.finditer(pre):
                if best is None or lab.start() > best[0]:
                    best = (lab.start(), lab.end(), os.path.join(PANEL_DIR, fname))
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
            pref = h.group(0)[:12].lower()
            prior = consumed.get((real, pref))
            if prior:
                checked.append(f"{path} sha256 {pref} already closed {prior}; one file hash closes one mission")
                continue
            return True, f"box-file: {path} sha256 {pref} confirmed"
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


DEEPKEEP_LIVE = _cfg_value(BOTS_CONFIG, "deepkeepLivePath") or "DeepkeepM1Bootstrap.cs"
DEEPKEEP_NAME = "DeepkeepM1Bootstrap.cs"
# The tracker runs on the box and cannot read WSL directly. This mirror is a copy of the
# live WSL file. It is only trusted while its SHA-256 is the hash being confirmed, and a
# stale mirror cannot confirm a newer live file.
DEEPKEEP_MIRROR = os.environ.get(
    "DEEPKEEP_MIRROR", _cfg_value(BOTS_CONFIG, "deepkeepMirror") or os.path.join(PANEL_DIR, "deepkeep-live", "DeepkeepM1Bootstrap.cs"))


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


GB_PROFILE = _profile_path("Grok Bot")
COS_PROFILE = _profile_path("Chief of Staff")
GATE_V4 = _cfg_value(BOTS_CONFIG, "approvalGateV4")
GATE_SILENCE = _cfg_value(BOTS_CONFIG, "approvalGateSilence")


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
    r"\bput\w*\b[^.]{0,80}\binto\s+the\s+live\s+(?:deepkeep\s+)?script\b|"
    # Problem C (copy only, Dec 24 2026 5:55 PM CT): a live Deepkeep install is often phrased
    # without the word "script" (M-111 "yes install Deepkeep wave2 upgrades 5eacda16 live",
    # M-105 "Install the carry-full HUD hint live in Deepkeep"). This pattern is only consulted
    # by rd_is_deepkeep_script_result(), which already requires rd_is_deepkeep_change() and
    # rejects DEEPKEEP_NOT_SCRIPT_RESULT, and rd_confirm() still needs the report to name
    # DeepkeepM1Bootstrap.cs with a SHA-256 that matches the mirrored live file.
    r"\binstall\w*\b[^.]{0,80}\blive\b|"
    r"\blive\b[^.]{0,40}\binstall\w*\b",
    re.I)
DEEPKEEP_NOT_SCRIPT_RESULT = re.compile(
    r"\bwithout\s+(?:changing|touching|modifying)\s+the\s+live\s+script\b|"
    r"\b(?:create|creating)\s+(?:a\s+)?(?:private\s+|public\s+)?(?:\w+\s+)?repo\b|\bcompile\w*\b|"
    # Problem C negative safety: a Deepkeep request that says NOT to install, or that is
    # copy-only / on a copy, is not a live-script install result.
    r"\b(?:do\s+not|don['’]t|never|not)\s+(?:\w+\s+)?install\w*\b|\bwithout\s+install\w*\b|"
    r"\binstall\w*\s+nothing\b|\bcopy[- ]only\b|\bon\s+a\s+copy\b",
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
        return rd_confirm_box_file(m, text, ledger=ledger)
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


def _rd_close(ledger, m, ts, text, why, matched_line=None):
    ev = m["evidence"]
    ev["autoFinalized"] = {"at": iso(ts), "text": text[:160], "verification": why, "rule": "fulfilled objective"}
    if matched_line:
        # Store the verification line that actually closed the mission, not the message opening.
        line = re.sub(r"\s+", " ", matched_line).strip()
        ev["working"] = {"at": iso(ts), "text": line if len(line) <= 220 else line[:219].rstrip() + "\u2026",
                          "by": "fulfilled-objective check", "matchedVerificationLine": True}
    elif not ev.get("working"):
        ev["working"] = {"at": iso(ts), "text": text[:220], "by": "fulfilled-objective check"}
    m["state"] = "completed"
    clear_stale_on_complete(m)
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
    if outbound and bot == "Chief of Staff" and re.match(r"^(?:fid typed|fid asked|fid said|fid (?:gave|has given)\b[^.]{0,40}\bapproval|stop\b|for the copy-only|this is part of|addition to the)", text, re.I):
        # Problem A: "Fid gave explicit typed approval ... Install <draft> (<sha256>) live" is an
        # instruction to start the work. It names the target hash before anything is installed,
        # so it must never count as the completion report.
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
        if mc == 1 and not (tk and why.startswith("would close:")):
            ctk, cwhy = cos_verified_close(ledger, names, aid, eid, ts, text, dry=dry, allow_backups=True)
            if ctk and cwhy.startswith("would close:"):
                tk, why = ctk, cwhy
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




# ---- Chief of Staff verified-proof auto-close (trilateral draft v2, Dec 24 2026) ----
# Conservative auto-close when Chief of Staff logs verified completion proof in main chat
# (confirmed live X post URL/timeline confirmation, live file SHA-256 hash confirmed on disk
# under /workspace excluding draft/copy/backup paths, or an explicit "verified M-<n>: ..." line).
# Never closes on drafts, previews, guesses, unverified claims, or blocked/paused/stale missions.
COS_VERIFY_SINCE_MS = 1798140000000  # Dec 24 2026 1:20 PM CT
COS_GLOBAL_HOLD = re.compile(
    r"\bdraft only\b|\bon a copy\b|\bnothing live\b|\bnothing is installed\b|"
    r"\bstill untouched\b|\bhasn['’]?t changed\b|\bhas not changed\b|"
    r"\bif this looks good\b|\breply with:|\bwant me to\b|\bready to install\b|"
    r"\breview request\b|\bplease review\b|\bbefore touching\b|\bbefore changing\b|"
    r"\bnot all green\b|\bnobody has played\b|\bwasn['’]?t changed\b.*\bnot installed\b",
    re.I,
)
COS_LEAD_HOLD = re.compile(
    r"\bpreview\b|\bdraft\b|\bstill running\b|\bstill working\b|\bin progress\b|"
    r"\bnot yet\b|\bwaiting on\b|\bsending\b|\bhanded\b|\bi['’]?ve asked\b|"
    r"\bi['’]?ll confirm\b|\bi['’]?ll verify\b|\bi['’]?ll report\b|\bcan['’]?t\b|"
    r"\bcannot\b|\bfailed\b|\bblocked\b|\bno live changes\b|\bnot installed\b|\bnot live\b",
    re.I,
)
COS_LIVE_CONFIRM = re.compile(
    r"\b(?:is|are)\s+(?:now\s+)?(?:installed\s+live|confirmed\s+live|verified\s+live|live|installed)\b|"
    r"\bconfirmed\s+live\b|\bverified\s+M-\d+\s*:",
    re.I,
)
# Problem E (copy-only draft): Chief of Staff's direct-install completion reply starts with the
# active past tense, e.g. "Installed mission_tracker.py (47b22a4b) live and verified:".
# Only a sentence-initial "Installed <target> live" counts. "Installed and verified: ... is now
# live" keeps using the passive rule above, and "with Step 1B installed live" (not sentence-
# initial) is not a confirmation. Negated / future / hypothetical forms are rejected by
# _cos_active_installed_live() and by the existing hold lists.
COS_ACTIVE_INSTALLED_LIVE = re.compile(
    r"(?:^\s*|[.!?]\s+)installed\s+(?!and\b)(?!live\b)(?:(?![.!?]\s).){0,120}?\blive\b",
    re.I,
)
COS_ACTIVE_INSTALL_BLOCK = re.compile(
    r"\b(?:not|never|no|nothing|isn['’]?t|aren['’]?t|wasn['’]?t|won['’]?t|cannot|can['’]?t|"
    r"if|unless|whether|when|once|until|before|after|will|would|could|should|may|might|"
    r"going\s+to|about\s+to|ready\s+to|plan(?:s|ned)?\s+to|to\s+be)\b[^.!?]*$",
    re.I,
)
COS_ACTIVE_INSTALL_MID_BLOCK = re.compile(
    r"\b(?:not|never|nothing|draft|drafts|copy|copies|backup|backups|preview|proposal|"
    r"yet|later|soon|will|would|if|unless|before)\b",
    re.I,
)


def _cos_active_installed_live(lead):
    """True only for a sentence-initial active 'Installed <target> live' completion statement."""
    for mm in COS_ACTIVE_INSTALLED_LIVE.finditer(lead or ""):
        start = mm.start() + (len(mm.group(0)) - len(mm.group(0).lstrip(" .!?")))
        sentence_start = max(lead.rfind(".", 0, start), lead.rfind("!", 0, start), lead.rfind("?", 0, start)) + 1
        if COS_ACTIVE_INSTALL_BLOCK.search(lead[sentence_start:start]):
            continue
        mid = mm.group(0)
        # Only the span between "Installed" and "live" is checked (the match may start at ". ").
        span = mid[mid.lower().index("installed"):]
        if lead[mm.end():mm.end() + 1] == "?":
            continue  # a question ("... installed ... live?") is not a confirmation
        if COS_ACTIVE_INSTALL_MID_BLOCK.search(span):
            continue
        return True
    return False


# Problem E: ticket mentions that are side notes ("missions.json untouched (M-116 and M-117 left
# in place)", "M-116 left untouched") are not the mission being confirmed.
COS_SIDE_NOTE = re.compile(
    r"\b(?:untouched|unchanged|skipped|separate|left\s+(?:in\s+place|untouched|alone|as\s+is|open)|"
    r"not\s+(?:closing|closed|removed|touching|touched|changed)|"
    r"(?:do\s+not|don['’]?t|never)\s+(?:close|remove|touch|change))\b",
    re.I,
)

COS_HASH_CONTEXT = re.compile(
    r"\b(?:i\s+(?:checked|verified)|verified|checked|match(?:es|ing)?|hash(?:es)?|sha-?256)\b",
    re.I,
)
COS_BEFORE_HASH = re.compile(
    r"\b(?:before|backup|backed\s+up|previous|prior|old|unchanged|original|draft|copy)\b",
    re.I,
)
COS_HEX_PREFIX = re.compile(r"\b([0-9a-fA-F]{8,64})(?:…|\.\.\.)?\b")
COS_TICKET_REF = re.compile(r"\b(?:M-|Mission\s+)(\d+)\b", re.I)
COS_LIVE_URL = re.compile(
    r"https?://(?:x\.com|twitter\.com)/[A-Za-z0-9_]+/status/\d+|"
    r"https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:commit/[0-9a-f]{7,40}|pull/\d+)",
    re.I,
)
COS_X_TIMELINE_LIVE = re.compile(
    r"\bconfirmed\s+live\s+on\s+(?:your\s+)?x\s+timeline\b.{0,80}\bwent\s+up\s+at\b",
    re.I,
)
COS_STRUCTURED = re.compile(r"\bverified\s+(M-\d+)\s*:\s*([^\n]{6,200})", re.I)
COS_EXCLUDED_SEG = re.compile(r"review-loop|draft|copy|proposal|backup", re.I)
COS_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "your", "into", "onto",
    "live", "file", "draft", "install", "installed", "revised", "status", "panel",
    "agreed", "apply", "update", "updated", "change", "changes", "mission", "missions",
    "tracker", "copy", "only", "before", "more", "current", "build", "make", "sure",
    "override", "clean", "clear", "over", "send", "ahead",
}


def _cos_title_words(title):
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {w for w in words if len(w) >= 4 and w not in COS_STOPWORDS}


def _cos_path_excluded(real, allow_backups=False):
    if not real.startswith(AUTO_ROOT) or not os.path.isfile(real):
        return True
    rel = real[len(AUTO_ROOT):]
    parts = [seg for seg in rel.split("/") if seg]
    for seg in parts[:-1]:
        if COS_EXCLUDED_SEG.search(seg):
            return True
    base = parts[-1] if parts else ""
    # Problem F: .from-live-* snapshots (e.g. deepkeep-live/DeepkeepM1Bootstrap.cs.from-live-1242)
    # are treated like .before-* backups.
    if ".before-" in base or ".from-live-" in base:
        return not allow_backups
    if COS_EXCLUDED_SEG.search(base):
        return True
    return False


def _cos_find_disk_hash(prefix, opened_ms, extra_paths=(), allow_backups=False):
    """Verify a cited SHA-256 hex prefix against a real live file under /workspace modified >= opened_ms.
    Excludes draft/copy/review-loop/proposal/backup paths; .before-* backups are only allowed during
    explicit historical replay when a live file was later superseded."""
    pref = prefix.lower()
    checked = set()
    candidates = list(extra_paths)
    # Problem F: also scan the Deepkeep box-mirror folder (the only live mirror subdir).
    for panel_dir in (PANEL_DIR, os.path.join(PANEL_DIR, "deepkeep-live")):
        if os.path.isdir(panel_dir) and not os.path.islink(panel_dir):
            try:
                for name in os.listdir(panel_dir):
                    full = os.path.join(panel_dir, name)
                    if os.path.isfile(full) and not os.path.islink(full):
                        candidates.append(full)
            except OSError:
                pass
    # Always check live files before any .before-* backup or .from-live-* snapshot.
    candidates.sort(key=lambda x: (".before-" in os.path.basename(x) or ".from-live-" in os.path.basename(x), x))
    for path in candidates:
        real = os.path.realpath(path)
        if real in checked or _cos_path_excluded(real, allow_backups=allow_backups):
            continue
        checked.add(real)
        try:
            st = os.stat(real)
            changed_ms = int(max(st.st_mtime, st.st_ctime) * 1000)
            if changed_ms < int(opened_ms or 0):
                continue
            got = _sha256(real)
        except OSError:
            continue
        if got.startswith(pref):
            return real, got[:12]
    return None, None


def _cos_iter_live_hexes(snippet):
    """Yield hex prefixes from snippet, skipping ones tied to backup/before/old/draft labels."""
    for mm in COS_HEX_PREFIX.finditer(snippet):
        hx = mm.group(1)
        if hx.isdigit():
            continue
        before = snippet[max(0, mm.start() - 36):mm.start()]
        after = snippet[mm.end():min(len(snippet), mm.end() + 24)]
        if COS_BEFORE_HASH.search(before) or re.match(r"\s*(?:backed\s+up|backup|before|previous|old)\b", after, re.I):
            continue
        yield hx


def _cos_is_backup_hex(snippet, start):
    """True when the nearest label before snippet[start] is a backup/before/previous label."""
    pre = snippet[:start]
    last_backup = max((mm.end() for mm in COS_BEFORE_HASH.finditer(pre)), default=-1)
    last_live = max((mm.end() for mm in re.finditer(r"\blive\b|\binstalled\b", pre, re.I)), default=-1)
    return last_backup > last_live


def _cos_hex_title_match(opens, lead):
    """Match an 8+ char non-numeric live hex prefix in the lead against open mission titles.
    Returns (mission, None) for exactly one match, (None, reason) for ambiguity, (None, None) if none."""
    live = []
    for mm in COS_HEX_PREFIX.finditer(lead):
        hx = mm.group(1).lower()
        if hx.isdigit() or len(hx) < 8:
            continue
        before = lead[max(0, mm.start() - 36):mm.start()]
        after = lead[mm.end():min(len(lead), mm.end() + 24)]
        if COS_BEFORE_HASH.search(before) or re.match(r"\s*(?:backed\s+up|backup|before|previous|old)\b", after, re.I):
            continue
        if _cos_is_backup_hex(lead, mm.start()):
            continue
        live.append(hx)
    if not live:
        return None, None
    hits = []
    for m in opens:
        title = m.get("title") or ""
        if not re.search(r"\binstall", title, re.I):
            continue
        toks = [t.lower() for t in re.findall(r"[0-9a-fA-F]{8,64}", title) if not t.isdigit()]
        if any(t.startswith(h) or h.startswith(t) for t in toks for h in live):
            hits.append(m)
    if len(hits) == 1:
        return hits[0], None
    if len(hits) > 1:
        return None, "ambiguous live-hash title match"
    return None, None


def _cos_side_note_refs(lead):
    """Ticket ids mentioned only as untouched / left-in-place / skipped side notes."""
    side = set()
    for mm in COS_TICKET_REF.finditer(lead):
        tk = f"M-{mm.group(1)}"
        # Inside a parenthetical introduced by a side-note word: "untouched (M-116 and M".
        open_paren = lead.rfind("(", 0, mm.start())
        close_paren = lead.rfind(")", 0, mm.start())
        if open_paren > close_paren and COS_SIDE_NOTE.search(lead[max(0, open_paren - 48):open_paren]):
            side.add(tk)
            continue
        seg_start = max(lead.rfind(".", 0, mm.start()), lead.rfind("!", 0, mm.start()), lead.rfind("?", 0, mm.start())) + 1
        ends = [i for i in (lead.find(".", mm.end()), lead.find("!", mm.end()), lead.find("?", mm.end())) if i != -1]
        seg_end = min(ends) if ends else len(lead)
        before = lead[seg_start:mm.start()]
        after = lead[mm.end():seg_end]
        # "untouched M-116" / "skipped: M-116" right before, or "M-116 left untouched" /
        # "M-116 and M-117 left in place" right after (only tickets/and/commas in between).
        if re.search(COS_SIDE_NOTE.pattern + r"[\s:,]*$", before, re.I):
            side.add(tk)
            continue
        am = COS_SIDE_NOTE.search(after)
        if am and re.fullmatch(r"[\s,]*(?:(?:and|&)?[\s,]*M-\d+[\s,]*)*", after[:am.start()], re.I):
            side.add(tk)
    return side


def _cos_eligible_opens(ledger, ts):
    return [
        m for m in ledger["missions"]
        if m["state"] in OPEN_STATES
        and m["state"] not in ("blocked", "paused")
        and not m.get("stale")
        and int(m.get("openedAtMs") or 0) <= ts
    ]


def _cos_resolve_mission(ledger, lead, ts):
    """Resolve strictly to ONE open, eligible mission from the lead text."""
    opens = _cos_eligible_opens(ledger, ts)
    if not opens:
        return None, "no eligible open missions"
    refs = {f"M-{num}" for num in COS_TICKET_REF.findall(lead)}
    refs -= _cos_side_note_refs(lead)  # Problem E: ignore untouched / left-in-place side notes
    # Problem E: a unique live-hash prefix that appears in exactly one open install mission's
    # title identifies that mission, and takes precedence over side-note ticket mentions
    # (which the 320-char lead cap can truncate to a single ticket, e.g. "(M-116 and M").
    hm, herr = _cos_hex_title_match(opens, lead)
    if herr:
        return None, herr
    if hm is not None:
        if not refs or refs == {str(hm.get("ticket", "")).upper()}:
            return hm, None
        return None, "live-hash title match conflicts with explicit ticket"
    if len(refs) == 1:
        want = next(iter(refs))
        hit = [m for m in opens if str(m.get("ticket", "")).upper() == want]
        if len(hit) == 1:
            return hit[0], None
        return None, f"explicit ticket {want} not open/eligible"
    if len(refs) > 1:
        return None, "lead names multiple tickets"
    lead_words = set(re.findall(r"[a-z0-9]+", lead.lower()))
    scored = []
    for m in opens:
        tw = _cos_title_words(m.get("title") or "")
        if not tw:
            continue
        overlap = tw & lead_words
        if len(overlap) >= 2:
            scored.append((len(overlap), m))
    if not scored:
        return None, "no mission matched lead"
    scored.sort(key=lambda x: x[0], reverse=True)
    if len(scored) >= 2 and scored[0][0] == scored[1][0]:
        return None, "ambiguous mission match in lead"
    return scored[0][1], None


def _cos_verify_structured(m, detail, allow_backups=False):
    um = COS_LIVE_URL.search(detail)
    if um:
        return True, "CoS verified live URL: " + um.group(0)
    paths = [p.rstrip(".,;:)") for p in re.findall(r"/workspace/[^\s,;)]+", detail)]
    for hx in _cos_iter_live_hexes(detail):
        path, got = _cos_find_disk_hash(hx, m.get("openedAtMs"), extra_paths=paths, allow_backups=allow_backups)
        if path:
            return True, f"CoS verified {os.path.basename(path)} sha256 {got} on disk"
    return False, "structured verification line has no confirmed URL or live disk hash"


def _cos_verify_proof(m, lead, allow_backups=False):
    """Return (ok, why) only when concrete verifiable proof is present in the lead."""
    # 1. Live URL in lead only (body URLs only count via explicit structured 'verified M-<n>: <url>')
    um = COS_LIVE_URL.search(lead)
    if um:
        return True, "CoS verified live URL: " + um.group(0)

    # 2. Confirmed live on X timeline in lead (for X-posting missions when search-index stripped Markdown URL)
    title_low = (m.get("title") or "").lower()
    if COS_X_TIMELINE_LIVE.search(lead) and (" on x" in title_low or "x post" in title_low or "tweet" in title_low):
        return True, "CoS confirmed X post live on timeline"

    # 3. SHA-256 hex prefix in lead verified against an actual live file on disk under /workspace
    if COS_HASH_CONTEXT.search(lead):
        paths = [p.rstrip(".,;:)") for p in re.findall(r"/workspace/[^\s,;)]+", lead)]
        for hx in _cos_iter_live_hexes(lead):
            path, got = _cos_find_disk_hash(hx, m.get("openedAtMs"), extra_paths=paths, allow_backups=allow_backups)
            if path:
                return True, f"CoS verified {os.path.basename(path)} sha256 {got} on disk"

    return False, "no verifiable proof artifact confirmed"


# Multi-part CoS close (copy-only draft, Dec 25 2026 10:50 AM CT): a verified opening sentence
# "Installed <target> live and verified (...)" must not be blocked by a hold phrase that sits in a
# LATER sentence about a different task, e.g. t2240s7597 "... on a copy with Grok Bot and dr eggbot"
# (COS_GLOBAL_HOLD "on a copy", whole message) or t2243s7602 "Checking ... video now - I'll report
# back ..." (COS_LEAD_HOLD "I'll report", second sentence of the lead).
# The exception applies only when the FIRST sentence is itself a clean active "Installed ... live"
# statement with "verified", and it never applies when the message retracts or qualifies the live
# install anywhere (rolled back, failed, nothing live changed, on a copy, draft, not installed, ...).
COS_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
COS_OPENING_VERIFIED = re.compile(r"\bverified\b", re.I)
COS_INSTALL_RETRACTION = re.compile(
    r"\b(?:rolled\s+back|rolling\s+back|roll\s*back|rollback|revert(?:s|ed|ing)?|"
    r"undone|undo|restor(?:e|ed|ing)|"
    r"fail(?:s|ed|ing|ure)?|unsuccessful|"
    r"nothing\s+(?:live\s+)?(?:was\s+|is\s+|has\s+been\s+)?(?:changed|installed|applied|touched)|"
    r"nothing\s+(?:was\s+|is\s+|has\s+been\s+)?(?:changed|installed|applied)\s+live|"
    r"no\s+live\s+changes?|"
    r"not\s+(?:actually\s+|really\s+|yet\s+)?(?:installed|live|applied|changed)|"
    r"never\s+(?:installed|applied)|"
    r"isn['\u2019]?t\s+(?:installed|live)|wasn['\u2019]?t\s+(?:installed|live|changed)|"
    r"copy[-\s]only|drafts?|proposal\s+only|"
    r"would\s+(?:have\s+)?(?:install|apply|change)|will\s+(?:install|apply)|"
    r"going\s+to\s+install|about\s+to\s+install|ready\s+to\s+install|"
    r"pending|awaiting|waiting\s+(?:on|for)\s+(?:your|fid)|needs?\s+(?:your|fid)|"
    r"not\s+yet|partial(?:ly)?|incomplete)\b",
    re.I,
)

# "on a copy" / "copies" anywhere still counts as a retraction, EXCEPT in a later sentence that
# plainly starts a different piece of work ("I've also kicked off ... on a copy with Grok Bot").
COS_COPY_MENTION = re.compile(r"\bon\s+(?:a\s+|the\s+)?cop(?:y|ies)\b|\bcopies\b", re.I)
COS_OTHER_TASK_SENTENCE = re.compile(
    r"^\s*(?:i['\u2019]?ve\s+also|i\s+also|also|separately|next[,:]|meanwhile|checking|reviewing|watching)\b",
    re.I,
)
COS_COPY_INSTALL_TIE = re.compile(
    r"\b(?:installed|applied|deployed|copied|saved|written|placed|put|is|are|was|were|stays?|remains?)\b"
    r"[^.!?]{0,60}\bon\s+(?:a\s+|the\s+)?cop(?:y|ies)\b|"
    r"\bonly\b[^.!?]{0,40}\bcop(?:y|ies)\b|\bcop(?:y|ies)\s+only\b",
    re.I,
)


def _cos_copy_retraction(text):
    """True when a copy mention qualifies the install: in the opening sentence, in a sentence that
    is not a separate follow-on task, or tied to the install ('installed ... on a copy', 'is on a
    copy', 'only on a copy')."""
    sents = re.split(COS_SENT_SPLIT, text or "")
    for i, s in enumerate(sents):
        if not COS_COPY_MENTION.search(s):
            continue
        if i == 0 or not COS_OTHER_TASK_SENTENCE.search(s) or COS_COPY_INSTALL_TIE.search(s):
            return True
    return False


def _cos_multipart_install_opening(text):
    """True when the message opens with a clean, verified 'Installed <target> live' sentence and
    nothing in the message retracts or qualifies that live install. Only then may hold phrases in
    later sentences (about other tasks) be ignored."""
    sents = re.split(COS_SENT_SPLIT, text or "")
    if len(sents) < 2:
        return False
    first = sents[0]
    if not _cos_active_installed_live(first) or not COS_OPENING_VERIFIED.search(first):
        return False
    if COS_GLOBAL_HOLD.search(first) or COS_LEAD_HOLD.search(first):
        return False
    if COS_INSTALL_RETRACTION.search(text) or _cos_copy_retraction(text):
        return False
    return True


def _cos_opening_install_retracted(text):
    """A message that opens with a verified 'Installed <target> live' sentence is not a completion
    when the message retracts or qualifies that install anywhere ('rolled back', 'failed',
    'nothing installed', 'reverted', installed on a copy, draft, ...)."""
    sents = re.split(COS_SENT_SPLIT, text or "")
    if not sents:
        return False
    first = sents[0]
    if not _cos_active_installed_live(first) or not COS_OPENING_VERIFIED.search(first):
        return False
    return bool(COS_INSTALL_RETRACTION.search(text) or _cos_copy_retraction(text))


# Problem H (copy-only draft, Dec 25 2026 hourly tracker-leakage review): one Chief of Staff
# completion reply can confirm two live installs at once, e.g. t2285s7724 "Both are installed live
# and verified: ..." which names panel.html (22deefb6) in the lead and mission_tracker.py (db91a38b)
# further down. cos_verified_close() reads only the lead and closes only the one mission the lead
# resolves to (M-138), so the second install mission (M-139) stayed "waiting on Fid" even though its
# live hash is in the same reply and matches the live file. After the lead mission closes, a reply
# that opens "Both are installed live and verified" may also close another open install mission, but
# only when a live (non-backup) hash later in the reply matches that mission's title hash uniquely
# and the tracker confirms that hash on the live file under /workspace.
COS_BOTH_INSTALLED_OPENING = re.compile(
    r"^\s*both\s+(?:\w+\s+){0,2}?(?:are|were)\s+(?:now\s+)?installed\s+live\s+and\s+verified\b",
    re.I,
)


def _cos_title_hexes(m):
    return [t.lower() for t in re.findall(r"[0-9a-fA-F]{8,64}", m.get("title") or "") if not t.isdigit()]


def _cos_both_installed_extra(ledger, names, aid, eid, ts, text, dry=False, allow_backups=False):
    """Problem H: close the other install mission(s) proven later in a 'Both are installed live and verified' reply."""
    if not COS_BOTH_INSTALLED_OPENING.search(text or ""):
        return []
    if _cos_opening_install_retracted(text) or COS_INSTALL_RETRACTION.search(text) or _cos_copy_retraction(text):
        return []
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text[:600])
    lead = " ".join(sents[:2])[:320]
    closed = []
    paths = [pth.rstrip(".,;:)") for pth in re.findall(r"/workspace/[^\s,;)]+", text)]
    for m in list(_cos_eligible_opens(ledger, ts)):
        title = m.get("title") or ""
        if not re.search(r"\binstall", title, re.I):
            continue
        title_hexes = _cos_title_hexes(m)
        if not title_hexes:
            continue
        # Only a hash that the lead did not already use can close a second mission.
        if any(h in lead.lower() for h in title_hexes):
            continue
        proof = None
        for hx in _cos_iter_live_hexes(text):
            hxl = hx.lower()
            if hxl in lead.lower():
                continue
            if _cos_is_backup_hex(text, text.lower().find(hxl)):
                continue
            if not any(t.startswith(hxl) or hxl.startswith(t) for t in title_hexes):
                continue
            # The hash must name exactly one eligible open install mission.
            owners = [o for o in _cos_eligible_opens(ledger, ts)
                      if re.search(r"\binstall", o.get("title") or "", re.I)
                      and any(t.startswith(hxl) or hxl.startswith(t) for t in _cos_title_hexes(o))]
            if len(owners) != 1 or owners[0] is not m:
                continue
            path, got = _cos_find_disk_hash(hx, m.get("openedAtMs"), extra_paths=paths, allow_backups=allow_backups)
            if path:
                proof = f"CoS verified {os.path.basename(path)} sha256 {got} on disk"
                break
        if not proof:
            continue
        mode, safe_tickets = auto_settings()
        tk = m.get("ticket", m["id"])
        if mode == "on" and (not safe_tickets or str(tk).upper() in safe_tickets):
            continue
        if not dry:
            _rd_close(ledger, m, ts, text, proof)
        closed.append(str(tk))
    return closed


def cos_verified_close(ledger, names, aid, eid, ts, text, dry=False, allow_backups=False):
    """Close one open mission when Chief of Staff logs verified completion proof in main chat.
    Problem H: a 'Both are installed live and verified' reply may also close a second install mission."""
    result = _cos_verified_close_one(ledger, names, aid, eid, ts, text, dry=dry, allow_backups=allow_backups)
    tk, why = result
    paired = bool(tk and str(why).startswith("would close:"))
    if not paired and why == "no mission matched lead" and COS_BOTH_INSTALLED_OPENING.search(text or ""):
        # The lead mission may already have been closed by this same reply (a later re-check).
        # Accept that only when a live lead hash matches the title hash of a mission this reply closed.
        sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text[:600])
        lead = " ".join(sents[:2])[:320]
        lead_hexes = [h.lower() for h in _cos_iter_live_hexes(lead)]
        for o in ledger["missions"]:
            if o.get("state") != "completed":
                continue
            af = (o.get("evidence") or {}).get("autoFinalized") or {}
            if re.sub(r"\s+", " ", str(af.get("text") or "")).strip()[:80] != (text or "")[:80]:
                continue
            if any(t.startswith(h) or h.startswith(t) for t in _cos_title_hexes(o) for h in lead_hexes):
                paired = True
                break
    if paired:
        extra = _cos_both_installed_extra(ledger, names, aid, eid, ts, text, dry=dry, allow_backups=allow_backups)
        if extra and tk:
            return tk, why + "; Problem H also closed: " + ", ".join(extra)
        if extra:
            return extra[0], "would close: Problem H second install in a 'Both are installed live and verified' reply"
    return result


def _cos_verified_close_one(ledger, names, aid, eid, ts, text, dry=False, allow_backups=False):
    if ts < COS_VERIFY_SINCE_MS:
        return None, "before COS_VERIFY_SINCE_MS"
    bot = names.get(aid, aid[:8])
    if bot != "Chief of Staff" or eid.startswith("agent-outbound-"):
        return None, "not a Chief of Staff main-chat reply"
    if _cos_opening_install_retracted(text):
        return None, "install retraction or qualification present"
    multipart_install = _cos_multipart_install_opening(text)
    if COS_GLOBAL_HOLD.search(text) and not multipart_install:
        return None, "global hold phrase present"

    # Path A: Explicit structured verification line anywhere in message (e.g. trailing 'verified M-85: ...')
    smatches = list(COS_STRUCTURED.finditer(text))
    if smatches:
        tickets = {sm.group(1).upper() for sm in smatches}
        if len(tickets) == 1:
            want = next(iter(tickets))
            hit = [m for m in _cos_eligible_opens(ledger, ts) if str(m.get("ticket", "")).upper() == want]
            if len(hit) == 1:
                m = hit[0]
                tk = m.get("ticket", m["id"])
                for sm in smatches:
                    ok, why = _cos_verify_structured(m, sm.group(2).strip(), allow_backups=allow_backups)
                    if ok:
                        mode, safe_tickets = auto_settings()
                        if mode == "on" and (not safe_tickets or str(tk).upper() in safe_tickets):
                            return tk, "safety check is on"
                        if not dry:
                            _rd_close(ledger, m, ts, text, why, matched_line=sm.group(0))
                        return tk, "would close: " + why
                return tk, "structured verification line has no confirmed URL or live disk hash"
            return None, f"explicit ticket {want} not open/eligible"
        return None, "structured verification names multiple tickets"

    # Path B: Opening confirmation block (first 2 sentences, capped at 320 chars)
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text[:600])
    lead = " ".join(sents[:2])[:320]
    if COS_LEAD_HOLD.search(lead) and not multipart_install:
        return None, "lead hold phrase present"
    active_install = not COS_LIVE_CONFIRM.search(lead) and _cos_active_installed_live(lead)
    if not COS_LIVE_CONFIRM.search(lead) and not active_install:
        return None, "no live confirmation phrase in lead"
    m, err = _cos_resolve_mission(ledger, lead, ts)
    if m is None:
        return None, err
    tk = m.get("ticket", m["id"])
    if active_install:
        # Problem E: an active "Installed ... live" reply may only close the one open install
        # mission whose title carries the verified live hash. Never a ticket side note.
        hm, _herr = _cos_hex_title_match(_cos_eligible_opens(ledger, ts), lead)
        if hm is not m:
            return None, "active installed-live reply without a unique live-hash title match"
        title_hexes = [t.lower() for t in re.findall(r"[0-9a-fA-F]{8,64}", m.get("title") or "") if not t.isdigit()]
        paths = [pth.rstrip(".,;:)") for pth in re.findall(r"/workspace/[^\s,;)]+", lead)]
        proof = None
        if COS_HASH_CONTEXT.search(lead):
            for hx in _cos_iter_live_hexes(lead):
                if _cos_is_backup_hex(lead, lead.find(hx)):
                    continue
                if not any(t.startswith(hx.lower()) or hx.lower().startswith(t) for t in title_hexes):
                    continue
                path, got = _cos_find_disk_hash(hx, m.get("openedAtMs"), extra_paths=paths, allow_backups=allow_backups)
                if path:
                    proof = f"CoS verified {os.path.basename(path)} sha256 {got} on disk"
                    break
        if not proof:
            return tk, "no verifiable proof artifact confirmed"
        ok, why = True, proof
    else:
        ok, why = _cos_verify_proof(m, lead, allow_backups=allow_backups)
    if not ok:
        return tk, why
    mode, safe_tickets = auto_settings()
    if mode == "on" and (not safe_tickets or str(tk).upper() in safe_tickets):
        return tk, "safety check is on"
    if not dry:
        _rd_close(ledger, m, ts, text, why)
    return tk, "would close: " + why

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
AUTO_CONFIG = os.environ.get("MISSIONS_AUTOFINALIZE", os.path.join(PANEL_DIR, "missions-autofinalize.json"))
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



def _outbound_line_is_quoted(text):
    """True when a verification line sits inside quotes."""
    for mm in AUTO_VERIFY.finditer(text):
        before = text[:mm.start()]
        after = text[mm.end():]
        for q in ('"', "'", "“", "‘", "`"):
            if before.count(q) % 2 == 1 and q in after:
                return True
        if before.rstrip().endswith(("\"", "“", "'")):
            return True
    return False



def _outbound_asked_to_do(target, bot):
    """True only when the request asks this bot to do the work. A bot named only as the subject stays out."""
    text = ((target.get("source") or {}).get("text") or "") + " " + (target.get("title") or "")
    name = re.escape(bot)
    patterns = (
        rf"\bhave\s+{name}\b",
        rf"\bask\s+{name}\b",
        rf"\bassign\b.{{0,80}}\bto\s+{name}\b",
        rf"\b{name}\s+to\s+(?:do|compile|install|report|keep|review|start|push|sync)\b",
    )
    return any(re.search(p, text, re.I) for p in patterns)


def _outbound_sender_allowed(target, bot):
    """Owner, the bot the mission was relayed to, or a bot the request asks to do the work."""
    if bot == target.get("owner"):
        return True
    for r in target.get("relays") or []:
        if bot and bot == r.get("to") and bot != "Chief of Staff":
            return True
    if target.get("owner") == "Chief of Staff" and bot and bot != "Chief of Staff":
        return _outbound_asked_to_do(target, bot)
    return False


def outbound_verify(ledger, names, aid, eid, ts, text):
    """Draft: hash-check an outbound report only when it is the owner's own completion report."""
    bot = names.get(aid, aid[:8])
    if bot == "Chief of Staff" and re.match(r"^(?:fid typed|fid asked|fid said|stop\b|for the copy-only|this is part of|addition to the)", text, re.I):
        return
    # A review, status note, or relay is not the specialist's own completion report.
    if re.match(r"^\s*(?:review only|review\b|status\b|relay\b|quoted\b|for your information)", text, re.I):
        return
    if not re.match(r"^\s*completion summary\b", text, re.I):
        return
    if _outbound_line_is_quoted(text):
        return
    lines = AUTO_VERIFY.findall(text)
    tickets = {tk.upper() for tk, h, path in lines}
    if len(tickets) != 1:
        return
    want = next(iter(tickets))
    target = next((m for m in ledger["missions"] if str(m.get("ticket", "")).upper() == want), None)
    if target is None or target["state"] not in OPEN_STATES:
        return
    if target.get("stale") or target["state"] in ("blocked", "paused"):
        return
    if not _outbound_sender_allowed(target, bot):
        return
    auto_finalize(ledger, target, ts, text)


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
    clear_stale_on_complete(m)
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
        "allTimeCompleted": sum(1 for c in ledger["counted"] if (m := by_id.get(c["id"])) and m["state"] == "completed" and m["showOnPanel"]),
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


# ---- Audit Backstop #2 (copy-only draft, Dec 25 2026 2:35 AM CT): one-time re-check of stored confirmations ----
# update() only reads messages newer than lastProcessedMs, so a confirmation that was already processed
# before a close-check fix was installed is never looked at again (M-123 stayed "waiting on Fid" after
# Problem F). recheck_confirmations() replays stored Chief of Staff main-chat replies through the SAME
# cos_verified_close() call update() makes (allow_backups=False), for currently open missions only.
# It is reachable only through the explicit CLI verb below, is a dry run unless --apply is given, and is
# never called by update() or write-status.py. It deliberately does not use reevaluate_stored(), which
# also runs reported_done() and passes allow_backups=True (that would close M-121 on a .before-* backup).
RC_LIVE_LEDGER = os.path.join(PANEL_DIR, "missions.json")
RC_DEFAULT_INDEX = _cfg_value(BOTS_CONFIG, "searchIndex", "STATUS_SEARCH_INDEX")


def _rc_norm_ticket(t):
    t = str(t or "").strip().upper()
    if re.fullmatch(r"\d+", t):
        t = "M-" + t
    return t


def recheck_confirmations(ledger, cur, tickets=None, apply=False):
    """Re-check stored CoS confirmations against open missions. Mutates ledger only when apply=True;
    never writes a file itself. Returns a report dict."""
    names = agent_names()
    start_ms = ms_of(ledger["trackingStartedAt"])
    by_ticket = {}
    for m in ledger["missions"]:
        by_ticket.setdefault(str(m.get("ticket", "")).upper(), []).append(m)
    scope = None
    skipped = []
    if tickets:
        scope = set()
        for t in tickets:
            t = _rc_norm_ticket(t)
            hits = by_ticket.get(t, [])
            if len(hits) != 1:
                skipped.append({"ticket": t, "why": "no such ticket" if not hits else "ticket is not unique"})
            elif hits[0]["state"] not in OPEN_STATES:
                skipped.append({"ticket": t, "why": f"already {hits[0]['state']}; never reopened or changed"})
            elif hits[0]["state"] in ("blocked", "paused") or hits[0].get("stale"):
                skipped.append({"ticket": t, "why": f"mission is {hits[0]['state'] if hits[0]['state'] in ('blocked', 'paused') else 'flagged stale'}; left for review"})
            else:
                scope.add(t)
    rows = cur.execute(
        """
        SELECT agent_id, entry_id, role, timestamp_ms, body, in_main_chat, seq
        FROM messages
        WHERE timestamp_ms >= ? AND role = 'assistant' AND in_main_chat = 1
        ORDER BY timestamp_ms, seq
        """,
        (start_ms,),
    ).fetchall()
    found = {}
    for aid, eid, role, ts, body, mc, seq in rows:
        if mc != 1 or eid.startswith("agent-outbound-") or names.get(aid, aid[:8]) != "Chief of Staff":
            continue
        text = re.sub(r"\s+", " ", body or "").strip()
        tk, why = cos_verified_close(ledger, names, aid, eid, ts, text, dry=True)
        if not (tk and str(why).startswith("would close:")):
            continue
        tk = str(tk).upper()
        if scope is not None and tk not in scope:
            continue
        if tk in found:
            continue  # earliest stored confirmation wins
        m = by_ticket[tk][0]
        if m["state"] not in OPEN_STATES or m["state"] in ("blocked", "paused") or m.get("stale"):
            continue
        found[tk] = {"ticket": tk, "id": m["id"], "title": m.get("title", ""), "state": m["state"],
                     "entry": eid, "at": iso(ts), "ts": ts, "reason": why[len("would close:"):].strip()}
        if apply:
            before_report = copy.deepcopy((m.get("evidence") or {}).get("botReport"))
            tk2, why2 = cos_verified_close(ledger, names, aid, eid, ts, text, dry=False)
            if not (str(tk2).upper() == tk and str(why2).startswith("would close:") and m["state"] == "completed"):
                raise RuntimeError(f"re-check apply mismatch for {tk}: {tk2!r} {why2!r}")
            # Backstop #1: never let the re-check change the stored botReport.
            if (m.get("evidence") or {}).get("botReport") != before_report:
                m["evidence"]["botReport"] = before_report
            found[tk]["applied"] = True
    return {"mode": "apply" if apply else "dry-run", "candidates": [found[k] for k in sorted(found, key=lambda x: int(re.sub(r"\D", "", x) or 0))],
            "skipped": skipped, "scope": sorted(scope) if scope is not None else None}


def _rc_main(argv):
    import argparse
    import sqlite3
    p = argparse.ArgumentParser(prog="mission_tracker.py recheck-confirmations",
                                description="One-time re-check of stored Chief of Staff confirmations for open missions. Dry run unless --apply.")
    p.add_argument("--apply", action="store_true", help="write the closures to the ledger named by --ledger (needs Fid's explicit approval)")
    p.add_argument("--ticket", action="append", default=[], help="limit to ticket(s); repeat or comma-separate, e.g. --ticket M-123")
    p.add_argument("--ledger", default=None, help="ledger path (default: MISSIONS_LEDGER or live missions.json, read-only in dry run)")
    p.add_argument("--index", default=None, help="search index path (default: MISSIONS_INDEX or searchIndex in bots.config.json), opened read-only")
    p.add_argument("--allow-live", action="store_true", help="required together with --apply when --ledger is the live missions.json")
    a = p.parse_args(argv)
    global LEDGER
    ledger_path = os.path.abspath(a.ledger or LEDGER)
    index_path = a.index or os.environ.get("MISSIONS_INDEX") or RC_DEFAULT_INDEX
    if a.apply and not a.ledger:
        print("refused: --apply requires an explicit --ledger path; nothing written")
        return 2
    if a.apply and os.path.realpath(ledger_path) == os.path.realpath(RC_LIVE_LEDGER) and not a.allow_live:
        print("refused: --apply on the live missions.json also requires --allow-live (only after Fid's explicit typed yes); nothing written")
        return 2
    if not os.path.isfile(ledger_path):
        print(f"refused: ledger not found: {ledger_path}")
        return 2
    tickets = [t for chunk in a.ticket for t in chunk.split(",") if t.strip()]
    with open(ledger_path, encoding="utf-8") as f:
        ledger = json.load(f)
    keep = {k: copy.deepcopy(ledger.get(k)) for k in ("lastProcessedMs", "nextTicket", "seenEntries", "overridesApplied", "trackingStartedAt")}
    con = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
    try:
        rep = recheck_confirmations(ledger, con, tickets=tickets or None, apply=a.apply)
    finally:
        con.close()
    for k, v in keep.items():
        if ledger.get(k) != v:
            print(f"refused: re-check would change {k}; nothing written")
            return 3
    print(f"recheck-confirmations: {rep['mode']}")
    print(f"ledger: {ledger_path}")
    print("scope: " + ((", ".join(rep["scope"]) or "none eligible") if rep["scope"] is not None else "all open missions"))
    for s in rep["skipped"]:
        print(f"skipped {s['ticket']}: {s['why']}")
    for c in rep["candidates"]:
        verb = "closed" if c.get("applied") else "would close"
        print(f"{verb} {c['ticket']} | was {c['state']} | {c['entry']} | {c['at']} | {c['reason']} | {c['title']}")
    print(f"{'closed' if a.apply else 'would close'}: {len(rep['candidates'])}")
    if a.apply and rep["candidates"]:
        LEDGER = ledger_path
        save_ledger(ledger)
        print(f"written: {ledger_path}")
    elif a.apply:
        print("nothing to close; ledger not written")
    else:
        print("dry run: nothing written")
    return 0


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "recheck-confirmations":
        sys.exit(_rc_main(sys.argv[2:]))
    print("usage: mission_tracker.py recheck-confirmations [--apply --ledger PATH [--allow-live]] [--ticket M-123] [--index PATH]")
    sys.exit(2)
