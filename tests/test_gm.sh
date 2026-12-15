#!/usr/bin/env bash
# End-to-end tests of gm.py with simulated sessions (each gets its own session id).
set -euo pipefail
GMPY="$(cd "$(dirname "$0")/.." && pwd)/skills/group-meeting/scripts/gm.py"
export GM_HOME=$(mktemp -d)
trap 'rm -rf "$GM_HOME"; kill $(jobs -p) 2>/dev/null || true' EXIT
fail() { echo "FAIL: $*"; exit 1; }
# s <session> <gm args...>: run gm as that session (alive pid = this shell)
s() { local sid=$1; shift; CLAUDE_CODE_SESSION_ID="sess-$sid" CLAUDE_PID=$$ python3 "$GMPY" "$@"; }
ok() { echo "  ok - $*"; }

# --- goal is mandatory
s A create api --as alice 2>/dev/null && fail "created without a goal"
s A create api --as alice --goal "Pick the v2 pagination format" >/dev/null
s B join api --as bob --intro backend >/dev/null
s C join api --as carol >/dev/null
s D join api --as bob 2>/dev/null && fail "duplicate name accepted"
ok "goal required, names unique"

# --- one meeting per session
s B create other --as bob --goal x 2>/dev/null && fail "session joined two meetings"
s Z create other --as zed --goal "something else" >/dev/null
s B join other --as bob 2>/dev/null && fail "session joined two meetings"
s Z leave >/dev/null
ok "one meeting per session"

# --- broadcast reaches everyone; identity is inferred from the session
s B read >/dev/null; s C read >/dev/null
s B wait --settle 0.3 --timeout 10 >"$GM_HOME/b.out" & pb=$!
s C wait --settle 0.3 --timeout 10 >"$GM_HOME/c.out" & pc=$!
sleep 1
s A say "cursor or offset?" >/dev/null
wait $pb $pc
grep -q "cursor or offset" "$GM_HOME/b.out" || fail "bob missed broadcast"
grep -q "cursor or offset" "$GM_HOME/c.out" || fail "carol missed broadcast"
ok "broadcast"

# --- private message
s A say --to bob "psst" >/dev/null
s C read | grep -q psst && fail "carol saw private message"
s B read | grep -q psst || fail "bob missed private message"
ok "private message"

# --- consensus: proposal passes when every participant agrees, which frees everyone
s C wait --settle 0.2 --timeout 10 >"$GM_HOME/c.out" & pc=$!
sleep 1
s B propose "Use opaque cursors" >/dev/null
s A agree >/dev/null
s C object "what about totals?" >/dev/null
s C agree | grep -q "MEETING OVER (resolved)" || fail "consensus did not resolve"
wait $pc
s A status | grep -q "not in a meeting" || fail "alice not freed"
s B status | grep -q "not in a meeting" || fail "bob not freed"
s A restart api --as alice 2>/dev/null && fail "resolved meeting restarted"
ok "consensus resolves and frees sessions"

# --- needs-human: closes, frees, restarts with the human's input as round 2
s A create db --as alice --goal "Choose a migration window" >/dev/null
s B join db --as bob --address "bob-session [b0b000]" >/dev/null
s C join db --as carol >/dev/null
s C leave >/dev/null   # left during round 1: still invited back
s B read >/dev/null
s B wait --settle 0.2 --timeout 10 >"$GM_HOME/b.out" & pb=$!
sleep 1
s B conclude --outcome needs-human --summary "x" 2>/dev/null && fail "non-chair concluded"
s A conclude --outcome needs-human --summary "Is a Saturday outage OK?" >/dev/null
wait $pb
grep -q "MEETING OVER (needs-human)" "$GM_HOME/b.out" || fail "waiter not told about needs-human"
grep -q "gm restart db" "$GM_HOME/b.out" || fail "no restart hint"
s B join api --as bob 2>/dev/null && fail "joined a resolved meeting"
s B create scratch --as bob --goal "free again?" >/dev/null || fail "bob not freed after needs-human"
s B leave >/dev/null
s B restart db --as bob --note "Human: Saturday 02:00 UTC is fine" >"$GM_HOME/r.out"
grep -q "NOTIFY alice → (no address" "$GM_HOME/r.out" || fail "alice not listed for re-invite"
grep -q "NOTIFY carol" "$GM_HOME/r.out" || fail "carol not listed for re-invite"
grep -q "NOTIFY bob" "$GM_HOME/r.out" && fail "restarter listed itself"
s A join db >/dev/null || fail "rejoin without --as failed"
s D join db 2>/dev/null && fail "new session joined without a name"
s A history | grep -q "Human: Saturday" || fail "human note not carried into round 2"
s A status | grep -q "round 2" || fail "not round 2"
s A leave >/dev/null; s A join db >/dev/null
s A conclude --force --outcome needs-human --summary again >/dev/null
s A restart db --as alice >"$GM_HOME/r.out"
grep -q "NOTIFY bob → bob-session \[b0b000\]" "$GM_HOME/r.out" || fail "bob's address not listed"
s B join db >/dev/null
ok "needs-human frees sessions; restart opens round 2 and lists who to re-invite"

