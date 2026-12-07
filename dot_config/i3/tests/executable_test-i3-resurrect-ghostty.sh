#!/usr/bin/env bash

set -euo pipefail

ROOT="$(dirname "$(dirname "$(readlink -f "$0")")")"
TEST_TMP="$(mktemp -d)"
MOCK_BIN="$TEST_TMP/bin"
FIXTURES="$TEST_TMP/fixtures"
PROC="$TEST_TMP/proc"
STATE_DIR="$TEST_TMP/resurrect"
META_DIR="$TEST_TMP/resurrect-meta"

cleanup() {
    rm -rf "$TEST_TMP"
}
trap cleanup EXIT

managed() {
    if [ -r "$ROOT/$1" ]; then
        printf '%s\n' "$ROOT/$1"
    else
        printf '%s\n' "$ROOT/executable_$1"
    fi
}

SAVE="$(managed i3-resurrect-save-all.sh)"
RESTORE="$(managed i3-resurrect-restore-all.sh)"
HELPER="$(managed ghostty-session-state.py)"
if [ ! -r "$ROOT/_snap-common.sh" ]; then
    APPLIED_ROOT="$TEST_TMP/i3"
    mkdir -p "$APPLIED_ROOT"
    cp -p -- "$RESTORE" "$APPLIED_ROOT/i3-resurrect-restore-all.sh"
    cp -p -- "$ROOT/_polybar-common.sh" "$APPLIED_ROOT/_polybar-common.sh"
    cp -p -- "$ROOT/executable__snap-common.sh" "$APPLIED_ROOT/_snap-common.sh"
    cp -p -- "$ROOT/_resurrect-common.sh" "$APPLIED_ROOT/_resurrect-common.sh"
    cp -p -- "$ROOT/executable_i3-resurrect-state.py" "$APPLIED_ROOT/i3-resurrect-state.py"
    cp -p -- "$ROOT/workspace_groups.py" "$APPLIED_ROOT/workspace_groups.py"
    cp -p -- "$(managed labroute-restore.sh)" "$APPLIED_ROOT/labroute-restore.sh"
    RESTORE="$APPLIED_ROOT/i3-resurrect-restore-all.sh"
fi

mkdir -p "$MOCK_BIN" "$FIXTURES" "$PROC" "$STATE_DIR" "$META_DIR" \
    "$TEST_TMP/home" "$TEST_TMP/runtime"

export HOME="$TEST_TMP/home"
export PATH="$MOCK_BIN:/usr/bin:/bin"
export XDG_RUNTIME_DIR="$TEST_TMP/runtime"
export I3_RESURRECT="$MOCK_BIN/i3-resurrect"
export I3_RESURRECT_GROUP=A
export I3_RESURRECT_GROUP_HELPER="$ROOT/tests/resurrect_group_fixture.py"
export I3_RESURRECT_STATE_DIR="$STATE_DIR"
export I3_RESURRECT_META_DIR="$META_DIR"
export I3_RESURRECT_PROC_ROOT="$PROC"
export I3_RESURRECT_GHOSTTY_HELPER="$HELPER"
export I3_RESURRECT_REMOTE_HELPERS="$TEST_TMP/remote.zsh"
export TAILSCALE_REMOTE_MODE_FILE="$TEST_TMP/proxy-required"
export I3_RESURRECT_TMUX_RESTORE="$MOCK_BIN/tmux-restore-if-empty"
export I3_RESURRECT_SAVE_TMUX=0
export I3_RESURRECT_WAIT_ATTEMPTS=1
export I3_RESURRECT_POLL_INTERVAL=0
export TEST_EVENTS="$TEST_TMP/events"
export TEST_NOTIFY="$TEST_TMP/notify"
export TEST_FIXTURES="$FIXTURES"
export TEST_TREE="$FIXTURES/tree.json"

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    exit 1
}

# Detached tmux must not inherit fd 9.
cat >"$MOCK_BIN/tmux-restore-if-empty" <<'EOF'
#!/bin/sh
if [ -e "/proc/$$/fd/9" ]; then lock=held; else lock=closed; fi
printf 'tmux-restore lock=%s\n' "$lock" >>"$TEST_EVENTS"
EOF
chmod +x "$MOCK_BIN/tmux-restore-if-empty"

