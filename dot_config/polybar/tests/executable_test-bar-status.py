#!/usr/bin/python3
"""Unit tests for theme-aware Polybar bar-status.py."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

POLYBAR_ROOT = Path(__file__).resolve().parent.parent
SOURCE = POLYBAR_ROOT / "scripts" / "bar-status.py"
if not SOURCE.exists():
    SOURCE = POLYBAR_ROOT / "scripts" / "executable_bar-status.py"
sys.path.insert(0, str(SOURCE.parent))

from _theme import DEFAULT_THEME  # noqa: E402


def load_module():
    spec = importlib.util.spec_from_file_location("bar_status", SOURCE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


bs = load_module()


class BarStatusTests(unittest.TestCase):
    def test_renderers_apply_theme_colors_backdrop_and_selection(self) -> None:
        light = {
            "foreground": "#1a1b26",
            "primary": "#0f2f7a",
            "alert": "#991b1b",
            "accent": "#7e22ce",
            "disabled": "#4b5563",
            "backdrop": "#d9f8f9fe",
            "selection": "#40000000",
            "peek_selection": "#d9babbc0",
        }
        self.assertEqual(bs.render_i3("default", light, peek=False), "")
        self.assertEqual(bs.render_i3(" ", light, peek=True), "")
        self.assertEqual(bs.render_i3("resize", light, peek=False), " %{F#1a1b26}resize%{F-} ")
        self.assertEqual(
            bs.render_i3("resize", light, peek=True),
            "%{B#d9f8f9fe} %{F#1a1b26}resize%{F-} %{B-}",
        )

        date_bare = bs.render_date(light, selected=False, alt=False, peek=False)
        date_bare_sel = bs.render_date(light, selected=True, alt=True, peek=False)
        self.assertNotIn("%{B", date_bare)
        self.assertIn("%{F#1a1b26}", date_bare)
        self.assertIn("%{B#40000000}", date_bare_sel)

        date_peek = bs.render_date(light, selected=False, alt=False, peek=True)
        date_peek_sel = bs.render_date(light, selected=True, alt=True, peek=True)
        self.assertIn("%{B#d9f8f9fe}", date_peek)
        self.assertIn("%{B#d9babbc0}", date_peek_sel)

        self.assertEqual(bs.render_cpu("42", light, peek=False), " %{F#1a1b26}CPU 42%%{F-} ")
        self.assertEqual(
            bs.render_cpu("42", light, peek=True),
            "%{B#d9f8f9fe} %{F#1a1b26}CPU 42%%{F-} %{B-}",
        )

        closed = bs.render_powermenu(light, selected=False, state="", peek=False)
        open0 = bs.render_powermenu(light, selected=False, state="0", peek=True)
        open1 = bs.render_powermenu(light, selected=True, state="1", peek=True)
        self.assertNotIn("%{B", closed)
        self.assertIn("powermenu-open 0", closed)
        self.assertIn("%{F#991b1b}", closed)
        self.assertIn("%{B#d9f8f9fe}", open0)
        self.assertIn("powermenu-act poweroff", open0)
        self.assertIn("powermenu-act lock", open0)
        self.assertIn("powermenu-act exit", open1)
        self.assertIn("%{B#d9babbc0}", open1)

    def test_battery_states_use_theme_roles(self) -> None:
        theme = dict(DEFAULT_THEME, foreground="#000000", primary="#0f2f7a", alert="#991b1b", disabled="#4b5563")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bat = root / "BAT0"
            ac = root / "AC"
            bat.mkdir()
            ac.mkdir()
            old = {k: os.environ.get(k) for k in ("I3_BATTERY_DIR", "I3_AC_DIR")}
            try:
                os.environ["I3_BATTERY_DIR"] = str(bat)
                os.environ["I3_AC_DIR"] = str(ac)
                (ac / "online").write_text("0\n")
                (bat / "capacity").write_text("60\n")
                (bat / "status").write_text("Discharging\n")
                self.assertIn("%{F#000000}BAT 60%%{F-}", bs.render_battery(theme))

                (bat / "capacity").write_text("12\n")
                self.assertIn("%{F#991b1b}low 12%%{F-}", bs.render_battery(theme))

                (bat / "capacity").write_text("50\n")
                (bat / "status").write_text("Charging\n")
                self.assertIn("%{F#0f2f7a}CHG 50%%{F-}", bs.render_battery(theme))

                (bat / "capacity").write_text("99\n")
                (ac / "online").write_text("1\n")
                self.assertIn("%{F#4b5563}FULL%{F-}", bs.render_battery(theme))
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_watch_republishes_immediately_on_theme_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            runtime_dir = root / "runtime"
            mock_bin = root / "bin"
            state_dir.mkdir(mode=0o700)
            runtime_dir.mkdir(mode=0o700)
            mock_bin.mkdir()
            ipc_log = root / "ipc.jsonl"

            (mock_bin / "polybar-msg").write_text(
                "#!/usr/bin/python3\n"
                "import json, sys\n"
                f"with open('{ipc_log}', 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
                encoding="utf-8",
            )
            (mock_bin / "i3-msg").write_text(
                "#!/usr/bin/python3\n"
                "import sys, time\n"
                "if 'get_binding_state' in sys.argv: print('{\"name\":\"default\"}')\n"
                "else: time.sleep(30)\n",
                encoding="utf-8",
            )
            cpu_mock = root / "cpu-load"
            cpu_mock.write_text("#!/bin/sh\necho 17\nsleep 30\n", encoding="utf-8")
            for p in (mock_bin / "polybar-msg", mock_bin / "i3-msg", cpu_mock):
                p.chmod(0o755)

            theme_file = state_dir / "wallpaper-theme.json"
            theme_file.write_text(
                json.dumps({
                    "foreground": "#e0e0e0",
                    "backdrop": "#d9120b8f",
                    "selection": "#4dffffff",
                    "peek_selection": "#d95954b0",
                }),
                encoding="utf-8",
            )
            peek_owner = runtime_dir / "i3-polybar-peek.owner"

            env = dict(
                os.environ,
                PATH=f"{mock_bin}:/usr/bin:/bin",
                XDG_RUNTIME_DIR=str(runtime_dir),
                I3_WALLPAPER_STATE_DIR=str(state_dir),
                I3_CPU_LOAD=str(cpu_mock),
                I3_BATTERY_DIR=str(root / "no-bat"),
            )
            proc = subprocess.Popen(
                ["/usr/bin/python3", str(SOURCE), "watch"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def rows():
                if not ipc_log.exists():
                    return []
                return [json.loads(line) for line in ipc_log.read_text().splitlines() if line]

            def wait_for(pred, timeout=3.0):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if pred():
                        return True
                    time.sleep(0.02)
                return False

            try:
                self.assertTrue(
                    wait_for(
                        lambda: any(
                            r[1] == "date" and "#e0e0e0" in r[3] and "%{B" not in r[3]
                            for r in rows()
                        )
                    )
                )
                self.assertTrue(
                    wait_for(lambda: any(r[1] == "date-sel" and "#4dffffff" in r[3] for r in rows()))
                )

                theme_file.write_text(
                    json.dumps({
                        "foreground": "#000000",
                        "backdrop": "#d9808000",
                        "selection": "#40000000",
                        "peek_selection": "#d9606000",
                    }),
                    encoding="utf-8",
                )
                self.assertTrue(
                    wait_for(
                        lambda: any(
                            r[1] == "date" and "#000000" in r[3] and "%{B" not in r[3]
                            for r in rows()
                        )
                    )
                )
                self.assertTrue(
                    wait_for(lambda: any(r[1] == "date-sel" and "#40000000" in r[3] for r in rows()))
                )

                peek_owner.write_text("", encoding="utf-8")
                self.assertTrue(
                    wait_for(
                        lambda: any(
                            r[1] == "date" and "#000000" in r[3] and "#d9808000" in r[3]
                            for r in rows()
                        )
                    )
                )
                self.assertTrue(
                    wait_for(lambda: any(r[1] == "date-sel" and "#d9606000" in r[3] for r in rows()))
                )

                count_before = len(rows())
                peek_owner.unlink()
                self.assertTrue(
                    wait_for(
                        lambda: any(
                            r[1] == "date" and "#000000" in r[3] and "%{B" not in r[3]
                            for r in rows()[count_before:]
                        )
                    )
                )
            finally:
                proc.terminate()
                proc.wait(timeout=2)

    def test_watch_backs_off_and_exits_when_i3_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            runtime_dir = root / "runtime"
            mock_bin = root / "bin"
            state_dir.mkdir(mode=0o700)
            runtime_dir.mkdir(mode=0o700)
            mock_bin.mkdir()
            i3_calls = root / "i3-calls"
            cpu_calls = root / "cpu-calls"

            (mock_bin / "polybar-msg").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (mock_bin / "i3-msg").write_text(
                f"#!/bin/sh\necho x >> '{i3_calls}'\nexit 1\n",
                encoding="utf-8",
            )
            cpu_mock = root / "cpu-load"
            cpu_mock.write_text(f"#!/bin/sh\necho x >> '{cpu_calls}'\nexit 1\n", encoding="utf-8")
            for p in (mock_bin / "polybar-msg", mock_bin / "i3-msg", cpu_mock):
                p.chmod(0o755)

            env = dict(
                os.environ,
                PATH=f"{mock_bin}:/usr/bin:/bin",
                XDG_RUNTIME_DIR=str(runtime_dir),
                I3_WALLPAPER_STATE_DIR=str(state_dir),
                I3_CPU_LOAD=str(cpu_mock),
                I3_BATTERY_DIR=str(root / "no-bat"),
                I3_BAR_STATUS_RETRY_SECONDS="0.15",
                I3_BAR_STATUS_LOST_TIMEOUT="0.45",
            )
            result = subprocess.run(
                ["/usr/bin/python3", str(SOURCE), "watch"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            self.assertEqual(result.returncode, 0)
            self.assertLessEqual(len(i3_calls.read_text().splitlines()), 8)
            self.assertLessEqual(len(cpu_calls.read_text().splitlines()), 6)


if __name__ == "__main__":
    unittest.main()
