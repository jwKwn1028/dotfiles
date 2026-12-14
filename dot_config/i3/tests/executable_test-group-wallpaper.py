#!/usr/bin/python3
"""Unit tests for per-group wallpapers and wallpaper.sh."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

I3_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(I3_ROOT))

import workspace_groups  # noqa: E402


def load_module():
    path = I3_ROOT / "group-wallpaper.py"
    if not path.exists():
        path = I3_ROOT / "executable_group-wallpaper.py"
    spec = importlib.util.spec_from_file_location("group_wallpaper", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module, path


gw, SCRIPT_PATH = load_module()
WALLPAPER_SH = I3_ROOT / "wallpaper.sh"
if not WALLPAPER_SH.exists():
    WALLPAPER_SH = I3_ROOT / "executable_wallpaper.sh"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class GroupWallpaperTests(unittest.TestCase):
    def test_tracked_palette_is_valid_and_unique(self) -> None:
        raw = json.loads((I3_ROOT / "wallpaper-colors.json").read_text(encoding="utf-8"))
        palette = gw.load_palette(I3_ROOT / "wallpaper-colors.json")
        self.assertGreaterEqual(len(palette), len(workspace_groups.definitions()))
        self.assertEqual(len(palette), len(raw))
        self.assertEqual(len({color for _, color in palette}), len(palette))

    def test_four_color_bar_theme_meets_wcag_and_has_translucent_backdrop(self) -> None:
        palette = gw.load_palette(I3_ROOT / "wallpaper-colors.json")
        allowed_fg = {"#e0e0e0", "#ffffff", "#000000", "#1a1b26"}
        seen_fg = set()
        for name, bg in palette:
            with self.subTest(color=name, bg=bg):
                theme = gw.bar_theme(bg)
                self.assertIn(theme["foreground"], allowed_fg)
                seen_fg.add(theme["foreground"])
                self.assertEqual(theme["backdrop"], f"#d9{bg[1:]}")
                self.assertIn(theme["focusblock"], {"#33ffffff", "#26000000"})
                self.assertIn(theme["selection"], {"#4dffffff", "#40000000"})
                self.assertTrue(theme["peek_focusblock"].startswith("#d9"))
                self.assertTrue(theme["peek_selection"].startswith("#d9"))
                self.assertNotEqual(theme["peek_focusblock"], theme["backdrop"])
                self.assertNotEqual(theme["peek_selection"], theme["peek_focusblock"])
                self.assertGreaterEqual(gw.contrast_ratio(bg, theme["foreground"]), 4.5)
                self.assertGreaterEqual(gw.contrast_ratio(bg, theme["primary"]), 4.5)
                self.assertGreaterEqual(gw.contrast_ratio(bg, theme["alert"]), 4.5)
                self.assertGreaterEqual(gw.contrast_ratio(bg, theme["disabled"]), 3.0)
        self.assertEqual(seen_fg, allowed_fg)
        self.assertEqual(gw.bar_theme("#120b8f")["foreground"], "#e0e0e0")
        self.assertEqual(gw.bar_theme("#db343b")["foreground"], "#ffffff")
        self.assertEqual(gw.bar_theme("#808000")["foreground"], "#000000")
        self.assertEqual(gw.bar_theme("#f8f9fe")["foreground"], "#1a1b26")

    def test_load_palette_supports_dict_list_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "colors.json"
            path.write_text(
                json.dumps({
                    "b": "#AA00FF",
                    "a": "#aa00ff",
                    "bad": "not-a-color",
                    "ok": " 001122 ",
                }),
                encoding="utf-8",
            )
            self.assertEqual(
                gw.read_palette(path),
                [("a", "#aa00ff"), ("ok", "#001122")],
            )

            path.write_text(json.dumps(["#112233", "445566", "#112233"]), encoding="utf-8")
            self.assertEqual(
                gw.read_palette(path),
                [("#112233", "#112233"), ("#445566", "#445566")],
            )

            path.write_text("{broken json", encoding="utf-8")
            self.assertIsNone(gw.read_palette(path))

    def test_ensure_swatch_writes_valid_ppm_and_reuses_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            first = gw.ensure_swatch("#123456", cache)
            raw = first.read_bytes()
            header = f"P6\n{gw.SWATCH_SIZE} {gw.SWATCH_SIZE}\n255\n".encode("ascii")
            self.assertTrue(raw.startswith(header))
            self.assertEqual(raw[len(header):], bytes.fromhex("123456") * (gw.SWATCH_SIZE ** 2))
            mtime_ns = first.stat().st_mtime_ns
            second = gw.ensure_swatch("#123456", cache)
            self.assertEqual(first, second)
            self.assertEqual(second.stat().st_mtime_ns, mtime_ns)

    def test_pick_colors_exhausts_pool_before_refreshing(self) -> None:
        palette = [(f"c{i}", f"#{i:06x}") for i in range(1, 32)]
        all_colors = {color for _, color in palette}
        rng = random.Random(42)
        groups = ["A", "B", "C"]
        prev: dict[str, str] = {}
        seen: list[str] | None = None
        seen_cycle: set[str] = set()

        for round_num in range(1, 12):
            picks, seen = gw.pick_colors(groups, palette, prev, seen, rng)
            colors = [color for _, color in picks.values()]
            remaining = gw.unseen_colors(palette, seen)
            self.assertEqual(len(set(colors)), 3)
            self.assertTrue(set(colors).isdisjoint(prev.values()))
            if round_num <= 10:
                self.assertTrue(set(colors).isdisjoint(seen_cycle))
                seen_cycle.update(colors)
                self.assertEqual(len(remaining), 31 - 3 * round_num)
            else:
                last_unseen = all_colors - seen_cycle
                self.assertEqual(len(last_unseen), 1)
                self.assertTrue(last_unseen.issubset(colors))
                self.assertEqual(len(remaining), 28)
                self.assertTrue(set(colors).isdisjoint(remaining))
            prev = {group: color for group, (_, color) in picks.items()}

        six = palette[:6]
        p1, seen6 = gw.pick_colors(groups, six, {}, None, rng)
        c1 = {c for _, c in p1.values()}
        self.assertEqual(len(gw.unseen_colors(six, seen6)), 3)
        p2, seen6 = gw.pick_colors(groups, six, {g: c for g, (_, c) in p1.items()}, seen6, rng)
        c2 = {c for _, c in p2.values()}
        self.assertEqual(c1 | c2, {c for _, c in six})
        self.assertEqual(gw.unseen_colors(six, seen6), [])
        p3, seen6 = gw.pick_colors(groups, six, {g: c for g, (_, c) in p2.items()}, seen6, rng)
        c3 = {c for _, c in p3.values()}
        self.assertTrue(c3.isdisjoint(c2))
        self.assertEqual(len(gw.unseen_colors(six, seen6)), 3)

    def test_pick_colors_tight_and_small_pools(self) -> None:
        rng = random.Random(7)
        three = [("r", "#ff0000"), ("g", "#00ff00"), ("b", "#0000ff")]
        prev = {"A": "#ff0000", "B": "#00ff00", "C": "#0000ff"}
        seen: list[str] | None = None
        for _ in range(30):
            picks, seen = gw.pick_colors(["A", "B", "C"], three, prev, seen, rng)
            self.assertEqual(len({color for _, color in picks.values()}), 3)
            for group, (_, color) in picks.items():
                self.assertNotEqual(color, prev[group])
            prev = {group: color for group, (_, color) in picks.items()}

        four = [*three, ("y", "#ffff00")]
        p1, seen4 = gw.pick_colors(["A", "B", "C"], four, {}, None, rng)
        unseen = gw.unseen_colors(four, seen4)
        self.assertEqual(len(unseen), 1)
        p2, seen4 = gw.pick_colors(["A", "B", "C"], four, {g: c for g, (_, c) in p1.items()}, seen4, rng)
        self.assertIn(unseen[0], {c for _, c in p2.values()})
        for group, (_, color) in p2.items():
            self.assertNotEqual(color, p1[group][1])
        self.assertEqual(len(gw.unseen_colors(four, seen4)), 1)

        two = [("r", "#ff0000"), ("g", "#00ff00")]
        picks_two, _ = gw.pick_colors(["A", "B", "C"], two, {"A": "#ff0000"}, None, rng)
        self.assertEqual(set(picks_two), {"A", "B", "C"})

        one = [("r", "#ff0000")]
        picks_one, _ = gw.pick_colors(["A", "B", "C"], one, {"A": "#ff0000"}, None, rng)
        self.assertEqual([color for _, color in picks_one.values()], ["#ff0000"] * 3)
        self.assertEqual(gw.pick_colors(["A", "B"], [], {}, None, rng), ({}, []))

    def test_manager_skips_redundant_writes_and_handles_live_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            cache_dir = root / "cache"
            colors_file = root / "colors.json"
            base = {f"c{i}": f"#{i:06x}" for i in range(1, 8)}
            colors_file.write_text(json.dumps(base), encoding="utf-8")
            calls: list[str] = []
            clock = FakeClock(500.0)

            manager = gw.WallpaperManager(
                state_dir=state_dir,
                cache_dir=cache_dir,
                colors_file=colors_file,
                setter=root / "missing-setter",
                interval=600.0,
                clock=clock,
                rng=random.Random(1),
            )
            theme_before_apply: list[str | None] = []

            def fake_apply() -> None:
                theme_before_apply.append(
                    json.loads(manager.theme_path.read_text(encoding="utf-8"))["bg"]
                    if manager.theme_path.exists()
                    else None
                )
                calls.append(manager.current_path.read_text().strip())

            manager.apply = fake_apply

            manager.sync(["A", "B", "C"], "A", outputs=("eDP",), force_apply=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(theme_before_apply, [None])
            first_stat = manager.current_path.stat()
            first_colors = {g: e["color"] for g, e in manager.state["assignments"].items()}
            self.assertEqual(
                json.loads(manager.theme_path.read_text(encoding="utf-8"))["bg"],
                first_colors["A"],
            )

            manager.sync(["A", "B", "C"], "A", outputs=("eDP",))
            self.assertEqual(manager.current_path.stat().st_ino, first_stat.st_ino)
            self.assertEqual(len(calls), 1)

            base["brandnew"] = "#abcdef"
            colors_file.write_text(json.dumps(base), encoding="utf-8")
            clock.now = 700.0
            manager.sync(["A", "B", "C"], "A", outputs=("eDP",))
            self.assertEqual(len(calls), 1)
            self.assertIn("#abcdef", gw.unseen_colors(gw.load_palette(colors_file), manager.state["seen"]))

            colors_file.write_text("{oops", encoding="utf-8")
            manager.sync(["A", "B", "C"], "A", outputs=("eDP",))
            self.assertEqual(len(calls), 1)
            self.assertTrue(manager.current_path.exists())

            removed_hex = first_colors["A"]
            base = {k: v for k, v in base.items() if v != removed_hex}
            colors_file.write_text(json.dumps(base), encoding="utf-8")
            manager.sync(["A", "B", "C"], "A", outputs=("eDP",))
            self.assertEqual(len(calls), 2)
            new_colors = {g: e["color"] for g, e in manager.state["assignments"].items()}
            self.assertNotIn(removed_hex, new_colors.values())
            self.assertEqual(theme_before_apply[-1], first_colors["A"])
            self.assertEqual(
                json.loads(manager.theme_path.read_text(encoding="utf-8"))["bg"],
                new_colors["A"],
            )

            clock.now = 900.0
            reloaded = gw.WallpaperManager(
                state_dir=state_dir,
                cache_dir=cache_dir,
                colors_file=colors_file,
                setter=root / "missing-setter",
                interval=600.0,
                clock=clock,
                rng=random.Random(2),
            )
            reloaded.apply = lambda: calls.append(reloaded.current_path.read_text().strip())
            reloaded.sync(["A", "B", "C"], "B", outputs=("eDP",))
            self.assertEqual(
                {g: e["color"] for g, e in reloaded.state["assignments"].items()},
                new_colors,
            )
            self.assertEqual(reloaded.seconds_until_roll(), 400.0)
            self.assertEqual(len(calls), 3)

            clock.now = 1400.0
            reloaded.sync(["A", "B", "C"], "B", outputs=("eDP",))
            after_sleep = {g: e["color"] for g, e in reloaded.state["assignments"].items()}
            self.assertTrue(set(after_sleep.values()).isdisjoint(new_colors.values()))
            self.assertEqual(len(calls), 4)

    def test_cli_list_and_watch_unreachable_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            colors_file = root / "colors.json"
            colors_file.write_text(json.dumps({"red": "#ff0000", "blue": "#0000ff"}), encoding="utf-8")
            env = dict(
                os.environ,
                I3_WALLPAPER_COLORS=str(colors_file),
                I3_WALLPAPER_STATE_DIR=str(root / "state"),
                I3_WALLPAPER_LOST_TIMEOUT="0.4",
            )
            listed = subprocess.run(
                ["/usr/bin/python3", str(SCRIPT_PATH), "list"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("red\t#ff0000\tunseen", listed.stdout)
            self.assertIn("blue\t#0000ff\tunseen", listed.stdout)

            exited = subprocess.run(
                ["/usr/bin/python3", str(SCRIPT_PATH), "watch"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            self.assertEqual(exited.returncode, 0)

    def test_wallpaper_sh_uses_session_dir_and_handles_missing_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mock_bin = root / "bin"
            home = root / "home"
            runtime = root / "runtime"
            mock_bin.mkdir()
            home.mkdir()
            runtime.mkdir(mode=0o700)
            feh_log = root / "feh.log"
            (mock_bin / "feh").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{feh_log}'\n",
                encoding="utf-8",
            )
            (mock_bin / "feh").chmod(0o755)

            sock = str(root / "i3.sock")
            env = {
                "PATH": f"{mock_bin}:/usr/bin:/bin",
                "HOME": str(home),
                "XDG_RUNTIME_DIR": str(runtime),
                "DISPLAY": ":99",
                "I3SOCK": sock,
            }

            res = subprocess.run(["bash", str(WALLPAPER_SH)], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(feh_log.exists())

            laptop = home / ".wallpaper-laptop.png"
            laptop.write_bytes(b"fake")
            res = subprocess.run(["bash", str(WALLPAPER_SH)], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                feh_log.read_text().splitlines(),
                [f"--no-fehbg --bg-fill {laptop}"],
            )

            old_env = {k: os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "DISPLAY", "I3SOCK")}
            try:
                os.environ.update(XDG_RUNTIME_DIR=str(runtime), DISPLAY=":99", I3SOCK=sock)
                sdir = workspace_groups.session_dir()
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            swatch = gw.ensure_swatch("#120b8f", root / "cache")
            sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            (sdir / "wallpaper-current").write_text(f"{swatch}\n", encoding="utf-8")

            res = subprocess.run(["bash", str(WALLPAPER_SH)], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                feh_log.read_text().splitlines()[-1],
                f"--no-fehbg --bg-fill {swatch}",
            )

    def test_watch_daemon_handles_stream_live_edit_timer_reroll_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            cache_dir = root / "cache"
            mock_bin = root / "bin"
            colors_file = root / "colors.json"
            state_dir.mkdir(mode=0o700)
            mock_bin.mkdir()
            colors_file.write_text(
                (I3_ROOT / "wallpaper-colors.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            feh_log = root / "feh.log"
            (mock_bin / "feh").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{feh_log}'\n",
                encoding="utf-8",
            )
            (mock_bin / "feh").chmod(0o755)

            sock_path = state_dir / "controller.sock"
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(sock_path))
            server.listen(4)
            clients: list[socket.socket] = []
            connected = threading.Event()
            stop_server = threading.Event()

            def accept_loop() -> None:
                server.settimeout(0.1)
                while not stop_server.is_set():
                    try:
                        conn, _ = server.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    try:
                        conn.settimeout(1.0)
                        conn.recv(4096)
                    except OSError:
                        conn.close()
                        continue
                    clients.append(conn)
                    connected.set()

            thread = threading.Thread(target=accept_loop, daemon=True)
            thread.start()

            env = dict(
                os.environ,
                PATH=f"{mock_bin}:/usr/bin:/bin",
                XDG_CACHE_HOME=str(cache_dir),
                I3_WALLPAPER_STATE_DIR=str(state_dir),
                I3_WALLPAPER_COLORS=str(colors_file),
                I3_WALLPAPER_INTERVAL="0.6",
            )

            proc = subprocess.Popen(
                ["/usr/bin/python3", str(SCRIPT_PATH), "watch"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def push(payload: dict) -> None:
                clients[-1].sendall((json.dumps(payload) + "\n").encode("utf-8"))

            def wait_lines(count: int, timeout: float = 3.0) -> list[str]:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if feh_log.exists():
                        lines = feh_log.read_text().splitlines()
                        if len(lines) >= count:
                            return lines
                    time.sleep(0.02)
                return feh_log.read_text().splitlines() if feh_log.exists() else []

            try:
                self.assertTrue(connected.wait(2.0))
                push({"ready": False})
                push({
                    "ready": True,
                    "selected": "A",
                    "groups": {"A": 0, "B": 1, "C": 2},
                    "workspaces": [{"output": "eDP", "visible": True}],
                })
                lines = wait_lines(1)
                self.assertEqual(len(lines), 1)
                swatch_a = lines[0].split()[-1]

                push({
                    "ready": True,
                    "selected": "B",
                    "groups": {"A": 0, "B": 1, "C": 2},
                    "workspaces": [{"output": "eDP", "visible": True}],
                })
                lines = wait_lines(2)
                self.assertEqual(len(lines), 2)
                swatch_b = lines[1].split()[-1]
                self.assertNotEqual(swatch_a, swatch_b)

                status = json.loads(
                    subprocess.check_output(
                        ["/usr/bin/python3", str(SCRIPT_PATH), "status"],
                        env=env,
                        text=True,
                    )
                )
                active_b_color = status["assignments"]["B"]["color"]
                self.assertIn("remaining_count", status)
                palette_data = json.loads(colors_file.read_text(encoding="utf-8"))
                palette_data = {k: v for k, v in palette_data.items() if v != active_b_color}
                colors_file.write_text(json.dumps(palette_data), encoding="utf-8")
                lines = wait_lines(3)
                self.assertGreaterEqual(len(lines), 3)
                self.assertNotEqual(lines[2].split()[-1], swatch_b)

                before_reroll = len(lines)
                subprocess.run(
                    ["/usr/bin/python3", str(SCRIPT_PATH), "reroll"],
                    env=env,
                    check=True,
                )
                lines = wait_lines(before_reroll + 1)
                self.assertGreaterEqual(len(lines), before_reroll + 1)

                before_timer = len(lines)
                lines = wait_lines(before_timer + 1, timeout=2.0)
                self.assertGreaterEqual(len(lines), before_timer + 1)

                connected.clear()
                clients[-1].close()
                self.assertTrue(connected.wait(2.5))

                proc2 = subprocess.Popen(
                    ["/usr/bin/python3", str(SCRIPT_PATH), "watch"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.1)
                proc.terminate()
                proc.wait(timeout=2)
                time.sleep(0.2)
                self.assertIsNone(proc2.poll())
                proc2.terminate()
                proc2.wait(timeout=2)
            finally:
                stop_server.set()
                for c in clients:
                    c.close()
                server.close()
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2)


if __name__ == "__main__":
    unittest.main()