# --- quorum: no consensus of one; restarted rounds wait for invitees
s A conclude --outcome needs-human --summary "q" >/dev/null   # alice chairs round 3 (bob, alice in it)
s C create solo --as carol --goal g >/dev/null
s C propose "just me" >/dev/null
s C status | grep -q "\[open\]" || fail "consensus of one resolved"
s C conclude --outcome cancelled --summary x >/dev/null
s A restart db --as alice --note "go" >/dev/null       # round 4, invites bob
s A propose "do it" | grep -q "proposal" || fail "propose failed"
s A status | grep -q "waiting for invited participants to rejoin or decline: bob" || fail "invitee not pending"
s A status | grep -q "\[open\]" || fail "resolved before invitee rejoined"
s B join db >/dev/null
s A status | grep -q "\[open\]" || fail "resolved before invitee agreed"
s B agree | grep -q "MEETING OVER (resolved)" || fail "did not resolve once invitee agreed"
s A create db2 --as alice --goal g >/dev/null; s B join db2 --as bob >/dev/null; s C join db2 --as carol >/dev/null
s A conclude --outcome needs-human --summary q >/dev/null
s A restart db2 --as alice >/dev/null                  # invites bob, carol
s B decline db2 --reason "busy" >/dev/null || fail "decline failed"
s C join db2 >/dev/null
s A propose "ok" >/dev/null
s C agree | grep -q "MEETING OVER (resolved)" || fail "declined invitee still blocked consensus"
ok "quorum: no solo consensus; restart waits for invitees; decline"

# --- message budget expires the meeting
s A create room --as alice --goal g >/dev/null; s B join room --as bob >/dev/null
s A leave >/dev/null; s B leave >/dev/null   # everyone left -> cancelled
s A list | grep -q "room' round 1 \[cancelled\]" || fail "empty meeting not cancelled"
s A create tiny --as alice --goal g --max-messages 2 >/dev/null
s A say one >/dev/null
s A say two | grep -q "MEETING OVER (expired)" || fail "budget not enforced"
ok "message budget and empty-room cancel"

# --- time box expires the meeting, even for an idle waiter
s A create quick --as alice --goal g --minutes 0.03 >/dev/null
s B join quick --as bob >/dev/null
s B read >/dev/null
s B wait --timeout 20 | grep -q "MEETING OVER (expired)" || fail "time box not enforced"
ok "time box"

# --- dead sessions drop out
s A create live --as alice --goal g >/dev/null
sh -c 'exit 0' & deadpid=$!; wait $deadpid
CLAUDE_CODE_SESSION_ID=sess-ghost CLAUDE_PID=$deadpid python3 "$GMPY" join live --as ghost >/dev/null
s A status | grep -q "ghost" && fail "dead session still listed"
ok "dead sessions pruned"

# --- concurrent posts keep ids unique and ordered
s A conclude --outcome cancelled --summary done >/dev/null
s A create load --as alice --goal g --max-messages 0 >/dev/null
s B join load --as bob >/dev/null; s C join load --as carol >/dev/null
for i in $(seq 1 20); do s B say "b$i" >/dev/null & s C say "c$i" >/dev/null & done; wait
python3 - "$GM_HOME/load/log.jsonl" <<'PY' || fail "ids not unique/contiguous"
import json,sys; ids=[json.loads(l)["id"] for l in open(sys.argv[1])]; assert ids==list(range(1,len(ids)+1)), ids
PY
n=$(s A read | grep -cE '^\[#[0-9]+ [0-9:]+\] (bob|carol):' || true); [ "$n" -eq 40 ] || fail "alice read $n of 40"
ok "concurrency"
echo "all tests passed"
