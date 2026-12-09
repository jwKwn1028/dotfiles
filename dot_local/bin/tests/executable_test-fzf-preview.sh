#!/usr/bin/env bash
# Tests bounded previews and complete tabular records.

set -euo pipefail

ROOT="$(readlink -f "$(dirname "$(readlink -f "$0")")/../../..")"
PREVIEW="$ROOT/dot_local/bin/executable_fzf-preview"
[ -r "$PREVIEW" ] || PREVIEW="$HOME/.local/bin/fzf-preview"
MAX=4194304

TEST_TMP="$(mktemp -d)"
trap 'rm -rf -- "$TEST_TMP"' EXIT
export PREVIEW_LOG="$TEST_TMP/log"
export PREVIEW_INPUT="$TEST_TMP/vd-input"
fail() {
    echo "FAIL: $1" >&2
    sed 's/^/  | /' "$PREVIEW_LOG" >&2
    exit 1
}

# Stubs log byte counts and retain vd's streamed input for record checks.
mkdir "$TEST_TMP/bin" "$TEST_TMP/min"
cat >"$TEST_TMP/bin/vd" <<'SH'
#!/bin/sh
args=$*
for arg; do last=$arg; done
if [ "$last" = - ]; then
    cat >"$PREVIEW_INPUT"
    set -- $(wc -lc <"$PREVIEW_INPUT")
    input="lines=$1 bytes=$2"
else
    input=whole
fi
printf 'vd %s %s\n' "$args" "$input" >>"$PREVIEW_LOG"
printf 'vd output\n'
SH
cat >"$TEST_TMP/bin/bat" <<'SH'
#!/bin/sh
args=$*
set -- $(wc -lc)
printf 'bat %s lines=%s bytes=%s\n' "$args" "$1" "$2" >>"$PREVIEW_LOG"
SH
chmod +x "$TEST_TMP/bin/vd" "$TEST_TMP/bin/bat"
for tool in head tr; do ln -s "$(command -v "$tool")" "$TEST_TMP/min/$tool"; done

cd "$TEST_TMP"
seq 1 100000 | awk 'BEGIN { print "id,name" } { print $1 ",name " $1 }' >big.csv
awk 'BEGIN { s = sprintf("%30000s", ""); gsub(/ /, "x", s)
             for (i = 1; i <= 300; i++) printf "{\"id\":%d,\"text\":\"%s\"}\n", i, s }' >'Long Lines.JSONL'
printf '1\n%*s12345\n' "$((MAX - 3))" '' >cut.jsonl
printf 'id,name\n1,first\n2,"before\n%*safter"\n3,last\n' "$MAX" '' >cut.csv
printf '%s' '{"id":7}' >final.ndjson
awk 'BEGIN { print "id\tname"; for (i=0; i<210; i++) print ""; print "1\tpast blanks" }' >blanks.tsv
awk 'BEGIN { print "id,name"; for (i=0; i<300; i++) print "# comment"; print "1,past comments" }' >comments.csv
awk 'BEGIN { printf "["; for (i = 0; i < 400000; i++) printf "%s{\"id\":%d}", (i ? "," : ""), i; print "]" }' >big.json
printf '{"a": 1}\n' >small.json
: >empty.csv
seq 1 1000 >notes.txt

preview() {
    : >"$PREVIEW_LOG"
    : >"$PREVIEW_INPUT"
    PATH="$TEST_TMP/bin:$PATH" timeout 10 sh "$PREVIEW" "$1" >/dev/null || fail "preview of $1 failed"
}

preview big.csv
grep -qx 'vd --batch -f csv -o - - lines=201 bytes=[0-9]*' "$PREVIEW_LOG" || fail 'vd did not get just the CSV header and 200 rows'
preview 'Long Lines.JSONL'
grep -qx 'vd --batch -f jsonl -o - - lines=[0-9]* bytes=[0-9]*' "$PREVIEW_LOG" || fail 'long JSONL did not reach vd'
bytes=$(wc -c <"$PREVIEW_INPUT")
(( bytes > 0 && bytes <= MAX )) || fail 'long JSONL lines were not capped by size'
preview cut.jsonl
cmp -s <(printf '1\n') "$PREVIEW_INPUT" || fail 'vd received a partial JSONL number'
preview cut.csv
grep -q '^1,first' "$PREVIEW_INPUT" || fail 'the complete CSV record was lost'
grep -q '^[23],' "$PREVIEW_INPUT" && fail 'vd received a cut CSV record or a row after the cap'
preview final.ndjson
grep -qxF '{"id":7}' "$PREVIEW_INPUT" || fail 'the final NDJSON record without a newline was lost'
preview blanks.tsv
grep -qxF $'1\tpast blanks' "$PREVIEW_INPUT" || fail 'blank TSV lines used up the row limit'
preview comments.csv
grep -q '^1,past comments' "$PREVIEW_INPUT" || fail 'CSV comments used up the row limit'
preview small.json
grep -qxF 'vd --batch -o - -- small.json whole' "$PREVIEW_LOG" || fail 'a small JSON file did not go to vd whole'
preview big.json
grep -q '^vd' "$PREVIEW_LOG" && fail 'a JSON file over the cap went to vd'
grep -qxF "bat --file-name=big.json --color=always --style=numbers --line-range=:500 lines=0 bytes=$MAX" "$PREVIEW_LOG" ||
    fail 'a one-line JSON file over the cap was not capped for bat'
preview empty.csv
preview notes.txt
grep -q '^bat --file-name=notes.txt .*--line-range=:500 lines=1000 ' "$PREVIEW_LOG" || fail 'plain text did not go to bat'
[ "$(PATH="$TEST_TMP/min" /bin/sh "$PREVIEW" notes.txt | wc -l)" = 500 ] || fail 'without bat, plain text did not stop at 500 lines'

# The bounded preview shows what a full vd load shows.
if command -v vd >/dev/null 2>&1; then
    seq 1 1000 | awk 'BEGIN { print "id,name" } { print $1 ",name " $1 }' >rows.csv
    seq 1 1000 | awk '{ printf "{\"id\":%d,\"name\":\"n%d\"}\n", $1, $1 }' >rows.jsonl
    for file in rows.csv rows.jsonl blanks.tsv comments.csv final.ndjson; do
        [ "$(sh "$PREVIEW" "$file")" = "$(vd --batch -o - -- "$file" 2>/dev/null | sed -n '1,200p')" ] ||
            fail "the bounded $file preview differs from a full vd load"
    done
fi

echo 'PASS: fzf-preview caps vd and bat input'
