#!/usr/bin/env python3
"""gm - group meetings between Claude Code sessions on the same machine.

A meeting is a directory under $GM_HOME (default ~/.claude/group-meetings):

    <meeting>/meta.json        name, topic, chair, created_at, ended, max_messages
    <meeting>/log.jsonl        append-only message log, one JSON object per line
    <meeting>/members/<n>.json per-participant state (joined_at, cursor, active)
    <meeting>/.lock            flock target serialising all writes

Every write happens under an exclusive flock, so any number of sessions can
post at once. Each participant keeps its own read cursor (a message id), so
"broadcast" is simply: append once, everybody sees it on their next read/wait.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("GM_HOME", Path.home() / ".claude" / "group-meetings"))
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_MAX_MESSAGES = 300


class GMError(Exception):
    pass


# ---------------------------------------------------------------- helpers

def now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def check_name(kind: str, value: str) -> str:
    if not value or not NAME_RE.match(value):
        raise GMError(
            f"invalid {kind} {value!r}: use 1-64 chars of letters, digits, '.', '_' or '-'"
        )
    return value


def mdir(meeting: str) -> Path:
    return HOME / check_name("meeting name", meeting)


def require_meeting(meeting: str) -> Path:
    d = mdir(meeting)
    if not (d / "meta.json").exists():
        raise GMError(f"no meeting named {meeting!r} (see: gm list)")
    return d


@contextlib.contextmanager
def locked(d: Path):
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return default


def write_json(p: Path, data) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, p)


def read_log(d: Path) -> list[dict]:
    p = d / "log.jsonl"
    if not p.exists():
        return []
    out = []
    with open(p) as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def append(d: Path, sender: str, kind: str, text: str, to: str | None = None) -> dict:
    """Append a message. Caller must hold the lock."""
    log = read_log(d)
    msg = {
        "id": (log[-1]["id"] + 1) if log else 1,
        "ts": now(),
        "from": sender,
        "kind": kind,  # say | join | leave | system | end
        "text": text,
    }
    if to:
        msg["to"] = to
    with open(d / "log.jsonl", "a") as fh:
        fh.write(json.dumps(msg) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return msg


def member_path(d: Path, name: str) -> Path:
    return d / "members" / f"{check_name('participant name', name)}.json"


def members(d: Path) -> dict[str, dict]:
    out = {}
    for p in sorted((d / "members").glob("*.json")):
        data = read_json(p, {})
        out[p.stem] = data
    return out


def require_member(d: Path, name: str) -> dict:
    m = read_json(member_path(d, name))
    if not m or not m.get("active"):
        raise GMError(
            f"{name!r} has not joined meeting {d.name!r} (gm join {d.name} --as {name})"
        )
    return m


def visible_to(msg: dict, name: str) -> bool:
    to = msg.get("to")
    return to is None or to == name or msg["from"] == name


def fmt(msg: dict) -> str:
    ts = msg["ts"][11:19]
    kind = msg["kind"]
    if kind == "say":
        target = f" → {msg['to']} (private)" if msg.get("to") else ""
        head = f"[#{msg['id']} {ts}] {msg['from']}{target}:"
        body = "\n".join("    " + ln for ln in msg["text"].splitlines()) or "    "
        return f"{head}\n{body}"
    return f"[#{msg['id']} {ts}] *** {msg['text']}"


def unread_for(d: Path, name: str, cursor: int) -> list[dict]:
    return [
        m
        for m in read_log(d)
        if m["id"] > cursor and m["from"] != name and visible_to(m, name)
    ]


def advance(d: Path, name: str, msgs: list[dict]) -> None:
    if not msgs:
        return
    with locked(d):
        p = member_path(d, name)
        m = read_json(p, {})
        m["cursor"] = max(m.get("cursor", 0), msgs[-1]["id"])
        m["last_seen"] = now()
        write_json(p, m)


def print_msgs(msgs: list[dict]) -> None:
    for m in msgs:
        print(fmt(m))


def status_line(d: Path) -> str:
    meta = read_json(d / "meta.json", {})
    active = [n for n, m in members(d).items() if m.get("active")]
    state = "ENDED" if meta.get("ended") else "open"
    return f"meeting {d.name!r} [{state}] chair={meta.get('chair')} participants={', '.join(active) or '-'}"


# ---------------------------------------------------------------- commands

def cmd_create(a):
    d = mdir(a.meeting)
    check_name("participant name", a.as_)
    with locked(d):
        if (d / "meta.json").exists():
            raise GMError(f"meeting {a.meeting!r} already exists (join it, or pick another name)")
        (d / "members").mkdir(exist_ok=True)
        write_json(
            d / "meta.json",
            {
                "name": a.meeting,
                "topic": a.topic or "",
                "chair": a.as_,
                "created_at": now(),
                "ended": False,
                "max_messages": a.max_messages,
            },
        )
        write_json(member_path(d, a.as_), {"joined_at": now(), "cursor": 0, "active": True, "cwd": os.getcwd()})
        append(d, a.as_, "system", f"{a.as_} opened the meeting" + (f" — topic: {a.topic}" if a.topic else ""))
        cursor = read_log(d)[-1]["id"]
        m = read_json(member_path(d, a.as_))
        m["cursor"] = cursor
        write_json(member_path(d, a.as_), m)
    print(f"Created meeting {a.meeting!r}; you are the chair, as {a.as_!r}.")
    print(f"Other sessions join with:  gm join {a.meeting} --as <their-name>")


def cmd_join(a):
    d = require_meeting(a.meeting)
    check_name("participant name", a.as_)
    with locked(d):
        meta = read_json(d / "meta.json")
        if meta.get("ended"):
            raise GMError(f"meeting {a.meeting!r} has ended")
        p = member_path(d, a.as_)
        existing = read_json(p)
        if existing and existing.get("active") and not a.rejoin:
            raise GMError(
                f"{a.as_!r} is already in this meeting. Pick another name, "
                f"or pass --rejoin if you are that same session coming back."
            )
        log = read_log(d)
        if existing and a.rejoin:
            cursor = existing.get("cursor", 0)
        else:
            # New joiners see the backlog via `history`, and only new messages via read/wait.
            cursor = log[-1]["id"] if log else 0
        write_json(p, {"joined_at": now(), "cursor": cursor, "active": True, "cwd": os.getcwd()})
        append(d, a.as_, "join", f"{a.as_} joined" + (f" ({a.intro})" if a.intro else ""))
    print(status_line(d))
    if meta.get("topic"):
        print(f"topic: {meta['topic']}")
    print(f"You are {a.as_!r}. Run `gm history {a.meeting}` to see what was said before you joined.")


def cmd_leave(a):
    d = require_meeting(a.meeting)
    with locked(d):
        p = member_path(d, a.as_)
        m = read_json(p)
        if not m or not m.get("active"):
            raise GMError(f"{a.as_!r} is not in meeting {a.meeting!r}")
        m["active"] = False
        m["left_at"] = now()
        write_json(p, m)
        append(d, a.as_, "leave", f"{a.as_} left")
    print(f"{a.as_} left {a.meeting!r}.")


def cmd_say(a):
    d = require_meeting(a.meeting)
    text = a.text if a.text is not None else ""
    if text == "-" or (not text and not sys.stdin.isatty()):
        text = sys.stdin.read()
    text = text.strip()
    if not text:
        raise GMError("empty message")
    with locked(d):
        meta = read_json(d / "meta.json")
        if meta.get("ended"):
            raise GMError(f"meeting {a.meeting!r} has ended")
        require_member(d, a.as_)
        if a.to:
            tm = read_json(member_path(d, a.to))
            if not tm or not tm.get("active"):
                raise GMError(f"{a.to!r} is not in this meeting")
        n_say = sum(1 for m in read_log(d) if m["kind"] == "say")
        limit = meta.get("max_messages") or 0
        if limit and n_say >= limit:
            raise GMError(
                f"meeting reached its message limit ({limit}). The chair should wrap up with `gm end`."
            )
        msg = append(d, a.as_, "say", text, to=a.to)
    print(f"sent #{msg['id']} to {'only ' + a.to if a.to else 'everyone'}.")


def cmd_read(a):
    d = require_meeting(a.meeting)
    m = require_member(d, a.as_)
    msgs = unread_for(d, a.as_, m.get("cursor", 0))
    if not msgs:
        print("(no new messages)")
    print_msgs(msgs)
    if not a.peek:
        advance(d, a.as_, msgs)
    if read_json(d / "meta.json", {}).get("ended"):
        print("*** MEETING ENDED")


def cmd_wait(a):
    """Block until someone else posts, then print the new messages and exit.

    Meant to be run in the background: the session is re-invoked when it exits.
    """
    d = require_meeting(a.meeting)
    deadline = time.monotonic() + a.timeout if a.timeout > 0 else None
    logp = d / "log.jsonl"
    last_sig = None
    while True:
        m = require_member(d, a.as_)
        try:
            st = logp.stat()
            sig = (st.st_size, st.st_mtime_ns)
        except FileNotFoundError:
            sig = None
        if sig != last_sig:
            last_sig = sig
            msgs = unread_for(d, a.as_, m.get("cursor", 0))
            if msgs:
                # Give simultaneous replies a moment to land so they arrive as one batch.
                time.sleep(a.settle)
                msgs = unread_for(d, a.as_, m.get("cursor", 0))
                print(status_line(d))
                print_msgs(msgs)
                advance(d, a.as_, msgs)
                if read_json(d / "meta.json", {}).get("ended"):
                    print("*** MEETING ENDED — do not re-arm `gm wait`.")
                else:
                    print(f"--- {len(msgs)} new message(s). Reply with `gm say`, then re-arm `gm wait` in the background.")
                return
            if read_json(d / "meta.json", {}).get("ended"):
                print("*** MEETING ENDED — do not re-arm `gm wait`.")
                return
        if deadline and time.monotonic() >= deadline:
            print(f"(no new messages after {a.timeout}s — re-arm `gm wait` if the meeting is still on)")
            return
        time.sleep(a.interval)


def cmd_history(a):
    d = require_meeting(a.meeting)
    log = read_log(d)
    if a.as_:
        log = [m for m in log if visible_to(m, a.as_)]
    else:
        log = [m for m in log if not m.get("to")]
    if a.n:
        log = log[-a.n:]
    print(status_line(d))
    meta = read_json(d / "meta.json", {})
    if meta.get("topic"):
        print(f"topic: {meta['topic']}")
    print_msgs(log)


def cmd_members(a):
    d = require_meeting(a.meeting)
    meta = read_json(d / "meta.json", {})
    log = read_log(d)
    last = log[-1]["id"] if log else 0
    for n, m in members(d).items():
        tag = " (chair)" if n == meta.get("chair") else ""
        state = "active" if m.get("active") else "left"
        behind = last - m.get("cursor", 0) if m.get("active") else 0
        print(f"{n}{tag}: {state}, joined {m.get('joined_at')}, unread≈{behind}, cwd={m.get('cwd', '?')}")


def cmd_list(a):
    if not HOME.exists():
        print("(no meetings)")
        return
    found = False
    for d in sorted(HOME.iterdir()):
        if not (d / "meta.json").exists():
            continue
        meta = read_json(d / "meta.json", {})
        if meta.get("ended") and not a.all:
            continue
        found = True
        n_say = sum(1 for m in read_log(d) if m["kind"] == "say")
        print(status_line(d) + f" messages={n_say}" + (f"\n    topic: {meta['topic']}" if meta.get("topic") else ""))
    if not found:
        print("(no open meetings)" + ("" if a.all else " — use --all to include ended ones"))


def cmd_end(a):
    d = require_meeting(a.meeting)
    with locked(d):
        meta = read_json(d / "meta.json")
        if meta.get("chair") != a.as_ and not a.force:
            raise GMError(f"only the chair ({meta.get('chair')}) can end the meeting (or pass --force)")
        if meta.get("ended"):
            raise GMError("meeting already ended")
        if a.summary:
            append(d, a.as_, "say", a.summary)
        meta["ended"] = True
        meta["ended_at"] = now()
        write_json(d / "meta.json", meta)
        append(d, a.as_, "end", f"{a.as_} ended the meeting")
    print(f"Meeting {a.meeting!r} ended. Transcript: gm history {a.meeting}")


def cmd_delete(a):
    d = require_meeting(a.meeting)
    meta = read_json(d / "meta.json", {})
    if not meta.get("ended") and not a.force:
        raise GMError("meeting is still open; end it first or pass --force")
    import shutil

    shutil.rmtree(d)
    print(f"Deleted meeting {a.meeting!r}.")


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gm", description="Group meetings between Claude Code sessions.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def meeting(sp):
        sp.add_argument("meeting", help="meeting name")

    def who(sp, required=True):
        sp.add_argument("--as", dest="as_", required=required, metavar="NAME", help="your participant name")

    sp = sub.add_parser("create", help="open a new meeting and join it as chair")
    meeting(sp); who(sp)
    sp.add_argument("--topic", default="")
    sp.add_argument("--max-messages", type=int, default=DEFAULT_MAX_MESSAGES,
                    help=f"cap on spoken messages, a guard against runaway loops (default {DEFAULT_MAX_MESSAGES}, 0 = none)")
    sp.set_defaults(func=cmd_create)

    sp = sub.add_parser("join", help="join a meeting")
    meeting(sp); who(sp)
    sp.add_argument("--intro", default="", help="one line about who you are / what you work on")
    sp.add_argument("--rejoin", action="store_true", help="resume as an existing participant")
    sp.set_defaults(func=cmd_join)

    sp = sub.add_parser("leave", help="leave a meeting")
    meeting(sp); who(sp)
    sp.set_defaults(func=cmd_leave)

    sp = sub.add_parser("say", help="post a message to everyone (or --to one person)")
    meeting(sp); who(sp)
    sp.add_argument("text", nargs="?", help="message text; '-' or omitted reads stdin")
    sp.add_argument("--to", metavar="NAME", help="private message to one participant")
    sp.set_defaults(func=cmd_say)

    sp = sub.add_parser("read", help="print unread messages and mark them read")
    meeting(sp); who(sp)
    sp.add_argument("--peek", action="store_true", help="do not mark as read")
    sp.set_defaults(func=cmd_read)

    sp = sub.add_parser("wait", help="block until new messages arrive (run in background)")
    meeting(sp); who(sp)
    sp.add_argument("--timeout", type=float, default=3600, help="seconds, 0 = forever (default 3600)")
    sp.add_argument("--interval", type=float, default=1.0, help="poll interval in seconds")
    sp.add_argument("--settle", type=float, default=2.0, help="seconds to wait for more replies before returning")
    sp.set_defaults(func=cmd_wait)

    sp = sub.add_parser("history", help="print the transcript")
    meeting(sp); who(sp, required=False)
    sp.add_argument("-n", type=int, default=0, help="only the last N messages")
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("members", help="list participants")
    meeting(sp)
    sp.set_defaults(func=cmd_members)

    sp = sub.add_parser("list", help="list meetings")
    sp.add_argument("--all", action="store_true", help="include ended meetings")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("end", help="end the meeting (chair)")
    meeting(sp); who(sp)
    sp.add_argument("--summary", default="", help="closing summary posted before ending")
    sp.add_argument("--force", action="store_true", help="end even if you are not the chair")
    sp.set_defaults(func=cmd_end)

    sp = sub.add_parser("delete", help="delete a meeting's files")
    meeting(sp)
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
