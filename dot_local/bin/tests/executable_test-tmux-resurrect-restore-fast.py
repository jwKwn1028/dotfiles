#!/usr/bin/env python3
"""Test pane indexes, scrollback replay and cleanup."""

import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

BIN = Path(__file__).resolve().parent.parent
FAST = BIN / "executable_tmux-resurrect-restore-fast"
if not FAST.exists():
    FAST = BIN / "tmux-resurrect-restore-fast"
PLUGIN = Path.home() / ".tmux/plugins/tmux-resurrect/scripts"
TMUX = shutil.which("tmux")
if not TMUX or not (PLUGIN / "restore.sh").is_file():
    print("SKIP: tmux and tmux-resurrect are required")
    sys.exit(0)
pins = re.findall(r"^([0-9a-f]{64})  ([\w-]+\.sh)$", FAST.read_text(), re.M)
if not pins or any(not (PLUGIN / name).is_file() or hashlib.sha256((PLUGIN / name).read_bytes()).hexdigest() != digest
                   for digest, name in pins):
    print("SKIP: tmux-resurrect differs from the pinned version, so the plugin runs as is")
    sys.exit(0)


def fail(message):
    print(f"FAIL: {message}", file=sys.stderr)
    sys.exit(1)


with tempfile.TemporaryDirectory(prefix="resurrect-restore-fast-") as directory:
    root = Path(directory)
    conf = root / "tmux.conf"
    conf.write_text("set -g base-index 1\nset -g pane-base-index 1\nset -g default-shell /bin/sh\n")
    sockets = []

    def server(name, saved, contents=False):
        socket = root / f"{name}.sock"
        sockets.append(socket)
        env = {key: value for key, value in os.environ.items() if key not in ("TMUX", "TMUX_PANE")}
        env.update(TMUX=f"{socket},0,0", TERM="xterm-256color")

        def tmux(*args):
            return subprocess.run([TMUX, "-S", str(socket), *args], env=env, capture_output=True, text=True).stdout

        tmux("-f", str(conf), "new-session", "-d", "-s", "s", "-x", "120", "-y", "30", "/bin/sh")
        for option, value in (("@resurrect-dir", str(saved)), ("@resurrect-processes", "false"),
                              ("@resurrect-capture-pane-contents", "on" if contents else "off")):
            tmux("set", "-g", option, value)
        return tmux

    def save(tmux):
        tmux("run-shell", shlex.quote(str(PLUGIN / "save.sh")) + " quiet")
        tmux("kill-server")

    def restore(tmux):
        tmux("run-shell", f"bash {shlex.quote(str(FAST))}")

    try:
        # Restore into a live window with a local pane-base-index.
        saved = root / "base"
        tmux = server("base-save", saved)
        tmux("set", "-w", "-t", "=s:1", "pane-base-index", "0")
        tmux("split-window", "-t", "=s:1", "/bin/sh")
        tmux("split-window", "-t", "=s:1", "/bin/sh")
        save(tmux)
        tmux = server("base-restore", saved)
        tmux("set", "-w", "-t", "=s:1", "pane-base-index", "0")
        tmux("new-session", "-d", "-s", "other", "/bin/sh")
        restore(tmux)
        panes = tmux("list-panes", "-t", "=s:1", "-F", "#{pane_index}").split()
        if panes != ["0", "1", "2"]:
            fail(f"a pane went missing in a window with its own pane-base-index: {panes}")
        tmux("kill-server")

        # Delay pane startup to exercise replay cleanup.
        saved = root / "scrollback"
        tmux = server("scrollback-save", saved, contents=True)
        for index in (1, 2, 3):
            if index > 1:
                tmux("split-window", "-t", "=s:1", "/bin/sh")
            tmux("send-keys", "-t", f"=s:1.{index}", f"echo MARK-{index}", "Enter")
        time.sleep(0.5)
        save(tmux)
        slow = root / "slow-shell"
        slow.write_text('#!/bin/sh\nsleep 0.4\nexec /bin/sh "$@"\n')
        slow.chmod(0o755)
        tmux = server("scrollback-restore", saved, contents=True)
        tmux("set", "-g", "default-shell", str(slow))
        tmux("new-session", "-d", "-s", "0", "/bin/sh")
        tmux("kill-session", "-t", "=s")  # Leave only the placeholder.
        restore(tmux)
        deadline = time.monotonic() + 5
        shown = []
        while time.monotonic() < deadline:
            shown = [f"MARK-{index}" in tmux("capture-pane", "-p", "-S", "-", "-t", f"=s:1.{index}")
                     for index in (1, 2, 3)]
            if all(shown):
                break
            time.sleep(0.1)
        if not all(shown):
            fail(f"slow panes lost their saved scrollback: {shown}")
        left = list((saved / "restore/pane_contents").glob("*"))
        if left:
            fail(f"scrollback files left after the panes read them: {[path.name for path in left]}")
        tmux("kill-server")

        tmux = server("scrollback-warm", saved, contents=True)
        for _ in range(2):
            tmux("split-window", "-t", "=s:1", "/bin/sh")
        restore(tmux)
        left = sorted(path.name for path in (saved / "restore/pane_contents").glob("*"))
        if left:
            fail(f"unused scrollback files left for existing panes: {left}")
    finally:
        for socket in sockets:
            subprocess.run([TMUX, "-S", str(socket), "kill-server"], capture_output=True)

print("PASS: restore keeps pane indexes and slow scrollback replay, and cleans up unused archives")
