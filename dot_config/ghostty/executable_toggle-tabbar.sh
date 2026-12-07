#!/usr/bin/env bash
# Toggle the tab-bar include and reload Ghostty with SIGUSR2 (Alt+Shift+T).
set -euo pipefail

state="${XDG_CONFIG_HOME:-$HOME/.config}/ghostty/tabbar-state.conf"

if grep -q never "$state" 2>/dev/null; then
	printf 'window-show-tab-bar = auto\n' >"$state"
else
	printf 'window-show-tab-bar = never\n' >"$state"
fi

# Absent when no terminal is open; not an error worth a nonzero exit.
pkill -USR2 -x ghostty || true

# The reload clears tmux mode; restore it.
sleep 0.3
win=$(xdotool getactivewindow 2>/dev/null || true)
if [[ -n $win && $(xprop -id "$win" WM_CLASS 2>/dev/null) == *com.mitchellh.ghostty* ]]; then
	if [[ $(tmux list-clients -F '#{client_flags}' 2>/dev/null) == *focused* ]] ||
		python3 -c '
import os, pathlib, sys
w = sys.argv[1].encode()
for p in os.listdir("/proc"):
    if not p.isdigit(): continue
    try:
        if b"WINDOWID=" + w not in pathlib.Path(f"/proc/{p}/environ").read_bytes().split(b"\0"): continue
        cmd = b" ".join(pathlib.Path(f"/proc/{p}/cmdline").read_bytes().split(b"\0"))
        if b"ssh " in cmd and b"tmux attach" in cmd: sys.exit(0)
    except OSError: pass
sys.exit(1)
' "$win" 2>/dev/null; then
		"$HOME/.local/bin/ghostty-tmux-mode" on
	fi
fi
