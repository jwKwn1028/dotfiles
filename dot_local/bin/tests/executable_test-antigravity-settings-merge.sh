#!/usr/bin/env bash
# Tests private_dot_gemini/private_antigravity-cli/modify_private_settings.json.

set -euo pipefail

SOURCE_ROOT="$(readlink -f "$(dirname "$(readlink -f "$0")")/../../..")"
REL="private_dot_gemini/private_antigravity-cli/modify_private_settings.json"
MERGE="$SOURCE_ROOT/$REL"
[ -r "$MERGE" ] || MERGE="$(chezmoi source-path 2>/dev/null || true)/$REL"
if [ ! -r "$MERGE" ]; then
    echo "SKIP: the chezmoi source directory is unavailable from the applied tree"
    exit 0
fi

TEST_TMP="$(mktemp -d)"
trap 'rm -rf -- "$TEST_TMP"' EXIT
SUBJECT="$TEST_TMP/modify"
cp -p -- "$MERGE" "$SUBJECT"
chmod +x "$SUBJECT"

IN="$TEST_TMP/in"
OUT="$TEST_TMP/out"
ERR="$TEST_TMP/err"
RC=0

fail() {
    echo "FAIL: $1" >&2
    [ -s "$ERR" ] && sed 's/^/      stderr: /' "$ERR" >&2
    exit 1
}

run() {
    RC=0
    "$SUBJECT" <"$IN" >"$OUT" 2>"$ERR" || RC=$?
}

jchk() {
    python3 - "$OUT" "$1" <<'PY' || fail "$2"
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
sys.exit(0 if eval(" ".join(sys.argv[2].split()), {"d": d}) else 1)
PY
}

MODEL='Gemini 4 Carbon (High)'

: >"$IN"
run
[ "$RC" = 0 ] || fail "empty input exited $RC"
jchk "d == {'model': '$MODEL'}" 'empty input did not produce the managed model'
[ "$(tail -c1 "$OUT" | od -An -c | tr -d ' \n')" = '\n' ] || fail 'missing trailing newline'

printf '   \n  \n' >"$IN"
run
[ "$RC" = 0 ] || fail "whitespace input exited $RC"
jchk "d == {'model': '$MODEL'}" 'whitespace input did not produce the managed model'

for bad in '{"model": ' 'not json' '{"a": 1,}' '[]' '"str"' '3' 'null' 'true' $'{"a": "\xff"}'; do
    printf '%s' "$bad" >"$IN"
    run
    [ "$RC" = 0 ] || fail "invalid settings ($bad) exited $RC"
    cmp -s "$IN" "$OUT" || fail "invalid settings ($bad) were modified"
    grep -q 'leaving them unchanged' "$ERR" || fail "invalid settings ($bad) gave no warning"
    grep -q 'Traceback' "$ERR" && fail "invalid settings ($bad) crashed"
done

cat >"$IN" <<'EOF'
{
  "$schema": "https://antigravity.google/schemas/v1/settings.json",
  "agentMode": "auto",
  "colorScheme": "tokyo night",
  "permissions": {"allow": ["command(git status)"]},
  "trustedWorkspaces": ["/home/user/project"],
  "statusLine": {"command": "~/bin/statusline"},
  "gcp": {"project": "demo-project", "location": "global"},
  "note": "한국어",
  "model": "Gemini 4 Neon (Medium)"
}
EOF
run
[ "$RC" = 0 ] || fail "populated settings exited $RC"
jchk "d['model'] == '$MODEL'" 'stale model was not replaced'
# shellcheck disable=SC2016
jchk 'd["$schema"].endswith("/settings.json") and d["agentMode"] == "auto"
    and d["colorScheme"] == "tokyo night"
    and d["permissions"]["allow"] == ["command(git status)"]
    and d["trustedWorkspaces"] == ["/home/user/project"]
    and d["statusLine"]["command"] == "~/bin/statusline"
    and d["gcp"]["project"] == "demo-project"
    and d["note"] == "한국어"' 'live keys were dropped or mangled'
grep -q $'\xed\x95\x9c' "$OUT" || fail 'non-ASCII was escaped'

cp -- "$OUT" "$IN"
run
cmp -s "$IN" "$OUT" || fail 'rewrite is not a fixed point'

for shape in '"model": null' '"model": 7' '"model": {}' '"colorScheme": "dark"'; do
    printf '{%s, "notifications": true}\n' "$shape" >"$IN"
    run
    jchk "d['model'] == '$MODEL' and d['notifications'] is True" "$shape failed"
done

printf '{\r\n    "model": "%s",\r\n    "keep":   1\r\n}\r\n' "$MODEL" >"$IN"
run
cmp -s "$IN" "$OUT" || fail 'matching input was reformatted'

echo 'PASS: Antigravity settings merge sets model, keeps live keys, passes bad input through'
