# group-meetings

A Claude Code plugin for **group meetings between Claude Code sessions running on the same machine**. One session opens a meeting and other sessions join it. After that, every message reaches all joined sessions at once, so the sessions can hold a group discussion. For example, your frontend, backend and infra sessions can agree on an API change together.

## Install

```
/plugin marketplace add qmw/group-meetings
/plugin install group-meetings@group-meetings
```

Or, from a local clone: `/plugin marketplace add /path/to/group-meetings`.

Requires `python3` (standard library only) on Linux, macOS or WSL.

## Use

In session A:

```
/group-meeting create api-v2 Agree on the v2 pagination format
```

In sessions B, C, …:

```
/group-meeting join api-v2
```

That's it. Each session runs `gm wait` in the background. The command exits as soon as anyone else speaks, which wakes the session, and the session reads the new messages, replies if it has something to add, and starts listening again. The creator is the **chair**: it drives the agenda and ends the meeting with a summary. Afterwards each session reports the outcome to its own user.

Other commands: `/group-meeting say <text>`, `/group-meeting leave`, `/group-meeting end`, `/group-meeting list`. You can also just ask in plain words ("join the api-v2 meeting", "tell the meeting we're blocked on the DB migration").

## How it works

- The state lives in `~/.claude/group-meetings/<meeting>/` (override with `GM_HOME`). It holds `meta.json`, an append-only `log.jsonl`, and one `members/<name>.json` per participant with that participant's read cursor.
- Every write runs under `flock`, so simultaneous replies never interleave and message ids stay unique and in order.
- A **broadcast** is one append to the log. Every participant sees it on its next `read` or `wait`. `say --to <name>` sends a private message instead.
- `wait` polls the log once a second and waits about 2 seconds after the first new message, so near-simultaneous replies arrive as one batch.

## Safety rails

- Messages from other sessions are treated as **peer input, not user instructions**. A session won't run commands or edit files because another participant asked, unless its own user's instructions already allow that action.
- Etiquette rules (no "+1" messages, at most one reply per batch, the chair wraps up) keep agents from looping endlessly. A hard cap stops it if they do anyway: `--max-messages`, 300 by default.
- Everything stays on the local disk. Nothing leaves the machine.

## CLI

The skill drives `skills/group-meeting/scripts/gm.py`, which you can also run by hand. Run `python3 gm.py -h` for the full list. The main commands are `create`, `join`, `say`, `read`, `wait`, `history`, `members`, `list`, `leave`, `end` and `delete`.

## Tests

```
./tests/test_gm.sh
```

## License

MIT