# Wait for the background lab route's lock.
labroute_lock="$XDG_RUNTIME_DIR/i3-resurrect-labroute.lock"
wait_for_route() {
    local _
    for _ in $(seq 120); do
        [ -e "$labroute_lock" ] && ! flock -n "$labroute_lock" true || return 0
        sleep 0.05
    done
    return 1
}

tmux_restore_events() {
    local _
    for _ in $(seq 20); do grep -q '^tmux-restore' "$TEST_EVENTS" && break; sleep 0.05; done
    grep '^tmux-restore' "$TEST_EVENTS" || true
}

cat >"$MOCK_BIN/i3-msg" <<'EOF'
#!/usr/bin/env bash
case "$*" in
    '-t get_tree') cat "$TEST_TREE" ;;
    '-t get_workspaces') cat "$TEST_FIXTURES/workspaces.json" ;;
    '-t get_outputs') printf '%s\n' '[{"name":"eDP","active":true}]' ;;
    *kill*)
        printf '%s\n' '{"type":"root","nodes":[]}' > "$TEST_TREE"
        printf '%s\n' '[{"success":true}]' ;;
    *) printf '%s\n' '[{"success":true}]' ;;
esac
EOF

cat >"$MOCK_BIN/i3-resurrect" <<'EOF'
#!/usr/bin/python3
import json, os, pathlib, shutil, sys
with open(os.environ["TEST_EVENTS"], "a") as stream:
    stream.write("i3-resurrect " + " ".join(sys.argv[1:]) + "\n")
workspace, directory = sys.argv[3], pathlib.Path(sys.argv[5])
if sys.argv[1] == "save":
    for kind in ("layout", "programs"):
        name = f"workspace_{workspace}_{kind}.json"
        shutil.copyfile(pathlib.Path(os.environ["TEST_FIXTURES"]) / name, directory / name)
elif "--programs-only" in sys.argv:
    layout = json.loads((directory / f"workspace_{workspace}_layout.json").read_text())
    def fill(node):
        if node.get("swallows"):
            rule = node["swallows"][0]
            node.update(id=100, window=100, window_properties={
                key: value.strip("^$").replace("\\", "") for key, value in rule.items()}, swallows=[])
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            fill(child)
    fill(layout)
    programs = json.loads((directory / f"workspace_{workspace}_programs.json").read_text())
    layout.setdefault("nodes", []).extend(
        dict(id=200 + index, window=200 + index, window_properties={"class": "unlaid"})
        for index, entry in enumerate(programs)
        if not entry.get("group_launch", {}).get("mark", True))
    path = pathlib.Path(os.environ["TEST_TREE"])
    tree = json.loads(path.read_text())
    tree["nodes"].append(layout)
    path.write_text(json.dumps(tree))
EOF

cat >"$MOCK_BIN/notify-send" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$2" >>"$TEST_NOTIFY"
EOF

cat >"$MOCK_BIN/tmux" <<'EOF'
#!/bin/sh
[ "$1" = -L ] && [ "$2" = default ] && [ "$3" = list-clients ] || exit 1
printf '222\twork desk\n999\tunrelated\n'
EOF

