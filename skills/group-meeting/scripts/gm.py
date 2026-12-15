#!/usr/bin/env python3
"""gm - short, goal-driven group meetings between Claude Code sessions on one machine.

Layout under $GM_HOME (default ~/.claude/group-meetings):

    .lock                      one flock serialising every write
    sessions/<key>.json        which meeting a session is in (one at a time)
    <meeting>/meta.json        goal, chair, round, status, deadline, proposal, outcomes
    <meeting>/log.jsonl        append-only message log (all rounds)
    <meeting>/members/<n>.json participant state (session, pid, cursor, active)

Rules the CLI enforces:
  * every meeting has a goal, a time box and a message budget per round;
  * a session is in at most one meeting at a time;
  * a meeting ends as resolved (goal reached or consensus), needs-human,
    expired (time or budget used up) or cancelled (everyone left). Any ending
    frees every participant. needs-human / expired / cancelled meetings can be
    restarted as a new round that carries the earlier outcome and the human's input.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("GM_HOME", Path.home() / ".claude" / "group-meetings"))
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_MINUTES = 15
DEFAULT_MAX_MESSAGES = 30
OPEN = "open"
RESTARTABLE = ("needs-human", "expired", "cancelled")


class GMError(Exception):
    pass


# ---------------------------------------------------------------- basics

def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def check_name(kind: str, value: str) -> str:
    if not value or not NAME_RE.match(value):
        raise GMError(f"invalid {kind} {value!r}: use 1-64 chars of letters, digits, '.', '_' or '-'")
    return value


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return default


def write_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, p)


@contextlib.contextmanager
def locked():
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ---------------------------------------------------------------- sessions

def session_pid() -> int | None:
    v = os.environ.get("CLAUDE_PID")
    return int(v) if v and v.isdigit() else None


def session_key(name: str | None) -> str:
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        return check_name("session id", re.sub(r"[^A-Za-z0-9._-]", "_", sid)[:64])
    if not name:
        raise GMError("cannot identify this session: pass --as NAME")
    return "name_" + name


def pid_alive(pid) -> bool:
    if not pid:
        return True  # unknown: assume alive
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reg_path(key: str) -> Path:
    return HOME / "sessions" / f"{key}.json"


def registration(key: str) -> dict | None:
    """The session's current meeting, if it is still really in it."""
    r = read_json(reg_path(key))
    if not r:
        return None
    meta = read_json(HOME / r["meeting"] / "meta.json")
    mem = read_json(HOME / r["meeting"] / "members" / f"{r['name']}.json")
    if not meta or meta.get("status") != OPEN or not mem or not mem.get("active") or mem.get("session") != key:
        return None
    return r


def release(key: str, meeting: str) -> None:
    r = read_json(reg_path(key))
    if r and r.get("meeting") == meeting:
        reg_path(key).unlink(missing_ok=True)


def resolve(a, need_meeting=True) -> tuple[str | None, str | None]:
    """Work out (meeting, name) from args, falling back to this session's registration."""
    meeting = getattr(a, "meeting", None)
    name = getattr(a, "as_", None)
    if not (meeting and name):
        try:
            r = registration(session_key(name))
        except GMError:
            r = None
        if r:
            meeting = meeting or r["meeting"]
            if meeting == r["meeting"]:
                name = name or r["name"]
    if need_meeting and not meeting:
        raise GMError("this session is not in a meeting; give the meeting name (see: gm list)")
    return meeting, name


# ---------------------------------------------------------------- meeting state

def mdir(meeting: str) -> Path:
    return HOME / check_name("meeting name", meeting)


def require_meeting(meeting: str) -> Path:
    d = mdir(meeting)
    if not (d / "meta.json").exists():
        raise GMError(f"no meeting named {meeting!r} (see: gm list)")
    return d


def meta_of(d: Path) -> dict:
    return read_json(d / "meta.json", {})


def member_path(d: Path, name: str) -> Path:
    return d / "members" / f"{check_name('participant name', name)}.json"


