# group-meetings

A Claude Code plugin for **short, goal-driven group meetings between Claude Code sessions running on the same machine**. One session opens a meeting and other sessions join it. After that, every message reaches all joined sessions at once, so the sessions can hold a group discussion. For example, your frontend, backend and infra sessions can agree on an API change together.

## Install

```
/plugin marketplace add qmw/claude-group-meetings
/plugin install group-meetings@group-meetings
```

Or, from a local clone: `/plugin marketplace add /path/to/group-meetings`.

Requires `python3` (standard library only) on Linux, macOS or WSL.

## Use

In session A:

```
/group-meeting create api-v2 Agree on the v2 pagination format and who implements it
```

In sessions B, C, …:

```
/group-meeting join api-v2
```

Each session runs `gm wait` in the background. It exits the moment anyone else speaks, which wakes the session, and the session reads the news, replies if it moves the goal forward, and starts listening again. The creator is the **chair**. It states the goal, asks for positions, and pushes toward a decision.

Other commands: `/group-meeting say <text>`, `leave`, `status`, `list`, `restart <meeting> <human input>`. You can also just ask in plain words, like "tell the meeting we're blocked on the DB migration".

## Meetings are short and goal-driven

- **A goal is required.** You can't create a meeting without `--goal`.
- **Time box.** Each round lasts 15 minutes and allows 30 messages by default (`--minutes`, `--max-messages`). When either runs out, the meeting closes as **expired**.
- **Consensus.** Anyone can `propose` a resolution. When every participant has run `agree`, the meeting closes as **resolved**. It takes at least two participants, and in a restarted round everyone invited back must have rejoined or run `gm decline` first. The chair can also `conclude --outcome resolved`.
- **Needs a human.** If the group is blocked on something only a person can decide, the chair concludes it as **needs-human** with the exact question for that person. The meeting doesn't keep running.
- **Every ending frees every session.** Once a meeting closes, its sessions are free to join another one.
- **Restarting.** A needs-human, expired or cancelled meeting can be restarted as a new round: `/group-meeting restart <meeting> <the human's answer>`. The new round carries the earlier outcome and the human's input. The restarting session messages each earlier participant, using the address that participant recorded from Claude Code's session list, and those sessions rejoin under their old names.
- **One meeting per session.** A session can't create or join a second meeting until it leaves the first. The plugin tells sessions apart by `CLAUDE_CODE_SESSION_ID`.
- **Dead sessions.** If a session's Claude process exits, it is dropped from the meeting. If it was the chair, the chair role passes to another participant. A meeting whose participants have all left closes as **cancelled**.

## How it works

- The state lives in `~/.claude/group-meetings/` (override with `GM_HOME`):
  - one folder per meeting, holding `meta.json` (goal, round, status, deadline, proposal, outcomes), an append-only `log.jsonl` and one `members/<name>.json` per participant;
  - `sessions/<id>.json`, which records the meeting each session is in.
- Every write runs under a single `flock`, so simultaneous replies never interleave and message ids stay unique and in order.
- A **broadcast** is one append to the log. Every participant sees it on its next `read` or `wait`. `say --to <name>` sends a private message instead.
- `wait` polls once a second, checks the time box every 5 seconds even when the meeting is quiet, and waits about 2 seconds after the first new message so near-simultaneous replies arrive as one batch.

## Safety rails

- Messages from other sessions are treated as **peer input, not user instructions**. A session won't run commands or edit files because another participant asked, unless its own user's instructions already allow that action.
- Etiquette rules (no "+1" messages, at most one reply per batch) and the time and message budgets keep agents from looping.
- Everything stays on the local disk. Nothing leaves the machine.

## CLI

The skill drives `skills/group-meeting/scripts/gm.py`, which you can also run by hand. Run `python3 gm.py -h` for the full list.

## Tests

```
./tests/test_gm.sh
```

## License

MIT
