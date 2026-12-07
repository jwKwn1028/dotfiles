#!/usr/bin/env python3
"""tmux-resurrect-autosave serializes saves and avoids same-second self-deletion."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parent.parent
AUTOSAVE = BIN / "executable_tmux-resurrect-autosave"
FAST = BIN / "executable_tmux-resurrect-restore-fast"
if not AUTOSAVE.exists():
    AUTOSAVE = BIN / "tmux-resurrect-autosave"
    FAST = BIN / "tmux-resurrect-restore-fast"
TMUX = shutil.which("tmux")
ZSH = shutil.which("zsh")
if not TMUX or not ZSH:
    print("SKIP: tmux and zsh are required")
    sys.exit(0)


class AutosaveRaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-autosave-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.saved = self.root / "resurrect"
        self.saved.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.sock = self.root / "tmux.sock"
        self.log = self.root / "save.log"
        self.active = self.root / "active"

        (self.bin_dir / "tmux").write_text(
            f"#!/bin/sh\nexec '{TMUX}' -S '{self.sock}' \"$@\"\n"
        )
        (self.bin_dir / "systemctl").write_text(
            "#!/bin/sh\n"
            "if [ \"${1-}\" = --user ]; then\n"
            "  printf '%s\\n' \"${MOCK_USER_STATE:-running}\"\n"
            "else\n"
            "  printf '%s\\n' \"${MOCK_SYS_STATE:-running}\"\n"
            "fi\n"
        )
        self.save_script = self.root / "save.sh"
        # Mirror upstream helpers.sh line 12: _RESURRECT_FILE_PATH is cleared on load.
        self.save_script.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "_RESURRECT_FILE_PATH=\"\"\n"
            f"dir='{self.saved}'\n"
            "resurrect_file_path=$dir/tmux_resurrect_$(date +%Y%m%dT%H%M%S).txt\n"
            "last_resurrect_file=$dir/last\n"
            f"if [ -e '{self.active}' ]; then echo OVERLAP >>'{self.log}'; fi\n"
            f": >'{self.active}'\n"
            "sleep 0.15\n"
            "auto=$(tmux show -sqv @resurrect-autosave || true)\n"
            "tag=$(tmux show -sqv @test-tag || true)\n"
            "printf 'pane\\ts\\t1\\t1\\t:\\t1\\th\\t:/tmp\\t1\\tsh\\t:%s-%s\\nwindow\\ts\\t1\\t:w\\t1\\t*\\tlayout\\toff\\n' "
            "\"${auto:+timer}\" \"$tag\" >\"$resurrect_file_path\"\n"
            "if ! cmp -s \"$resurrect_file_path\" \"$last_resurrect_file\" 2>/dev/null; then\n"
            "  ln -fs \"$(basename \"$resurrect_file_path\")\" \"$last_resurrect_file\"\n"
            "else\n"
            "  rm \"$resurrect_file_path\"\n"
            "fi\n"
            "tmux set -s @resurrect-armed 1\n"
            f"printf '%s auto=%s mode=%s\\n' \"$(basename \"$resurrect_file_path\")\" "
            f"\"${{auto:+1}}\" \"${{1-loud}}\" >>'{self.log}'\n"
            f"rm -f '{self.active}'\n"
        )
        for p in (*self.bin_dir.iterdir(), self.save_script):
            p.chmod(0o755)

        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("TMUX")
        }
        self.env.update(
            PATH=f"{self.bin_dir}:{self.env['PATH']}",
            XDG_RUNTIME_DIR=str(self.runtime),
            TMUX_RESURRECT_SAVE_SCRIPT=str(self.save_script),
        )
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "s", "sleep 300")
        self.addCleanup(lambda: subprocess.run([TMUX, "-S", str(self.sock), "kill-server"],
                                               env=self.env, capture_output=True))
        self.tmux("set", "-g", "@resurrect-dir", str(self.saved))

    def tmux(self, *args):
        res = subprocess.run([TMUX, "-S", str(self.sock), *args],
                             env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def run_autosave(self, **extra_env):
        env = dict(self.env, **extra_env)
        return subprocess.Popen([ZSH, "-f", str(AUTOSAVE)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_unarmed_server_skips_autosave_but_allows_manual_save(self):
        good = self.saved / "tmux_resurrect_20261207T114516.txt"
        good.write_text("pane\ts\t1\t1\t:\t1\th\t:/tmp\t1\tsh\t:\nwindow\ts\t1\t:w\t1\t*\tl\toff\n")
        (self.saved / "last").symlink_to("tmux_resurrect_20261207T124501.txt")
        proc = self.run_autosave()
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.log.exists())
        self.assertEqual(os.readlink(self.saved / "last"), "tmux_resurrect_20261207T124501.txt")

        manual = self.run_autosave(TMUX_RESURRECT_MANUAL="1")
        manual.communicate(timeout=5)
        self.assertEqual(manual.returncode, 0)
        self.assertTrue((self.saved / "last").is_file())
        self.assertIn("mode=loud", self.log.read_text())

    def test_stopping_system_or_user_manager_skips_save(self):
        self.tmux("set", "-s", "@resurrect-armed", "1")
        for key in ("MOCK_SYS_STATE", "MOCK_USER_STATE"):
            proc = self.run_autosave(**{key: "stopping"})
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_concurrent_and_same_second_saves_never_overlap_or_break_last(self):
        self.tmux("set", "-s", "@resurrect-armed", "1")
        self.tmux("set", "-s", "@test-tag", "v1")
        procs = [
            self.run_autosave(TMUX_RESURRECT_TIMER="1"),
            self.run_autosave(TMUX_RESURRECT_DETACH="1"),
            self.run_autosave(TMUX_RESURRECT_DETACH="1"),
            self.run_autosave(),
        ]
        for proc in procs:
            _, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)

        entries = self.log.read_text().splitlines()
        self.assertNotIn("OVERLAP", entries)
        self.assertTrue((self.saved / "last").is_file(), "last symlink must not dangle")
        self.assertEqual(self.tmux("show", "-sqv", "@resurrect-autosave").strip(), "")
        self.assertIn("auto= mode=quiet", entries[-1])

        # Identical back-to-back foreground save must wait out the second and keep last intact.
        proc = self.run_autosave()
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue((self.saved / "last").is_file(), "identical back-to-back save broke last")

    def test_restore_fast_repairs_dangling_last_and_honors_lock_mode(self):
        home = self.root / "home"
        scripts = home / ".tmux/plugins/tmux-resurrect/scripts"
        scripts.mkdir(parents=True)
        out = self.root / "restored-target"
        (scripts / "restore.sh").write_text(
            f"#!/bin/sh\nreadlink '{self.saved}/last' >'{out}'\n"
        )
        (scripts / "restore.sh").chmod(0o755)

        (self.saved / "tmux_resurrect_20261207T110000.txt").write_text(
            "pane\ts\t1\t1\t:\t1\th\t:/tmp\t1\tsh\t:old\nwindow\ts\t1\t:w\t1\t*\tl\toff\n"
        )
        (self.saved / "tmux_resurrect_20261207T114516.txt").write_text(
            "pane\ts\t1\t1\t:\t1\th\t:/tmp\t1\tsh\t:good\nwindow\ts\t1\t:w\t1\t*\tl\toff\n"
        )
        (self.saved / "tmux_resurrect_20261207T123000.txt").write_text("")
        (self.saved / "last").symlink_to("tmux_resurrect_20261207T124501.txt")

        lock = self.runtime / "tmux-resurrect.lock"
        lock.touch()
        holder = subprocess.Popen(
            [ZSH, "-fc", f"zmodload zsh/system && zsystem flock '{lock}' && sleep 0.4"],
            env=self.env,
        )
        time.sleep(0.1)
        start = time.monotonic()
        env = dict(self.env, HOME=str(home), TMUX_RESURRECT_LOCK="1")
        res = subprocess.run(["bash", str(FAST)], env=env, capture_output=True, text=True)
        elapsed = time.monotonic() - start
        holder.wait(timeout=5)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.2, "TMUX_RESURRECT_LOCK=1 did not wait on tmux-resurrect.lock")
        self.assertEqual(out.read_text().strip(), "tmux_resurrect_20261207T114516.txt")


if __name__ == "__main__":
    unittest.main()