def members(d: Path) -> dict[str, dict]:
    return {p.stem: read_json(p, {}) for p in sorted((d / "members").glob("*.json"))}


def active_members(d: Path) -> dict[str, dict]:
    return {n: m for n, m in members(d).items() if m.get("active")}


def read_log(d: Path) -> list[dict]:
    p = d / "log.jsonl"
    if not p.exists():
        return []
    with open(p) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def append(d: Path, sender: str, kind: str, text: str, to: str | None = None) -> dict:
    """Append a message. Caller holds the lock."""
    log = read_log(d)
    msg = {"id": (log[-1]["id"] + 1) if log else 1, "ts": now_iso(), "from": sender, "kind": kind, "text": text}
    if to:
        msg["to"] = to
    with open(d / "log.jsonl", "a") as fh:
        fh.write(json.dumps(msg) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return msg


def said_this_round(d: Path, meta: dict) -> int:
    start = meta.get("round_start_id", 0)
    return sum(1 for m in read_log(d) if m["id"] > start and m["kind"] in ("say", "proposal"))


def time_left(meta: dict) -> float:
    return meta.get("deadline", 0) - time.time()


def close(d: Path, meta: dict, status: str, summary: str, by: str) -> dict:
    """End the current round and free every participant. Caller holds the lock."""
    meta["status"] = status
    outcome = {"round": meta.get("round", 1), "status": status, "summary": summary, "by": by, "at": now_iso()}
    meta["outcome"] = outcome
    meta.setdefault("rounds", []).append(outcome)
    meta["proposal"] = None
    write_json(d / "meta.json", meta)
    label = {
        "resolved": "RESOLVED",
        "needs-human": "NEEDS A HUMAN",
        "expired": "EXPIRED",
        "cancelled": "CANCELLED",
    }[status]
    append(d, by, "end", f"MEETING CLOSED ({label}) — {summary}")
    for n, m in members(d).items():
        if m.get("active"):
            m["active"] = False
            m["left_at"] = now_iso()
            write_json(member_path(d, n), m)
            release(m.get("session", ""), d.name)
    return meta


def refresh(d: Path) -> dict:
    """Apply time-box, liveness and chair rules. Caller holds the lock."""
    meta = meta_of(d)
    if meta.get("status") != OPEN:
        return meta
    for n, m in active_members(d).items():
        if not pid_alive(m.get("pid")):
            m["active"] = False
            m["left_at"] = now_iso()
            write_json(member_path(d, n), m)
            release(m.get("session", ""), d.name)
            append(d, n, "leave", f"{n} dropped out (session ended)")
    active = active_members(d)
    if not active:
        return close(d, meta, "cancelled", "everyone left", "gm")
    if meta.get("chair") not in active:
        meta["chair"] = next(iter(active))
        write_json(d / "meta.json", meta)
        append(d, "gm", "system", f"{meta['chair']} is now the chair")
    if time_left(meta) <= 0:
        return close(d, meta, "expired", f"time box of {meta.get('max_minutes')} min used up without a resolution", "gm")
    gone = [n for n in pending_invitees(d, meta)
            if not pid_alive((read_json(member_path(d, n), {}) or {}).get("pid"))]
    if gone:
        meta["expected"] = [n for n in meta.get("expected", []) if n not in gone]
        write_json(d / "meta.json", meta)
        append(d, "gm", "system", f"no longer waiting for {', '.join(gone)} (session ended)")
        meta = check_consensus(d, meta)
    return meta


def pending_invitees(d: Path, meta: dict) -> list[str]:
    """Invited participants of a restarted round who have not joined, declined or gone away yet."""
    active = active_members(d)
    return [n for n in meta.get("expected", []) if n not in active]


def check_consensus(d: Path, meta: dict) -> dict:
    """A proposal passes when every participant agrees, there are at least two of them,
    and nobody invited to this round is still on their way."""
    prop = meta.get("proposal")
    active = set(active_members(d))
    if prop and len(active) >= 2 and active <= set(prop["agreed"]) and not pending_invitees(d, meta):
        return close(d, meta, "resolved", f"consensus on proposal #{prop['id']}: {prop['text']}", prop["by"])
    return meta


def require_open_member(d: Path, meta: dict, name: str | None) -> dict:
    if meta.get("status") != OPEN:
        raise GMError(f"meeting {d.name!r} is closed ({meta.get('status')})")
    if not name:
        raise GMError("pass --as NAME")
    m = read_json(member_path(d, name))
    if not m or not m.get("active"):
        raise GMError(f"{name!r} is not in meeting {d.name!r}")
    return m


def ensure_free(key: str, meeting: str) -> None:
    r = registration(key)
    if r and r["meeting"] != meeting:
        raise GMError(
            f"this session is already in meeting {r['meeting']!r} as {r['name']!r}. "
            f"A session takes part in one meeting at a time: `gm leave` first."
        )


def enter(d: Path, name: str, key: str, cursor: int, address: str = "") -> None:
    prev = read_json(member_path(d, name), {}) or {}
    if not address and prev.get("session") == key:
        address = prev.get("address", "")
    write_json(member_path(d, name), {
        "joined_at": now_iso(), "cursor": cursor, "active": True,
        "session": key, "pid": session_pid(), "cwd": os.getcwd(),
        "round": meta_of(d).get("round", 1), "address": address,
    })
    write_json(reg_path(key), {"meeting": d.name, "name": name})


# ---------------------------------------------------------------- output

def visible_to(msg: dict, name: str) -> bool:
    to = msg.get("to")
    return to is None or to == name or msg["from"] == name


def fmt(msg: dict) -> str:
    ts = msg["ts"][11:19]
    kind = msg["kind"]
    body = "\n".join("    " + ln for ln in msg["text"].splitlines()) or "    "
    if kind == "say":
        target = f" → {msg['to']} (private)" if msg.get("to") else ""
        return f"[#{msg['id']} {ts}] {msg['from']}{target}:\n{body}"
    if kind == "proposal":
        return f"[#{msg['id']} {ts}] {msg['from']} PROPOSES (answer with `gm agree` or `gm object \"why\"`):\n{body}"
    return f"[#{msg['id']} {ts}] *** {msg['text']}"


def status_line(d: Path) -> str:
    meta = meta_of(d)
    st = meta.get("status")
    head = f"meeting {d.name!r} round {meta.get('round', 1)} [{st}]"
    if st == OPEN:
        left = max(0, int(time_left(meta) // 60))
        budget = meta.get("max_messages", 0) - said_this_round(d, meta)
        who = ", ".join(active_members(d)) or "-"
        head += f" chair={meta.get('chair')} — {left} min / {budget} messages left — participants: {who}"
    return head


def describe(d: Path) -> str:
    meta = meta_of(d)
    lines = [status_line(d), f"goal: {meta.get('goal')}"]
    prop = meta.get("proposal")
    if prop:
        waiting = sorted(set(active_members(d)) - set(prop["agreed"]))
        lines.append(f"open proposal #{prop['id']} by {prop['by']}: {prop['text']}  (waiting on: {', '.join(waiting)})")
    if meta.get("status") == OPEN and pending_invitees(d, meta):
        lines.append(f"waiting for invited participants to rejoin or decline: {', '.join(pending_invitees(d, meta))}")
    if meta.get("status") != OPEN and meta.get("outcome"):
        lines.append(f"outcome: {meta['outcome']['status']} — {meta['outcome']['summary']}")
    return "\n".join(lines)


def unread_for(d: Path, name: str, cursor: int) -> list[dict]:
    return [m for m in read_log(d) if m["id"] > cursor and m["from"] != name and visible_to(m, name)]


def advance(d: Path, name: str, msgs: list[dict]) -> None:
    if not msgs:
        return
    p = member_path(d, name)
    m = read_json(p, {})
    m["cursor"] = max(m.get("cursor", 0), msgs[-1]["id"])
    m["last_seen"] = now_iso()
    write_json(p, m)


def closed_notice(d: Path) -> str:
    meta = meta_of(d)
    out = meta.get("outcome") or {}
    msg = f"*** MEETING OVER ({out.get('status')}): {out.get('summary')}\n*** You are free: do not re-arm `gm wait`. Report the outcome to your user."
    if out.get("status") in RESTARTABLE:
        msg += f"\n*** It can be restarted later with `gm restart {d.name} --note \"<what the human decided>\"`."
    return msg


# ---------------------------------------------------------------- commands

def cmd_create(a):
    name = check_name("participant name", a.as_)
    d = mdir(a.meeting)
    key = session_key(name)
    with locked():
        ensure_free(key, a.meeting)
        if (d / "meta.json").exists():
            st = meta_of(d).get("status")
            hint = f"`gm restart {a.meeting}`" if st in RESTARTABLE else "another name, or `gm delete` it"
            raise GMError(f"meeting {a.meeting!r} already exists ({st}); use {hint}")
        (d / "members").mkdir(parents=True, exist_ok=True)
        meta = {
            "name": a.meeting, "goal": a.goal, "chair": name, "round": 1, "status": OPEN,
            "created_at": now_iso(), "round_started_at": now_iso(),
            "max_minutes": a.minutes, "deadline": time.time() + a.minutes * 60,
            "max_messages": a.max_messages, "proposal": None, "rounds": [],
        }
        write_json(d / "meta.json", meta)
        msg = append(d, name, "system", f"{name} opened the meeting. GOAL: {a.goal}")
        meta["round_start_id"] = msg["id"]
        write_json(d / "meta.json", meta)
        enter(d, name, key, msg["id"], a.address)
    print(describe(d))
    print(f"You are the chair, as {name!r}. Others join with:  /group-meeting join {a.meeting}")


def previous_name(d: Path, key: str) -> str | None:
    """The name this session used in an earlier round of the meeting."""
    for n, m in members(d).items():
        if m.get("session") == key:
            return n
    return None


def cmd_join(a):
    d = require_meeting(a.meeting)
    name = a.as_
    if not name:
        try:
            name = previous_name(d, session_key(None))
        except GMError:
            name = None
        if not name:
            raise GMError("pass --as NAME (this session has not been in this meeting before)")
    name = check_name("participant name", name)
    key = session_key(name)
    with locked():
        meta = refresh(d)
        if meta.get("status") != OPEN:
            raise GMError(f"meeting {a.meeting!r} is closed ({meta.get('status')}). "
                          + ("Restart it with `gm restart`." if meta.get("status") in RESTARTABLE else ""))
        ensure_free(key, a.meeting)
        existing = read_json(member_path(d, name))
        if existing and existing.get("active"):
            if existing.get("session") != key:
                raise GMError(f"the name {name!r} is taken in this meeting; pick another")
            print(describe(d))
            print(f"You are already in this meeting as {name!r}.")
            return
        if existing and existing.get("session") != key and not a.as_:
            raise GMError(f"the name {name!r} belongs to another session; pass --as NAME")
        log = read_log(d)
        enter(d, name, key, log[-1]["id"] if log else 0, a.address)
        append(d, name, "join", f"{name} joined" + (f" — {a.intro}" if a.intro else ""))
    print(describe(d))
    print(f"You are {name!r}. Catch up with `gm history`.")


def cmd_leave(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    with locked():
        meta = refresh(d)
        m = require_open_member(d, meta, name)
        m["active"] = False
        m["left_at"] = now_iso()
        write_json(member_path(d, name), m)
        release(m.get("session", ""), meeting)
        append(d, name, "leave", f"{name} left")
        if meta.get("proposal") and name in meta["proposal"]["agreed"]:
            meta["proposal"]["agreed"].remove(name)
        if name in meta.get("expected", []):
            meta["expected"].remove(name)
        write_json(d / "meta.json", meta)
        meta = refresh(d)  # may hand over the chair or cancel the meeting
        if meta.get("status") == OPEN:
            check_consensus(d, meta)
    print(f"{name} left {meeting!r}. This session is free.")


def post(d: Path, meta: dict, name: str, kind: str, text: str, to: str | None = None) -> dict:
    """Append a spoken message, enforcing the round's message budget. Caller holds the lock."""
    msg = append(d, name, kind, text, to)
    if said_this_round(d, meta) >= meta.get("max_messages", 0) > 0:
        close(d, meta, "expired", f"message budget of {meta['max_messages']} used up without a resolution", "gm")
    return msg


def message_text(a) -> str:
    text = a.text if a.text is not None else ""
    if text == "-" or (not text and not sys.stdin.isatty()):
        text = sys.stdin.read()
    text = text.strip()
    if not text:
        raise GMError("empty message")
    return text


def cmd_say(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    text = message_text(a)
    with locked():
        meta = refresh(d)
        require_open_member(d, meta, name)
        if a.to:
            tm = read_json(member_path(d, a.to))
            if not tm or not tm.get("active"):
                raise GMError(f"{a.to!r} is not in this meeting")
        msg = post(d, meta, name, "say", text, a.to)
    print(f"sent #{msg['id']} to {'only ' + a.to if a.to else 'everyone'}.")
    if meta_of(d).get("status") != OPEN:
        print(closed_notice(d))


def cmd_propose(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    text = message_text(a)
    with locked():
        meta = refresh(d)
        require_open_member(d, meta, name)
        msg = append(d, name, "proposal", text)
        meta["proposal"] = {"id": msg["id"], "by": name, "text": text, "agreed": [name]}
        write_json(d / "meta.json", meta)
        meta = check_consensus(d, meta)
        if meta.get("status") == OPEN and said_this_round(d, meta) >= meta.get("max_messages", 0) > 0:
            close(d, meta, "expired", f"message budget of {meta['max_messages']} used up without a resolution", "gm")
    print(f"proposal #{msg['id']} posted; it passes when every participant (at least two, "
          "including any invited back to this round) runs `gm agree`.")
    if meta_of(d).get("status") != OPEN:
        print(closed_notice(d))


def cmd_agree(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    with locked():
        meta = refresh(d)
        require_open_member(d, meta, name)
        prop = meta.get("proposal")
        if not prop:
            raise GMError("there is no open proposal")
        if name not in prop["agreed"]:
            prop["agreed"].append(name)
        write_json(d / "meta.json", meta)
        append(d, name, "agree", f"{name} agrees with proposal #{prop['id']}")
        meta = check_consensus(d, meta)
    if meta.get("status") == "resolved":
        print(closed_notice(d))
    else:
        waiting = sorted(set(active_members(d)) - set(meta["proposal"]["agreed"])) + pending_invitees(d, meta)
        if len(active_members(d)) < 2:
            waiting.append("at least one more participant")
        print(f"agreed to #{prop['id']}; still waiting on: {', '.join(waiting)}")


def cmd_object(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    text = message_text(a)
    with locked():
        meta = refresh(d)
        require_open_member(d, meta, name)
        prop = meta.get("proposal")
        if not prop:
            raise GMError("there is no open proposal")
        if name in prop["agreed"]:
            prop["agreed"].remove(name)
        write_json(d / "meta.json", meta)
        msg = post(d, meta, name, "say", f"OBJECTION to proposal #{prop['id']}: {text}")
    print(f"objection #{msg['id']} posted.")
    if meta_of(d).get("status") != OPEN:
        print(closed_notice(d))


def cmd_decline(a):
    d = require_meeting(a.meeting)
    key = session_key(a.as_)
    with locked():
        meta = refresh(d)
        name = a.as_ or previous_name(d, key)
        if not name or name not in meta.get("expected", []):
            raise GMError(f"this session was not invited back to meeting {a.meeting!r}")
        meta["expected"].remove(name)
        write_json(d / "meta.json", meta)
        append(d, name, "leave", f"{name} declined to rejoin" + (f": {a.reason}" if a.reason else ""))
        check_consensus(d, meta)
    print(f"declined; the meeting no longer waits for {name}.")


def cmd_conclude(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    with locked():
        meta = refresh(d)
        require_open_member(d, meta, name)
        if meta.get("chair") != name and not a.force:
            raise GMError(f"only the chair ({meta.get('chair')}) concludes the meeting; propose instead, or pass --force")
        close(d, meta, a.outcome, a.summary, name)
    print(closed_notice(d))


def cmd_restart(a):
    meeting, _ = resolve(a)
    d = require_meeting(meeting)
    name = check_name("participant name", a.as_)
    key = session_key(name)
    with locked():
        meta = meta_of(d)
        if meta.get("status") == OPEN:
            raise GMError(f"meeting {meeting!r} is still open; join it instead")
        if meta.get("status") not in RESTARTABLE:
            raise GMError(f"meeting {meeting!r} was resolved; create a new meeting for a new goal")
        ensure_free(key, meeting)
        prev = meta.get("outcome") or {}
        prev_round = meta.get("round", 1)
        former = {n: m for n, m in members(d).items()
                  if m.get("round", 1) == prev_round and m.get("session") != key}
        meta.update({
            "round": meta.get("round", 1) + 1, "status": OPEN, "chair": name, "proposal": None,
            "round_started_at": now_iso(),
            "max_minutes": a.minutes or meta.get("max_minutes", DEFAULT_MINUTES),
            "max_messages": a.max_messages or meta.get("max_messages", DEFAULT_MAX_MESSAGES),
        })
        if a.goal:
            meta["goal"] = a.goal
        meta["deadline"] = time.time() + meta["max_minutes"] * 60
        meta.pop("outcome", None)
        meta["expected"] = [n for n, m in former.items() if pid_alive(m.get("pid"))]
        write_json(d / "meta.json", meta)
        text = (f"ROUND {meta['round']} opened by {name}. GOAL: {meta['goal']}\n"
                f"Previous round ended {prev.get('status')}: {prev.get('summary')}")
        if a.note:
            text += f"\nHuman input: {a.note}"
        if meta["expected"]:
            text += f"\nInvited back: {', '.join(meta['expected'])}. Proposals cannot pass until each has rejoined or declined."
        msg = append(d, name, "system", text)
        meta["round_start_id"] = msg["id"]
        write_json(d / "meta.json", meta)
        enter(d, name, key, msg["id"], a.address)
    print(describe(d))
    if former:
        print("Former participants to invite back (message each address; they rejoin with "
              f"`/group-meeting join {meeting}`):")
        for n, m in former.items():
            alive = "" if pid_alive(m.get("pid")) else "  [session no longer running]"
            print(f"  NOTIFY {n} → {m.get('address') or '(no address recorded; cwd ' + m.get('cwd', '?') + ')'}{alive}")
    print(f"You chair round {meta['round']} as {name!r}. Others rejoin with:  /group-meeting join {meeting}")


def cmd_read(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    with locked():
        meta = refresh(d)
        m = read_json(member_path(d, name or "-"), None) if name else None
        if not m:
            raise GMError(f"{name!r} was never in meeting {meeting!r}")
        msgs = unread_for(d, name, m.get("cursor", 0))
        if not a.peek:
            advance(d, name, msgs)
    print(status_line(d))
    print("\n".join(fmt(x) for x in msgs) if msgs else "(no new messages)")
    if meta.get("status") != OPEN:
        print(closed_notice(d))


def cmd_wait(a):
    """Block until someone else posts or the meeting closes, print, and exit.

    Run it in the background: the session is re-invoked when it exits.
    """
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    stop_at = time.monotonic() + a.timeout if a.timeout > 0 else None
    logp = d / "log.jsonl"
    last_sig, last_refresh = None, 0.0
    while True:
        if time.monotonic() - last_refresh >= 5:  # enforce time box / liveness while idle
            with locked():
                refresh(d)
            last_refresh = time.monotonic()
        try:
            st = logp.stat()
            sig = (st.st_size, st.st_mtime_ns)
        except FileNotFoundError:
            sig = None
        if sig != last_sig:
            last_sig = sig
            m = read_json(member_path(d, name or "-"), {}) if name else {}
            if not m:
                raise GMError(f"{name!r} is not in meeting {meeting!r}")
            msgs = unread_for(d, name, m.get("cursor", 0))
            if msgs and meta_of(d).get("status") == OPEN:
                time.sleep(a.settle)  # let near-simultaneous replies land as one batch
            with locked():
                m = read_json(member_path(d, name), {})
                msgs = unread_for(d, name, m.get("cursor", 0))
                advance(d, name, msgs)
            closed = meta_of(d).get("status") != OPEN or not m.get("active")
            if msgs or closed:
                print(describe(d))
                for x in msgs:
                    print(fmt(x))
                if closed:
                    print(closed_notice(d))
                else:
                    print(f"--- {len(msgs)} new. Reply only if it moves the goal forward, then re-arm `gm wait` in the background.")
                return
        if stop_at and time.monotonic() >= stop_at:
            print("(no new messages yet; re-arm `gm wait` if the meeting is still open)")
            return
        time.sleep(a.interval)


def cmd_history(a):
    meeting, name = resolve(a)
    d = require_meeting(meeting)
    log = [m for m in read_log(d) if (visible_to(m, name) if name else not m.get("to"))]
    if a.n:
        log = log[-a.n:]
    print(describe(d))
    for m in log:
        print(fmt(m))


def cmd_status(a):
    meeting, name = resolve(a, need_meeting=False)
    if not meeting:
        print("This session is not in a meeting.")
        return
    d = require_meeting(meeting)
    with locked():
        refresh(d)
    print(describe(d))
    if name:
        print(f"you: {name}")
    meta = meta_of(d)
    for n, m in members(d).items():
        if m.get("active"):
            tag = " (chair)" if n == meta.get("chair") else ""
            print(f"  {n}{tag}: joined {m.get('joined_at')}, cwd={m.get('cwd', '?')}")


def cmd_list(a):
    if not HOME.exists():
        print("(no meetings)")
        return
    shown = 0
    for d in sorted(p for p in HOME.iterdir() if (p / "meta.json").exists()):
        with locked():
            meta = refresh(d)
        if meta.get("status") == "resolved" and not a.all:
            continue
        shown += 1
        print(describe(d))
        if meta.get("status") in RESTARTABLE:
            print(f"    → restart with: gm restart {d.name} --as <name> --note \"<human input>\"")
        print()
    if not shown:
        print("(no open or restartable meetings)" + ("" if a.all else "; --all shows resolved ones too"))


def cmd_delete(a):
    d = require_meeting(a.meeting)
    with locked():
        meta = meta_of(d)
        if meta.get("status") == OPEN and not a.force:
            raise GMError("meeting is still open; conclude it first or pass --force")
        if meta.get("status") == OPEN:
            close(d, meta, "cancelled", "deleted", "gm")
        shutil.rmtree(d)
    print(f"Deleted meeting {a.meeting!r}.")


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gm", description="Short, goal-driven group meetings between Claude Code sessions.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def who(sp, required=False):
        sp.add_argument("--as", dest="as_", required=required, metavar="NAME",
                        help="participant name" + ("" if required else " (default: this session's)"))

    def opt_meeting(sp):
        sp.add_argument("--meeting", "-m", help="meeting name (default: the one this session is in)")

    def addr(sp):
        sp.add_argument("--address", default="",
                        help="this session's messaging address as other sessions see it, e.g. 'api-server [51617c]'")

    sp = sub.add_parser("create", help="open a meeting with a goal; you chair it")
    sp.add_argument("meeting"); who(sp, True); addr(sp)
    sp.add_argument("--goal", required=True, help="what the meeting must decide or produce")
    sp.add_argument("--minutes", type=float, default=DEFAULT_MINUTES, help=f"time box per round (default {DEFAULT_MINUTES})")
    sp.add_argument("--max-messages", type=int, default=DEFAULT_MAX_MESSAGES,
                    help=f"message budget per round (default {DEFAULT_MAX_MESSAGES})")
    sp.set_defaults(func=cmd_create)

    sp = sub.add_parser("join", help="join an open meeting")
    sp.add_argument("meeting"); who(sp); addr(sp)
    sp.add_argument("--intro", default="", help="one line: what this session works on")
    sp.set_defaults(func=cmd_join)

    sp = sub.add_parser("restart", help="open a new round of a meeting that needed a human, expired or was cancelled")
    sp.add_argument("meeting"); who(sp, True); addr(sp)
    sp.add_argument("--note", default="", help="the human's decision or input for the new round")
    sp.add_argument("--goal", default="", help="replace the goal")
    sp.add_argument("--minutes", type=float, default=0)
    sp.add_argument("--max-messages", type=int, default=0)
    sp.set_defaults(func=cmd_restart)

    for cmd, func, hlp in (("say", cmd_say, "post to everyone (or --to one person)"),
                           ("propose", cmd_propose, "propose a resolution; passes when everyone agrees"),
                           ("object", cmd_object, "object to the open proposal, with a reason")):
        sp = sub.add_parser(cmd, help=hlp)
        sp.add_argument("text", nargs="?", help="text; '-' or omitted reads stdin")
        opt_meeting(sp); who(sp)
        if cmd == "say":
            sp.add_argument("--to", metavar="NAME", help="private message to one participant")
        sp.set_defaults(func=func)

    sp = sub.add_parser("decline", help="decline an invitation back to a restarted meeting")
    sp.add_argument("meeting"); who(sp)
    sp.add_argument("--reason", default="")
    sp.set_defaults(func=cmd_decline)

    sp = sub.add_parser("agree", help="agree to the open proposal")
    opt_meeting(sp); who(sp)
    sp.set_defaults(func=cmd_agree)

    sp = sub.add_parser("conclude", aliases=["end"], help="close the meeting (chair)")
    opt_meeting(sp); who(sp)
    sp.add_argument("--outcome", required=True, choices=["resolved", "needs-human", "cancelled"])
    sp.add_argument("--summary", required=True,
                    help="resolved: the decision and owners; needs-human: the exact question for the human")
    sp.add_argument("--force", action="store_true", help="conclude even if you are not the chair")
    sp.set_defaults(func=cmd_conclude)

    sp = sub.add_parser("leave", help="leave the meeting")
    opt_meeting(sp); who(sp)
    sp.set_defaults(func=cmd_leave)

    sp = sub.add_parser("read", help="print unread messages and mark them read")
    opt_meeting(sp); who(sp)
    sp.add_argument("--peek", action="store_true")
    sp.set_defaults(func=cmd_read)

    sp = sub.add_parser("wait", help="block until news or the meeting closes (run in background)")
    opt_meeting(sp); who(sp)
    sp.add_argument("--timeout", type=float, default=0, help="seconds; 0 = until news or close (default)")
    sp.add_argument("--interval", type=float, default=1.0)
    sp.add_argument("--settle", type=float, default=2.0, help="seconds to batch near-simultaneous replies")
    sp.set_defaults(func=cmd_wait)

    sp = sub.add_parser("history", help="print the transcript (all rounds)")
    opt_meeting(sp); who(sp)
    sp.add_argument("-n", type=int, default=0, help="only the last N messages")
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("status", help="this session's meeting, goal, time left, participants")
    opt_meeting(sp); who(sp)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("list", help="list open and restartable meetings")
    sp.add_argument("--all", action="store_true", help="include resolved meetings")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("delete", help="delete a meeting's files")
    sp.add_argument("meeting")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_delete)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except GMError as e:
        print(f"gm: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
