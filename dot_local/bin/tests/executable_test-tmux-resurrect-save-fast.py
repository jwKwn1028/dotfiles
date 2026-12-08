#!/usr/bin/env python3
"""Test fast save parity and fallback."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

BIN = Path(__file__).resolve().parent.parent
FAST = BIN / "executable_tmux-resurrect-save-fast"
if not FAST.exists():
    FAST = BIN / "tmux-resurrect-save-fast"
PLUGIN = Path.home() / ".tmux/plugins/tmux-resurrect"
TMUX = shutil.which("tmux")
if not TMUX or not (PLUGIN / "scripts/save.sh").is_file():
    print("SKIP: tmux and tmux-resurrect are required")
    sys.exit(0)


def fail(message):
    print(f"FAIL: {message}", file=sys.stderr)
    sys.exit(1)


with tempfile.TemporaryDirectory(prefix="resurrect-save-fast-") as directory:
    root = Path(directory)
    socket = root / "tmux.sock"
    env = {key: value for key, value in os.environ.items() if key not in ("TMUX", "TMUX_PANE")}
    env.update(TMUX=f"{socket},0,0", TERM="xterm-256color")

    def tmux(*args):
        return subprocess.run([TMUX, "-S", str(socket), "-f", "/dev/null", *args], env=env,
                              capture_output=True, text=True, check=True).stdout

    def save(script, name, home=None):
        saved = root / name
        tmux("set", "-g", "@resurrect-dir", str(saved))
        # Set HOME in the server's shell.
        prefix = f"HOME={shlex.quote(str(home))} " if home else ""
        subprocess.run([TMUX, "-S", str(socket), "run-shell", f"{prefix}bash {shlex.quote(str(script))} quiet"],
                       env=env, check=True)
        return (saved / "last").read_text()

    try:
        tmux("new-session", "-d", "-s", "work", "-x", "120", "-y", "30", "sh -c 'sleep 300; :'")
        tmux("new-window", "-d", "-t", "work:", "sh -c \"python3 -c 'import time; time.sleep(300)' x 'two  words'; :\"")
        tmux("split-window", "-d", "-t", "work:1", "sh")
        expected = save(PLUGIN / "scripts/save.sh", "plugin")
        got = save(FAST, "fast")
        if got != expected:
            fail(f"save differs from the plugin's:\n{expected}\n---\n{got}")
        if "\t:sleep 300\n" not in got or "x two  words" not in got:
            fail(f"commands missing from the save:\n{got}")

        tmux("set", "-g", "@resurrect-save-command-strategy", "linux_procfs")
        if save(FAST, "fast-procfs") != save(PLUGIN / "scripts/save.sh", "plugin-procfs"):
            fail("linux_procfs strategy: save differs from the plugin's")
        tmux("set", "-gu", "@resurrect-save-command-strategy")

        # Keep one record for multiple children.
        tmux("new-session", "-d", "-s", "misc", "sh -c 'sleep 302 & sleep 303; :'")
        lines = [line.split("\t") for line in save(FAST, "two-children").splitlines() if line.startswith("pane")]
        if any(len(fields) != 11 for fields in lines) or ":sleep 302" not in [fields[10] for fields in lines]:
            fail(f"a pane with two children broke the save: {lines}")

        home = root / "home"
        for folder in ("scripts", "save_command_strategies"):
            shutil.copytree(PLUGIN / folder, home / ".tmux/plugins/tmux-resurrect" / folder)
        changed = home / ".tmux/plugins/tmux-resurrect/scripts/save.sh"
        text = changed.read_text().splitlines(keepends=True)
        text[1] = f'touch {root / "unpinned-ran"}\n'  # The fast path strips line 2.
        changed.write_text("".join(text))
        save(FAST, "unpinned", home=home)
        if not (root / "unpinned-ran").exists():
            fail("an unpinned save.sh was not run as it is")
    finally:
        subprocess.run([TMUX, "-S", str(socket), "kill-server"], env=env, capture_output=True)

print("PASS: the fast save matches the plugin's, keeps other strategies, and runs unpinned plugins as is")
