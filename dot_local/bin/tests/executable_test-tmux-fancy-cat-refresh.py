#!/usr/bin/env python3
"""Showing a fancy-cat pane sends it SIGWINCH."""

import fcntl
import os
from pathlib import Path
import pty
import shutil
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "dot_tmux.conf"
if not CONFIG.exists():
    CONFIG = Path.home() / ".tmux.conf"
# pkill -x matches a script by its file name.
VIEWER = "#!/bin/sh\ntrap 'echo x >> \"$1\"' WINCH\nwhile :; do sleep 0.05; done\n"


@unittest.skipUnless(shutil.which("tmux") and shutil.which("pkill"), "tmux or pkill is not installed")
class FancyCatRefreshTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        hooks = [line.strip() for line in CONFIG.read_text().splitlines()
                 if "fancy_cat" in line and not line.lstrip().startswith("#")]
        self.assertGreaterEqual(len(hooks), 5, hooks)
        (self.root / "tmux.conf").write_text("set -g status off\n" + "\n".join(hooks) + "\n")
        self.viewer = self.root / "fancy-cat"
        self.viewer.write_text(VIEWER)
        self.viewer.chmod(0o755)
        self.env = {key: value for key, value in os.environ.items() if key not in ("TMUX", "TMUX_PANE")}
        self.env.update(TERM="xterm-256color", SHELL="/bin/sh")
        self.socket = str(self.root / "tmux.sock")
        self.addCleanup(self.tmux, "kill-server", check=False)
        self.tmux("-f", str(self.root / "tmux.conf"), "new-session", "-d", "-s", "a", "-x", "80", "-y", "24", "sleep 60")
        self.tmux("new-window", "-d", "-t", "a:1", self.command("v1"))
        self.tmux("split-window", "-d", "-h", "-t", "a:1.0", self.command("v2"))
        self.tmux("new-window", "-d", "-t", "a:2", self.command("v3"))
        self.tmux("new-session", "-d", "-s", "b", "-x", "80", "-y", "24", self.command("v4"))
        self.attach("a")
        time.sleep(0.5)

    def command(self, name):
        return f"exec {self.viewer} {self.root / name}"

    def tmux(self, *arguments, check=True):
        return subprocess.run(["tmux", "-S", self.socket, *arguments], env=self.env,
                              capture_output=True, text=True, check=check).stdout

    def attach(self, session):
        clients = len(self.tmux("list-clients").splitlines())
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        client = subprocess.Popen(["tmux", "-S", self.socket, "attach", "-t", session], env=self.env,
                                  stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)

        def drain():
            try:
                while os.read(master, 65536):
                    pass
            except OSError:
                pass

        threading.Thread(target=drain, daemon=True).start()
        self.addCleanup(os.close, master)
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        deadline = time.monotonic() + 5
        while len(self.tmux("list-clients").splitlines()) <= clients:
            self.assertLess(time.monotonic(), deadline, "the client did not attach")
            time.sleep(0.05)

    def counts(self):
        return {name: len((self.root / name).read_text().splitlines()) if (self.root / name).exists() else 0
                for name in ("v1", "v2", "v3", "v4")}

    def expect(self, action, **delta):
        before = self.counts()
        action()
        want = {name: before[name] + delta.get(name, 0) for name in before}
        deadline = time.monotonic() + 3
        while self.counts() != want and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)  # Late or repeated signals.
        self.assertEqual(self.counts(), want)

    def test_showing_a_window_signals_each_of_its_viewers_once(self):
        self.expect(lambda: self.tmux("select-window", "-t", "a:1"), v1=1, v2=1)
        self.expect(lambda: self.tmux("set-hook", "-R", "session-window-changed"))
        self.expect(lambda: self.tmux("select-window", "-t", "a:2"), v3=1)
        self.expect(lambda: self.tmux("select-window", "-t", "a:1"), v1=1, v2=1)

    def test_unzooming_signals_the_pane_it_shows(self):
        self.expect(lambda: self.tmux("select-window", "-t", "a:1"), v1=1, v2=1)
        self.tmux("resize-pane", "-Z", "-t", "a:1.0")
        time.sleep(0.5)
        before = self.counts()
        self.tmux("resize-pane", "-Z", "-t", "a:1.0")
        deadline = time.monotonic() + 3
        while self.counts()["v2"] == before["v2"]:
            self.assertLess(time.monotonic(), deadline, "unzooming did not signal the hidden split")
            time.sleep(0.05)

    def test_switching_session_and_attaching_signal_the_shown_window(self):
        self.expect(lambda: self.tmux("switch-client", "-t", "b"), v4=1)
        self.expect(lambda: self.attach("b"), v4=1)


if __name__ == "__main__":
    unittest.main()