printf '#!/bin/sh\nexit 0\n' >"$MOCK_BIN/xdotool"
chmod +x "$MOCK_BIN"/*

cat >"$I3_RESURRECT_REMOTE_HELPERS" <<'EOF'
labroute() {
  print -r -- "labroute $*" >>"$TEST_EVENTS"
  if [[ -n ${LABROUTE_TEST_HANG-} ]]; then
    sleep 5
  elif [[ -n ${LABROUTE_TEST_FAIL-} ]]; then
    print 'labroute: starting the proxy'
    print -u2 'labroute: exit node is offline; remote SSH remains blocked'
    return 1
  fi
  print 'Lab SSH route: ON'
}
EOF

add_proc() {
    local pid="$1" ppid="$2" comm="$3" dir="$4" window="$5"
    shift 5
    mkdir -p "$PROC/$pid"
    printf '%s (%s) S %s %s 0 0\n' "$pid" "$comm" "$ppid" "$ppid" >"$PROC/$pid/stat"
    printf '%s\0' "$@" >"$PROC/$pid/cmdline"
    if [ -n "$window" ]; then
        printf 'TERM=xterm-256color\0WINDOWID=%s\0' "$window" >"$PROC/$pid/environ"
    else
        : >"$PROC/$pid/environ"
    fi
    ln -s "$dir" "$PROC/$pid/cwd"
}

hpc_attach() {
    printf 'tmux has-session -t =%s 2>/dev/null || exit 1; exec tmux attach-session -t =%s' \
        "$1" "$1"
}

add_proc 100 1 ghostty "$HOME" '' ghostty
add_proc 110 100 sh "$HOME" 101 /bin/sh -c /usr/bin/zsh
add_proc 111 110 zsh /work/a 101 /usr/bin/zsh
add_proc 112 111 ssh /work/a 101 ssh -S none -o ConnectTimeout=8 -t remote.invalid "$(hpc_attach dev)"
add_proc 120 100 sh "$HOME" 101 /bin/sh -c /usr/bin/zsh
add_proc 121 120 zsh /work/b 101 /usr/bin/zsh
# shellcheck disable=SC2088
add_proc 122 121 ssh /work/b 101 ssh -t remote.invalid '~/.local/bin/zmx attach shell'
add_proc 150 100 sh "$HOME" 101 /bin/sh -c /usr/bin/zsh
add_proc 151 150 zsh /work/g 101 /usr/bin/zsh
add_proc 152 151 ssh /work/g 101 ssh -t remote.invalid "$(hpc_attach dev)"
add_proc 130 100 sh "$HOME" 102 /bin/sh -c /usr/bin/zsh
add_proc 131 130 zsh /work/c 102 /usr/bin/zsh
add_proc 140 100 sh "$HOME" 102 /bin/sh -c /usr/bin/zsh
add_proc 141 140 zsh /work/e 102 /usr/bin/zsh
add_proc 142 141 ssh /work/e 102 ssh -t remote.invalid "$(hpc_attach build)"
add_proc 200 1 ghostty /work/d '' ghostty --x11-instance-name=ghostty-ws4-1
add_proc 210 200 zsh /work/d 201 zsh
add_proc 211 210 ssh /work/d 201 ssh -t remote.invalid "$(hpc_attach logs)"
add_proc 220 200 sh "$HOME" 202 /bin/sh -c /usr/bin/zsh
add_proc 221 220 zsh /work/f 202 /usr/bin/zsh
add_proc 222 221 'tmux: client' /work/f 202 tmux attach
add_proc 520 100 sh "$HOME" 502 /bin/sh -c /usr/bin/zsh
add_proc 521 520 zsh '/work/$odd"dir' 502 /usr/bin/zsh
add_proc 610 100 sh "$HOME" 601 /bin/sh -c /usr/bin/zsh
add_proc 611 610 zsh /work/h 601 /usr/bin/zsh
add_proc 612 611 ssh /work/h 601 ssh -t remote.invalid "$(hpc_attach solo)"
add_proc 300 1 zsh /stale 101 /usr/bin/zsh
add_proc 301 300 ssh /stale 101 ssh -t remote.invalid "$(hpc_attach ghost)"
add_proc 400 1 'odd) name' / '' odd

cat >"$TEST_TREE" <<'EOF'
{"type":"root","nodes":[{"type":"output","name":"eDP","nodes":[{"type":"con","name":"content","nodes":[
 {"type":"workspace","num":3,"name":"3",
  "floating_nodes":[{"type":"floating_con","nodes":[
   {"window":102,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty"}}]}],
  "nodes":[{"type":"con","nodes":[
   {"window":101,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty"}},
   {"window":103,"window_properties":{"class":"Thunar","instance":"thunar"}}]}]},
 {"type":"workspace","num":4,"name":"4","nodes":[
  {"window":201,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty-ws4-1"}},
  {"window":202,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty-ws4-1"}}]},
 {"type":"workspace","num":5,"name":"5","nodes":[
  {"window":501,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty"}},
  {"window":502,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty"}}]},
 {"type":"workspace","num":6,"name":"6","nodes":[
  {"window":601,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty"}},
  {"window":602,"window_properties":{"class":"com.mitchellh.ghostty","instance":"ghostty"}}]}
]}]}]}
EOF

cat >"$FIXTURES/workspaces.json" <<'EOF'
[{"num":3,"name":"3","focused":true},{"num":4,"name":"4","focused":false},
 {"num":5,"name":"5","focused":false},{"num":6,"name":"6","focused":false}]
EOF

cat >"$FIXTURES/workspace_3_layout.json" <<'EOF'
{"type":"workspace","name":"3",
 "floating_nodes":[{"type":"floating_con","nodes":[
  {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty$","title":"^zsh$"}]}]}],
 "nodes":[{"type":"con","nodes":[
  {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty$","title":"^hpc\\ dev$"}]},
  {"swallows":[{"class":"^Thunar$","instance":"^thunar$","title":"^Files$"}]}]}]}
EOF
cat >"$FIXTURES/workspace_3_programs.json" <<'EOF'
[{"command":["ghostty"],"working_directory":"/work/start"},
 {"command":["thunar"],"working_directory":"/work/start"},
 {"command":["ghostty"],"working_directory":"/work/start"}]
EOF
cat >"$FIXTURES/workspace_4_layout.json" <<'EOF'
{"type":"workspace","name":"4","nodes":[
 {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty\\-ws4\\-1$"}]},
 {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty\\-ws4\\-1$"}]}]}
EOF
cat >"$FIXTURES/workspace_4_programs.json" <<'EOF'
[{"command":["ghostty"],"working_directory":"/work/d"},
 {"command":["ghostty"],"working_directory":"/work/d"}]
EOF
cat >"$FIXTURES/workspace_5_layout.json" <<'EOF'
{"type":"workspace","name":"5","nodes":[
 {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty$"}]},
 {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty$"}]}]}
EOF
cat >"$FIXTURES/workspace_5_programs.json" <<'EOF'
[{"command":["ghostty"],"working_directory":"/work/start"},
 {"command":["ghostty"],"working_directory":"/srv/x"}]
EOF
cat >"$FIXTURES/workspace_6_layout.json" <<'EOF'
{"type":"workspace","name":"6","nodes":[
 {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty$"}]},
 {"swallows":[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty$"}]}]}
EOF
cat >"$FIXTURES/workspace_6_programs.json" <<'EOF'
[{"command":["ghostty"],"working_directory":"/work/start"}]
EOF

assert_json() {
    local label="$1" filter="$2" file="$3" expected="$4" actual
    actual="$(jq -c "$filter" "$file")"
    [ "$actual" = "$(jq -c . <<<"$expected")" ] || fail "$label: $actual"
}

run_restore() {
    local expected="$1"
    local status=0

    : >"$TEST_EVENTS"
    : >"$TEST_NOTIFY"
    bash "$RESTORE" 2>"$TEST_TMP/restore-stderr" || status="$?"
    [ "$status" -eq "$expected" ] ||
        fail "restore exited $status; expected $expected: $(cat "$TEST_TMP/restore-stderr")"
}

printf 'not json' | /usr/bin/python3 "$HELPER" | grep -Fqx '[]' ||
    fail 'the helper did not fall back to [] on unreadable input'

printf '%s\n' '[
 {"workspace":"3","window_id":"101","cwd":"/work/a",
  "sessions":[{"kind":"tmux","name":"dev"},{"kind":"zmx","name":"shell"}]},
 {"workspace":"3","window_id":"102","cwd":"/work/e","sessions":[{"kind":"tmux","name":"build"}]},
 {"workspace":"4","window_id":"201","cwd":"/work/d","sessions":[{"kind":"tmux","name":"logs"}]},
 {"workspace":"4","window_id":"202","cwd":"/work/f","sessions":[{"kind":"local-tmux","name":"work desk"}]},
 {"workspace":"5","window_id":"501","cwd":null,"sessions":[]},
 {"workspace":"5","window_id":"502","cwd":"/work/$odd\"dir","sessions":[]},
 {"workspace":"6","window_id":"601","cwd":"/work/h","sessions":[{"kind":"tmux","name":"solo"}]},
 {"workspace":"6","window_id":"602","cwd":null,"sessions":[]}]' >"$TEST_TMP/expected-state.json"
/usr/bin/python3 "$HELPER" <"$TEST_TREE" >"$TEST_TMP/state.json"
assert_json 'captured Ghostty state' . "$TEST_TMP/state.json" "$(cat "$TEST_TMP/expected-state.json")"

: >"$TAILSCALE_REMOTE_MODE_FILE"
: >"$TEST_EVENTS"
bash "$SAVE" 2>"$TEST_TMP/save-stderr" ||
    fail "save failed: $(cat "$TEST_TMP/save-stderr")"

resolve_generation() {
    local resolved
    resolved="$(/usr/bin/python3 "$(managed i3-resurrect-state.py)" resolve \
        "$I3_RESURRECT_STATE_DIR" "$I3_RESURRECT_META_DIR")"
    STATE_DIR="$(jq -r '.[0]' <<< "$resolved")"
    META_DIR="$(jq -r '.[1]' <<< "$resolved")"
}
resolve_generation

assert_json 'workspace 3 programs' . "$STATE_DIR/workspace_3_programs.json" '[
 {"command":["ghostty","--working-directory=/work/a","--x11-instance-name=ghostty-ws3-1",
   "--initial-command=env I3_RESURRECT_REMOTE_SESSION=tmux:dev zsh"],"working_directory":"/work/a"},
 {"command":["thunar"],"working_directory":"/work/start"},
 {"command":["ghostty","--working-directory=/work/e","--x11-instance-name=ghostty-ws3-2",
   "--initial-command=env I3_RESURRECT_REMOTE_SESSION=tmux:build zsh"],"working_directory":"/work/e"}]'
assert_json 'workspace 3 tiled placeholder' '.nodes[0].nodes[0].swallows' \
    "$STATE_DIR/workspace_3_layout.json" \
    '[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty-ws3-1$"}]'
assert_json 'workspace 3 floating placeholder' '.floating_nodes[0].nodes[0].swallows' \
    "$STATE_DIR/workspace_3_layout.json" \
    '[{"class":"^com\\.mitchellh\\.ghostty$","instance":"^ghostty-ws3-2$"}]'
assert_json 'workspace 3 other placeholder' '.nodes[0].nodes[1].swallows' \
    "$STATE_DIR/workspace_3_layout.json" \
    '[{"class":"^Thunar$","instance":"^thunar$","title":"^Files$"}]'
assert_json 'workspace 4 programs' . "$STATE_DIR/workspace_4_programs.json" '[
 {"command":["ghostty","--working-directory=/work/d","--x11-instance-name=ghostty-ws4-1",
   "--initial-command=env I3_RESURRECT_REMOTE_SESSION=tmux:logs zsh"],"working_directory":"/work/d"},
 {"command":["ghostty","--working-directory=/work/f","--x11-instance-name=ghostty-ws4-2",
   "--initial-command=env I3_RESURRECT_LOCAL_TMUX=d29yayBkZXNr zsh"],
  "working_directory":"/work/f"}]'
assert_json 'workspace 4 placeholders' '[.nodes[].swallows[0].instance]' \
    "$STATE_DIR/workspace_4_layout.json" '["^ghostty-ws4-1$","^ghostty-ws4-2$"]'
assert_json 'workspace 5 programs' . "$STATE_DIR/workspace_5_programs.json" '[
 {"command":["ghostty","--working-directory=/work/start","--x11-instance-name=ghostty-ws5-1"],
  "working_directory":"/work/start"},
 {"command":["ghostty","--working-directory=/srv/x","--x11-instance-name=ghostty-ws5-2"],
  "working_directory":"/srv/x"}]'
assert_json 'workspace 6 programs' . "$STATE_DIR/workspace_6_programs.json" \
    '[{"command":["ghostty"],"working_directory":"/work/start"}]'
assert_json 'workspace 6 placeholders' '[.nodes[].swallows[0]]' \
    "$STATE_DIR/workspace_6_layout.json" \
    '[{"class":"^com\\.mitchellh\\.ghostty$"},{"class":"^com\\.mitchellh\\.ghostty$"}]'
[ "$(cat "$META_DIR/labroute.txt")" = on ] ||
    fail 'the save did not record the lab route as on'

export TEST_TREE="$FIXTURES/empty-tree.json"
printf '%s\n' '{"type":"root","nodes":[]}' >"$TEST_TREE"

run_restore 0
wait_for_route || fail 'the lab route never finished'
grep -Fqx 'labroute on' "$TEST_EVENTS" || fail 'the restore did not bring a saved lab route back'
grep -Fqx 'Restore complete.' "$TEST_NOTIFY" ||
    fail "the restore did not report success: $(cat "$TEST_NOTIFY")"
grep -Fqx 'Reattach by hand: hpc solo, hpcz shell' "$TEST_NOTIFY" ||
    fail "the restore listed the wrong sessions to reattach: $(cat "$TEST_NOTIFY")"
grep -Fqx "Local tmux attach requested (unverified): ta 'work desk'" "$TEST_NOTIFY" ||
    fail "the restore did not request the saved local session: $(cat "$TEST_NOTIFY")"
grep -Fqx 'Group A workspaces: 3→3, 4→4, 5→5, 6→6' "$TEST_NOTIFY" ||
    fail "the restore moved workspaces off their saved slots: $(cat "$TEST_NOTIFY")"
grep -Fqx 'Opened without the saved layout: 6' "$TEST_NOTIFY" ||
    fail "a workspace with unpaired placeholders kept its layout: $(cat "$TEST_NOTIFY")"
[ "$(tmux_restore_events)" = 'tmux-restore lock=closed' ] ||
    fail "a saved local tmux attach did not start one tmux restore without the lock: $(tmux_restore_events)"

# A failed or hung route is notified without delaying windows or tmux.
export LABROUTE_TEST_FAIL=1
printf '%s\n' '{"type":"root","nodes":[]}' >"$TEST_TREE"
run_restore 0
wait_for_route || fail 'the failed lab route never finished'
unset LABROUTE_TEST_FAIL
grep -q -F -- '--programs-only' "$TEST_EVENTS" || fail 'windows waited for a failed lab route'
[ "$(tmux_restore_events)" = 'tmux-restore lock=closed' ] || fail 'a failed lab route stopped the tmux restore'
reason='labroute: exit node is offline; remote SSH remains blocked'
grep -Fqx "Lab route not restored: $reason" "$TEST_NOTIFY" ||
    fail "a failed lab route was not in the notification: $(cat "$TEST_NOTIFY")"

export LABROUTE_TEST_HANG=1 I3_RESURRECT_LABROUTE_TIMEOUT=3
printf '%s\n' '{"type":"root","nodes":[]}' >"$TEST_TREE"
run_restore 0
! flock -n "$labroute_lock" true || fail 'remote windows had no lock to wait on while the route came up'
wait_for_route || fail 'the hung lab route was not stopped'
unset LABROUTE_TEST_HANG I3_RESURRECT_LABROUTE_TIMEOUT
grep -Fqx 'Lab route not restored: labroute on timed out after 3s' "$TEST_NOTIFY" ||
    fail "a hung lab route did not time out: $(cat "$TEST_NOTIFY")"

rm -f "$TAILSCALE_REMOTE_MODE_FILE"
export TEST_TREE="$FIXTURES/tree.json"
bash "$SAVE" 2>"$TEST_TMP/save-stderr" ||
    fail "save failed: $(cat "$TEST_TMP/save-stderr")"
resolve_generation
[ "$(cat "$META_DIR/labroute.txt")" = off ] ||
    fail 'the save did not record the lab route as off'
export TEST_TREE="$FIXTURES/empty-tree.json"
run_restore 0
! grep -q '^labroute' "$TEST_EVENTS" ||
    fail 'the restore touched a lab route that was off at save time'

printf 'PASS: Ghostty sessions and the lab route survive save and restore\n'
