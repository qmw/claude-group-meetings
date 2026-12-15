#!/usr/bin/env bash
# End-to-end test of gm.py with three simulated sessions.
set -euo pipefail
GM="python3 $(cd "$(dirname "$0")/.." && pwd)/skills/group-meeting/scripts/gm.py"
export GM_HOME=$(mktemp -d)
trap 'rm -rf "$GM_HOME"' EXIT
fail() { echo "FAIL: $*"; exit 1; }

$GM create standup --as alice --topic "API v2" >/dev/null
$GM join standup --as bob --intro "backend" >/dev/null
$GM join standup --as carol >/dev/null
$GM join standup --as bob 2>/dev/null && fail "duplicate name accepted"

# drain join notices, then bob and carol wait in the background; alice broadcasts once.
$GM read standup --as bob >/dev/null; $GM read standup --as carol >/dev/null
$GM wait standup --as bob --settle 0.5 --timeout 10 >"$GM_HOME/bob.out" &  pb=$!
$GM wait standup --as carol --settle 0.5 --timeout 10 >"$GM_HOME/carol.out" & pc=$!
sleep 1
$GM say standup --as alice "hello all" >/dev/null
wait $pb $pc
grep -q "alice:" "$GM_HOME/bob.out"   || fail "bob did not get broadcast"
grep -q "hello all" "$GM_HOME/carol.out" || fail "carol did not get broadcast"

# concurrent replies: ids unique and contiguous
for i in $(seq 1 20); do $GM say standup --as bob "b$i" >/dev/null & $GM say standup --as carol "c$i" >/dev/null & done; wait
ids=$(python3 -c "import json,sys;print(' '.join(str(json.loads(l)['id']) for l in open(sys.argv[1])))" "$GM_HOME/standup/log.jsonl")
python3 - "$ids" <<'PY' || fail "message ids not unique/contiguous"
import sys; ids=list(map(int,sys.argv[1].split())); assert ids==list(range(1,len(ids)+1)), ids
PY
n=$($GM read standup --as alice | grep -cE '^\[#[0-9]+ [0-9:]+\] (bob|carol):' || true); [ "$n" -eq 40 ] || fail "alice read $n, expected 40"
$GM read standup --as alice | grep -q "no new messages" || fail "cursor not advanced"

# private message
$GM say standup --as alice --to bob "psst" >/dev/null
$GM read standup --as carol | grep -q psst && fail "carol saw private message"
$GM read standup --as bob | grep -q psst || fail "bob missed private message"

# end wakes waiters and blocks further posts
$GM wait standup --as carol --settle 0.2 --timeout 10 >"$GM_HOME/carol.out" & pc=$!
sleep 1
$GM end standup --as bob 2>/dev/null && fail "non-chair ended meeting"
$GM end standup --as alice --summary "ship it" >/dev/null
wait $pc
grep -q "MEETING ENDED" "$GM_HOME/carol.out" || fail "carol not told meeting ended"
$GM say standup --as bob "late" 2>/dev/null && fail "posted after end"

# message cap
$GM create capped --as alice --max-messages 2 >/dev/null
$GM say capped --as alice one >/dev/null; $GM say capped --as alice two >/dev/null
$GM say capped --as alice three 2>/dev/null && fail "cap not enforced"
echo "all tests passed"
