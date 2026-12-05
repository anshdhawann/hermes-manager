#!/bin/bash
# `bash tests/test_deploy_lock.sh`: the deploy-lock command line, against a temp lock file (never the real one).
set -u
cd "$(dirname "$0")/.."
export DEPLOY_LOCK_FILE=$(mktemp -d)/deploy.json
unset CLAUDE_CODE_SESSION_ID CLAUDE_SESSION_ID HERMES_SESSION_ID DEPLOY_LOCK_OWNER
L="${PYTHON:-python3} deploy_lock.py"
pass=0; fail=0
ok() { if [ "$1" = "$2" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $3 (got $1, want $2)"; fi; }
$L status >/dev/null; ok $? 0 "free at start"
# two runs at once: the second is refused
$L run phone -- sleep 2 & sleep 0.7
$L run phone -- true 2>/dev/null; ok $? 75 "second run refused"
$L status >/dev/null; ok $? 1 "status says held"
HERMES_SESSION_ID=s9 $L run gateway-restart -- true 2>/dev/null; ok $? 75 "a Hermes chat is refused too"
wait
$L status >/dev/null; ok $? 0 "free after the run"
# the command's exit code comes back; the lock is freed after a failure
$L run phone -- sh -c 'exit 7'; ok $? 7 "exit code passes through"
$L status >/dev/null; ok $? 0 "free after a failed run"
# re-entry: a run inside a run by the same owner goes through; another owner is refused
out=$(DEPLOY_LOCK_OWNER=a $L run phone -- sh -c "$L run phone -- echo inner; DEPLOY_LOCK_OWNER=b $L run phone -- echo no 2>/dev/null; echo b=\$?")
ok "$out" "inner
b=75" "re-entry for the same owner only"
# take needs a name; take + run + release
$L take merge 2>/dev/null; ok $? 2 "take refuses a nameless owner"
DEPLOY_LOCK_OWNER=t1 $L take merge >/dev/null; ok $? 0 "take"
DEPLOY_LOCK_OWNER=t1 $L run phone -- true; ok $? 0 "taker may run pnpm phone"
DEPLOY_LOCK_OWNER=t2 $L run phone -- true 2>/dev/null; ok $? 75 "others may not"
DEPLOY_LOCK_OWNER=t2 $L release 2>/dev/null; ok $? 1 "others may not release"
$L status >/dev/null; ok $? 1 "still held after t2's release try"
DEPLOY_LOCK_OWNER=t1 $L release >/dev/null; ok $? 0 "owner releases"
$L status >/dev/null; ok $? 0 "free after release"
# stale holders: dead pid on this host, or past ttl
${PYTHON:-python3} -c "import json,socket,time,sys;open(sys.argv[1],'w').write(json.dumps({'what':'phone','owner':'dead','pid':999999,'host':socket.gethostname(),'at':time.time(),'ttl':3600}))" "$DEPLOY_LOCK_FILE"
$L run phone -- true; ok $? 0 "dead holder does not block"
${PYTHON:-python3} -c "import json,time,sys;open(sys.argv[1],'w').write(json.dumps({'what':'phone','owner':'old','pid':None,'host':'x','at':time.time()-5000,'ttl':1200}))" "$DEPLOY_LOCK_FILE"
$L run phone -- true; ok $? 0 "expired holder does not block"
# --wait
DEPLOY_LOCK_OWNER=a $L run phone -- sleep 2 & sleep 0.7
out=$(DEPLOY_LOCK_OWNER=b $L run phone --wait 20 -- echo waited 2>/dev/null); ok "$out" "waited" "--wait waits for the holder"
wait
# a burst of 8 takers at once: exactly one wins
for i in 1 2 3 4 5 6 7 8; do (DEPLOY_LOCK_OWNER=r$i $L take race --ttl 60 >/dev/null 2>&1 && echo win) & done > /tmp/race.$$; wait
ok "$(grep -c win /tmp/race.$$)" 1 "one winner in a race"; rm -f /tmp/race.$$
$L release --force >/dev/null
# leftovers
ok "$(ls -A "$(dirname "$DEPLOY_LOCK_FILE")" | wc -l | tr -d ' ')" 0 "no temp files left behind"
echo "$pass passed, $fail failed"; [ $fail = 0 ]
