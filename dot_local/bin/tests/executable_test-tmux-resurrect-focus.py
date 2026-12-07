#!/usr/bin/env python3
"""Restore focus across sessions before clients attach, using the real plugin."""

import hashlib
import json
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
SOURCE = BIN / "executable_tmux-resurrect-focus"
FAST = BIN / "executable_tmux-resurrect-restore-fast"
AUTOSAVE = BIN / "executable_tmux-resurrect-autosave"
CONFIG = BIN.parent.parent / "dot_tmux.conf"
if not SOURCE.exists():
    SOURCE, CONFIG = BIN / "tmux-resurrect-focus", Path.home() / ".tmux.conf"
    FAST = BIN / "tmux-resurrect-restore-fast"
    AUTOSAVE = BIN / "tmux-resurrect-autosave"
PLUGIN = Path.home() / ".tmux/plugins/tmux-resurrect/scripts"
TMUX = shutil.which("tmux")
SHA256SUM = shutil.which("sha256sum")
if not TMUX or not (PLUGIN / "restore.sh").is_file():
    print("SKIP: tmux and tmux-resurrect are required")
    sys.exit(0)

with tempfile.TemporaryDirectory(prefix="resurrect-focus-") as directory:
    root = Path(directory)
    socket, saved = root / "tmux.sock", root / "snapshot"
    bin_dir = root / "bin"
    bin_dir.mkdir()
    log = root / "calls"
    (bin_dir / "tmux").write_text(
        '#!/bin/sh\n[ "${FOCUS_TRACE-}" != 1 ] || printf "call\\n" >> "$FOCUS_LOG"\n'
        'if [ "${1-}" = source-file ] && [ "${2-}" = - ]; then\n'
        '    printf "window-batch\\n" >> "$FOCUS_LOG"\n'
        '    if [ "${RESTORE_TEST_BATCH_FAIL-}" = 1 ]; then cat >/dev/null; exit 1; fi\n'
        'fi\n'
        + "exec " + shlex.quote(TMUX) + ' "$@"\n')
    (bin_dir / "irb").write_text('#!/bin/sh\nprintf "STRATEGY-PROBE %s\\n" "$*"\n')
    if SHA256SUM:
        (bin_dir / "sha256sum").write_text(
            '#!/bin/sh\n[ "${RESTORE_TEST_UNPINNED-}" != 1 ] || exit 1\n'
            + "exec " + shlex.quote(SHA256SUM) + ' "$@"\n')
    entry = bin_dir / "tmux-resurrect-focus"
    entry.write_text("#!/bin/sh\nFOCUS_TRACE=1 exec " + shlex.join([sys.executable, "-B", str(SOURCE)]) + ' "$@"\n')
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key not in ("TMUX", "TMUX_PANE")}
    env.update(TMUX=f"{socket},0,0", PATH=f"{bin_dir}:{env['PATH']}", FOCUS_LOG=str(log), TERM="xterm-256color")
    hook = re.search(r"^set -g @resurrect-hook-post-restore-all '(.*)'$", CONFIG.read_text(), re.M)[1]
    hook = hook.replace("~/.local/bin/tmux-resurrect-focus", shlex.quote(str(entry)))

    def tmux(*args):
        result = subprocess.run([TMUX, "-S", str(socket), *args], env=env, capture_output=True, text=True)
        assert result.returncode == 0, (args, result.stdout, result.stderr)
        return result.stdout

    def configure():
        for option, value in (("base-index", "1"), ("pane-base-index", "1"),
                              ("renumber-windows", "on"), ("default-shell", "/bin/sh"),
                              ("default-command", "/bin/sh"), ("@resurrect-dir", str(saved)),
                              ("@resurrect-processes", "false"),
                              ("@resurrect-capture-pane-contents", "on"),
                              ("@resurrect-strategy-irb", "default_strategy"),
                              ("@resurrect-hook-pre-restore-all", "tmux set -s @resurrect-restoring 1"),
                              ("@resurrect-hook-pre-restore-pane-processes", "tmux set -g @resurrect-processes " +
                               shlex.quote('printf irb "label->echo INLINE-PROBE" "~^echo REGEX-PROBE$"')),
                              ("@resurrect-hook-post-restore-all", hook)):
            tmux("set", "-g", option, value)

    def focus():
        sessions = {}
        for line in tmux("list-windows", "-a", "-F",
                         "#{session_name}\t#{window_index}\t#{window_active}\t#{window_flags}\t#{window_zoomed_flag}").splitlines():
            session, window, active, flags, zoomed = line.split("\t")
            data = sessions.setdefault(session, dict(active=None, alternate=None, panes={}, zoomed=[]))
            if active == "1":
                data["active"] = window
            if "-" in flags:
                data["alternate"] = window
            if zoomed == "1":
                data["zoomed"].append(window)
        for line in tmux("list-panes", "-a", "-F",
                         "#{session_name}\t#{window_index}\t#{pane_index}\t#{pane_active}").splitlines():
            session, window, pane, active = line.split("\t")
            if active == "1":
                sessions[session]["panes"][window] = pane
        return sessions

    def contents(target):
        return tmux("capture-pane", "-p", "-S", "-", "-t", target)

    def wait_for_contents(target, marker):
        for _ in range(100):
            if marker in contents(target):
                return
            time.sleep(0.02)
        raise AssertionError(f"{marker} missing from {target}")

    literal_titles = {
        "alpha:1": "First window after ignored record",
        "alpha:2": "~/literal tilde",
        "alpha:3": "-window-title",
    }

    def prepare_saved_records():
        commands = {("alpha", "1", "1"): "printf 'RAW-%s\\n' PROBE",
                    ("alpha", "1", "2"): "label ignored",
                    ("alpha", "2", "1"): "irb RBENV_VERSION=ignored kept",
                    ("beta space", "3", "1"): "echo REGEX-PROBE",
                    ("beta space", "3", "2"): "echo BLOCKED-PROBE"}
        path = saved / "last"
        rows = []
        for row in path.read_text().splitlines():
            fields = row.split("\t")
            if fields[:3] == ["window", "alpha", "1"]:
                rows.append("ignored\tlegacy record ending in one backslash\\")
                fields[6] = "invalid-layout-fixture"
            if fields[0] == "window":
                target = f"{fields[1]}:{fields[2]}"
                if target in literal_titles:
                    fields[3] = ":" + literal_titles[target]
                    fields[7] = "off"
            if fields[0] == "pane":
                fields[10] = ":" + commands.get((fields[1], fields[2], fields[5]), "")
            rows.append("\t".join(fields))
        path.write_text("\n".join(rows) + "\n")

    try:
        tmux("-f", "/dev/null", "new-session", "-d", "-s", "0", "-x", "120", "-y", "30", "sleep 300")
        configure()
        sessions = ("alpha", "alpha-extra", "beta space")
        for index, session in enumerate(sessions):
            tmux("new-session", "-d", "-s", session, "sleep 300")
            for window in range(1, 4):
                target = f"={session}:{window}"
                if window > 1:
                    tmux("new-window", "-d", "-t", target, "sleep 300")
                tmux("split-window", "-hd", "-t", target, "sleep 300")
                tmux("select-pane", "-t", f"{target}.{1 + (index + window) % 2}")
            tmux("select-window", "-t", f"={session}:{1 + (index + 1) % 3}")
            tmux("select-window", "-t", f"={session}:{1 + index % 3}")
        tmux("resize-pane", "-Z", "-t", "=alpha:2")
        tmux("resize-pane", "-Z", "-t", "=beta space:1")
        tmux("new-session", "-d", "-s", "linked", "-t", "=alpha")
        tmux("select-window", "-t", "=linked:1")
        tmux("select-window", "-t", "=linked:3")
        tmux("kill-session", "-t", "=0")
        title = 'After failed layout: "$USER"; still here'
        tmux("rename-window", "-t", "=beta space:3", title)
        tmux("respawn-pane", "-k", "-t", "=alpha:1.1", "printf 'ARCHIVED-PROBE\\nsecond line\\n'; exec sleep 300")
        wait_for_contents("=alpha:1.1", "ARCHIVED-PROBE")
        expected = focus()
        tmux("run-shell", shlex.quote(str(PLUGIN / "save.sh")) + " quiet")
        prepare_saved_records()
        commands = [(shlex.quote(str(PLUGIN / "restore.sh")), ["call"])]
        if FAST.is_file():
            fast = shlex.join(["bash", str(FAST)])
            checksums = re.findall(r"^([0-9a-f]{64})  ([\w-]+\.sh)$", FAST.read_text(), re.M)
            matches = checksums and all((PLUGIN / script).is_file() and
                                        hashlib.sha256((PLUGIN / script).read_bytes()).hexdigest() == expected_hash
                                        for expected_hash, script in checksums)
            commands.append((fast, ["window-batch", "call"] if SHA256SUM and matches else ["call"]))
            if SHA256SUM and matches:
                commands.append(("RESTORE_TEST_UNPINNED=1 " + fast, ["call"]))
                commands.append(("RESTORE_TEST_BATCH_FAIL=1 " + fast, ["window-batch", "call"]))
        upstream_title = None
        for index, (command, expected_calls) in enumerate(commands):
            tmux("kill-server")
            socket = root / f"restore-{index}.sock"
            env["TMUX"] = f"{socket},0,0"
            tmux("-f", "/dev/null", "new-session", "-d", "-s", "0", "-x", "120", "-y", "30", "sleep 300")
            configure()
            log.write_text("")
            assert not tmux("list-clients").strip()
            messages = tmux("run-shell", command)
            actual = focus()
            assert actual == expected, json.dumps(dict(expected=expected, actual=actual, messages=messages), indent=2)
            assert log.read_text().splitlines() == expected_calls, log.read_text()
            assert not tmux("show", "-sqv", "@resurrect-restoring").strip()
            assert tmux("show", "-sqv", "@resurrect-armed").strip() == "1"
            restored_title = tmux("display-message", "-p", "-t", "=beta space:3", "#{window_name}").strip()
            if index == 0:
                assert re.sub(r"\\+(?=\$USER)", "", restored_title) == title, restored_title
                upstream_title = restored_title
            assert restored_title == upstream_title, (command, restored_title, messages)
            if "window-batch" in expected_calls:
                for target, name in literal_titles.items():
                    restored = tmux("display-message", "-p", "-t", f"={target}", "#{window_name}").strip()
                    assert restored == name, (command, target, restored, name, messages)
            wait_for_contents("=alpha:1.1", "ARCHIVED-PROBE")
            wait_for_contents("=alpha:1.1", "RAW-PROBE")
            wait_for_contents("=alpha:1.2", "INLINE-PROBE")
            wait_for_contents("=alpha:2.1", "STRATEGY-PROBE kept")
            wait_for_contents("=beta space:3.1", "REGEX-PROBE")
            assert "BLOCKED-PROBE" not in contents("=beta space:3.2")
        spaced = root / "snapshot with spaces.txt"
        shutil.copy(saved / "last", spaced)
        subprocess.run([str(entry), str(spaced)], env=env, check=True)
        assert focus() == expected, focus()
        assert log.read_text().splitlines() == [*expected_calls, "call"], log.read_text()

        if FAST.is_file() and SHA256SUM and matches:
            cfg = root / "xdg/i3"
            stale = cfg / "resurrect/snapshots/gen.1/meta"
            stale.mkdir(parents=True)
            (cfg / "resurrect-meta").mkdir(parents=True)
            (cfg / "resurrect-meta/snapshot.json").write_text('{"current":"gen.1"}\n')
            (stale / "labroute.txt").write_text("on\n")
            os.utime(stale / "labroute.txt", ns=(1_000_000_000, 1_000_000_000))

            sess_gen = cfg / "resurrect-session/snapshots/gen.2"
            inner = sess_gen / "state/A/snapshots/gen.a/meta"
            inner.mkdir(parents=True)
            (sess_gen / "meta/A").mkdir(parents=True)
            (sess_gen / "meta/session.json").write_text('{"saved":["A"]}\n')
            (sess_gen / "meta/A/snapshot.json").write_text('{"current":"gen.a"}\n')
            (cfg / "resurrect-meta-session").mkdir(parents=True)
            (cfg / "resurrect-meta-session/snapshot.json").write_text('{"current":"gen.2"}\n')
            route_log = root / "route.log"
            route_helper = root / "labroute.sh"
            route_helper.write_text(f"#!/bin/sh\necho on >> {shlex.quote(str(route_log))}\n")
            route_helper.chmod(0o755)
            hpc_row = "pane\talpha\t1\t0\t:\t1\thost\t:/tmp\t1\tssh\t:hpc work\n"
            (saved / "last").write_text((saved / "last").read_text() + hpc_row)
            route_env = dict(env, XDG_CONFIG_HOME=str(root / "xdg"), I3_RESURRECT_LABROUTE_RESTORE=str(route_helper))

            for state_val, want in (("off", []), ("on", ["on"])):
                route_log.write_text("")
                (inner / "labroute.txt").write_text(state_val + "\n")
                os.utime(inner / "labroute.txt", ns=(2_000_000_000, 2_000_000_000))
                subprocess.run([TMUX, "-S", str(socket), "kill-server"], env=route_env, capture_output=True)
                socket = root / f"route-{state_val}.sock"
                route_env["TMUX"] = f"{socket},0,0"
                subprocess.run([TMUX, "-S", str(socket), "-f", "/dev/null", "new-session", "-d", "-s", "0", "sleep 300"],
                               env=route_env, check=True)
                for opt, val in (("@resurrect-dir", str(saved)), ("@resurrect-processes", "false")):
                    subprocess.run([TMUX, "-S", str(socket), "set", "-g", opt, val], env=route_env, check=True)
                subprocess.run([TMUX, "-S", str(socket), "run-shell", fast], env=route_env, check=True)
                assert route_log.read_text().splitlines() == want, (state_val, route_log.read_text())

            (saved / "last").unlink()
            (saved / "last").symlink_to("tmux_resurrect_99999999T999999.txt")
            subprocess.run([TMUX, "-S", str(socket), "kill-server"], env=route_env, capture_output=True)
            socket = root / "dangling-last.sock"
            route_env["TMUX"] = f"{socket},0,0"
            subprocess.run([TMUX, "-S", str(socket), "-f", "/dev/null", "new-session", "-d", "-s", "0", "sleep 300"],
                           env=route_env, check=True)
            for opt, val in (("@resurrect-dir", str(saved)), ("@resurrect-processes", "false")):
                subprocess.run([TMUX, "-S", str(socket), "set", "-g", opt, val], env=route_env, check=True)
            subprocess.run([TMUX, "-S", str(socket), "run-shell", fast], env=route_env, check=True)
            assert (saved / "last").is_file(), "dangling last symlink was not repaired"

            if AUTOSAVE.is_file() and shutil.which("zsh"):
                save_env = dict(route_env, XDG_RUNTIME_DIR=str(root / "runtime"))
                subprocess.run([TMUX, "-S", str(socket), "set", "-s", "@resurrect-armed", "1"],
                               env=save_env, check=True)
                for idx in range(3):
                    if idx != 1:
                        subprocess.run([TMUX, "-S", str(socket), "rename-window", "-t", "=alpha:1", f"w-{idx}"],
                                       env=save_env, check=True)
                    subprocess.run(["zsh", "-f", str(AUTOSAVE)], env=save_env, check=True)
                    assert (saved / "last").is_file(), f"real save #{idx + 1} left last dangling"
    finally:
        subprocess.run([TMUX, "-S", str(socket), "kill-server"], env=env, capture_output=True)

print("PASS: tmux cold restore preserves focus, scrollback and process strategies")
