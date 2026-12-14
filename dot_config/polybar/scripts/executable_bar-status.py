#!/usr/bin/python3
"""Theme-aware Polybar status modules."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from _theme import DirWatch, is_peeking, peek_owner_path, read_theme, send_ipc_batch, theme_path

DEFAULT_RETRY_SECONDS = 1.0
DEFAULT_LOST_TIMEOUT = 10.0


def positive_env(name: str, fallback: float) -> float:
    raw = os.environ.get(name, "")
    try:
        value = float(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def runtime_dir() -> Path:
    path = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def date_alt_path() -> Path:
    return runtime_dir() / "i3-polybar-date-alt"


def powermenu_state_path() -> Path:
    return runtime_dir() / "i3-polybar-powermenu.state"


def read_powermenu_state() -> str:
    try:
        value = powermenu_state_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return value if value in ("0", "1") else ""


def wrap(text: str, theme: dict[str, str], selected: bool = False, peek: bool | None = None) -> str:
    peeking = is_peeking() if peek is None else peek
    if selected:
        bg = theme["peek_selection"] if peeking else theme["selection"]
        return f"%{{B{bg}}} {text} %{{B-}}"
    if peeking:
        return f"%{{B{theme['backdrop']}}} {text} %{{B-}}"
    return f" {text} "


def render_i3(mode: str, theme: dict[str, str], peek: bool | None = None) -> str:
    if not mode or mode in ("default", " "):
        return ""
    return wrap(f"%{{F{theme['foreground']}}}{mode}%{{F-}}", theme, peek=peek)


def current_i3_mode() -> str:
    try:
        raw = subprocess.check_output(
            ["i3-msg", "-t", "get_binding_state"], text=True, stderr=subprocess.DEVNULL, timeout=1
        )
        return str(json.loads(raw).get("name", "default"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return "default"


def render_date(
    theme: dict[str, str],
    selected: bool = False,
    alt: bool | None = None,
    peek: bool | None = None,
) -> str:
    is_alt = date_alt_path().exists() if alt is None else alt
    fmt = "%Y-%m-%d %a  %H:%M:%S" if is_alt else "%a %m %d  %H:%M"
    stamp = time.strftime(fmt)
    return wrap(f"%{{F{theme['foreground']}}}{stamp}%{{F-}}", theme, selected, peek=peek)


def render_cpu(load: str, theme: dict[str, str], peek: bool | None = None) -> str:
    return wrap(f"%{{F{theme['foreground']}}}CPU {load}%%{{F-}}", theme, peek=peek)


def read_cpu_once() -> str:
    binary = Path(os.environ.get("I3_CPU_LOAD", Path.home() / ".local/bin/cpu-load"))
    try:
        return subprocess.check_output(
            [str(binary), "polybar", "2"], text=True, stderr=subprocess.DEVNULL, timeout=3
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "0"


def memory_percent(meminfo: Path = Path("/proc/meminfo")) -> int:
    values: dict[str, int] = {}
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                values[parts[0].rstrip(":")] = int(parts[1])
    except OSError:
        return 0
    total = values.get("MemTotal", 0)
    if total <= 0:
        return 0
    avail = values.get("MemAvailable")
    if avail is None:
        avail = values.get("MemFree", 0) + values.get("Buffers", 0) + values.get("Cached", 0)
    used = max(0, min(total, total - avail))
    return (used * 100 + total // 2) // total


def render_memory(theme: dict[str, str], peek: bool | None = None) -> str:
    return wrap(f"%{{F{theme['foreground']}}}RAM {memory_percent()}%%{{F-}}", theme, peek=peek)


def render_battery(
    theme: dict[str, str],
    selected: bool = False,
    peek: bool | None = None,
) -> str:
    bat = Path(os.environ.get("I3_BATTERY_DIR", "/sys/class/power_supply/BAT0"))
    ac = Path(os.environ.get("I3_AC_DIR", "/sys/class/power_supply/AC"))
    try:
        pct = int((bat / "capacity").read_text(encoding="utf-8").strip())
        status = (bat / "status").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""
    try:
        ac_online = (ac / "online").read_text(encoding="utf-8").strip() == "1"
    except OSError:
        ac_online = False

    if status == "Full" or (pct >= 99 and (status in ("Charging", "Not charging") or ac_online)):
        inner = f"%{{F{theme['disabled']}}}FULL%{{F-}}"
    elif status == "Charging":
        inner = f"%{{F{theme['primary']}}}CHG {pct}%%{{F-}}"
    elif pct <= 15:
        inner = f"%{{F{theme['alert']}}}low {pct}%%{{F-}}"
    else:
        inner = f"%{{F{theme['foreground']}}}BAT {pct}%%{{F-}}"
    return wrap(inner, theme, selected, peek=peek)


def render_powermenu(
    theme: dict[str, str],
    selected: bool = False,
    state: str | None = None,
    peek: bool | None = None,
) -> str:
    current = read_powermenu_state() if state is None else state
    self_path = str(Path(__file__).resolve())

    if current == "0":
        inner = (
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-act poweroff:}}%{{F{theme['alert']}}}%{{T3}}\uf011%{{T-}}%{{F-}}%{{A}}  "
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-act reboot:}}%{{F{theme['accent']}}}%{{T3}}\uf021%{{T-}}%{{F-}}%{{A}}  "
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-act lock:}}%{{F{theme['primary']}}}%{{T3}}\uf023%{{T-}}%{{F-}}%{{A}}  "
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-open 1:}}%{{F{theme['disabled']}}}%{{T3}}\uf08b%{{T-}}%{{F-}}%{{A}}  "
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-close:}}%{{F{theme['disabled']}}}%{{T3}}\uf00d%{{T-}}%{{F-}}%{{A}}"
        )
    elif current == "1":
        inner = (
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-open 0:}}%{{F{theme['disabled']}}}cancel%{{F-}}%{{A}}  "
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-act exit:}}%{{F{theme['alert']}}}exit i3%{{F-}}%{{A}}  "
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-close:}}%{{F{theme['disabled']}}}%{{T3}}\uf00d%{{T-}}%{{F-}}%{{A}}"
        )
    else:
        inner = (
            f"%{{A1:/usr/bin/python3 {self_path} powermenu-open 0:}}"
            f"%{{F{theme['alert']}}}%{{T3}}\uf011%{{T-}}%{{F-}}%{{A}}"
        )
    return wrap(inner, theme, selected, peek=peek)


def push_date(theme: dict[str, str]) -> None:
    peek = is_peeking()
    send_ipc_batch([
        ("date", render_date(theme, False, peek=peek)),
        ("date-sel", render_date(theme, True, peek=peek)),
    ])


def push_powermenu(theme: dict[str, str]) -> None:
    peek = is_peeking()
    send_ipc_batch([
        ("powermenu", render_powermenu(theme, False, peek=peek)),
        ("powermenu-sel", render_powermenu(theme, True, peek=peek)),
    ])


def terminate_child(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if proc.stdout is not None:
        proc.stdout.close()


def watch() -> int:
    retry_delay = positive_env("I3_BAR_STATUS_RETRY_SECONDS", DEFAULT_RETRY_SECONDS)
    lost_timeout = positive_env("I3_BAR_STATUS_LOST_TIMEOUT", DEFAULT_LOST_TIMEOUT)

    with (runtime_dir() / "polybar-bar-status.lock").open("a+", encoding="utf-8") as lock:
        deadline = time.monotonic() + 3.0
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return 0
                time.sleep(0.05)

        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        old_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

        stopped = False

        def on_stop(*_) -> None:
            nonlocal stopped
            stopped = True

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, on_stop)

        tpath = theme_path()
        watch_targets = [date_alt_path(), powermenu_state_path(), peek_owner_path()]
        if tpath is not None:
            watch_targets.append(tpath)
        watcher = DirWatch(watch_targets)

        last: dict[str, str] = {}

        def collect(batch: list[tuple[str, str]], module: str, text: str) -> None:
            if last.get(module) != text:
                batch.append((module, text))
                last[module] = text

        cpu_bin = Path(os.environ.get("I3_CPU_LOAD", Path.home() / ".local/bin/cpu-load"))
        cpu_proc: subprocess.Popen[bytes] | None = None
        i3_proc: subprocess.Popen[bytes] | None = None
        cpu_buf = b""
        i3_buf = b""
        cpu_load = "0"
        i3_mode = current_i3_mode()
        last_slow = 0.0
        cpu_retry_at = 0.0
        i3_retry_at = 0.0
        i3_started_at = 0.0
        i3_lost_since: float | None = None

        def start_children(now: float) -> None:
            nonlocal cpu_proc, i3_proc, cpu_buf, i3_buf
            nonlocal cpu_retry_at, i3_retry_at, i3_started_at, i3_lost_since

            if cpu_proc is not None and cpu_proc.poll() is not None:
                terminate_child(cpu_proc)
                cpu_proc = None
                cpu_retry_at = now + retry_delay
            if cpu_proc is None and cpu_bin.exists() and now >= cpu_retry_at:
                cpu_buf = b""
                try:
                    cpu_proc = subprocess.Popen(
                        [str(cpu_bin), "polybar", "2", "--follow"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    cpu_proc = None
                    cpu_retry_at = now + retry_delay

            if i3_proc is not None and i3_proc.poll() is not None:
                terminate_child(i3_proc)
                i3_proc = None
                i3_retry_at = now + retry_delay
                if i3_lost_since is None or now - i3_started_at >= retry_delay:
                    i3_lost_since = now
            elif i3_proc is not None and i3_lost_since is not None and now - i3_started_at >= retry_delay:
                i3_lost_since = None

            if i3_proc is None and now >= i3_retry_at:
                i3_buf = b""
                i3_started_at = now
                try:
                    i3_proc = subprocess.Popen(
                        ["i3-msg", "-t", "subscribe", "-m", '["mode"]'],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    i3_proc = None
                    i3_retry_at = now + retry_delay
                    if i3_lost_since is None:
                        i3_lost_since = now

        def refresh_all(slow: bool = False) -> None:
            theme = read_theme(tpath)
            peek = is_peeking()
            visible: list[tuple[str, str]] = []
            hidden: list[tuple[str, str]] = []
            collect(visible, "i3", render_i3(i3_mode, theme, peek=peek))
            collect(visible, "date", render_date(theme, False, peek=peek))
            collect(visible, "cpu", render_cpu(cpu_load, theme, peek=peek))
            collect(visible, "powermenu", render_powermenu(theme, False, peek=peek))
            collect(hidden, "date-sel", render_date(theme, True, peek=peek))
            collect(hidden, "powermenu-sel", render_powermenu(theme, True, peek=peek))
            if slow:
                collect(visible, "memory", render_memory(theme, peek=peek))
                collect(visible, "battery", render_battery(theme, False, peek=peek))
                collect(hidden, "battery-sel", render_battery(theme, True, peek=peek))
            send_ipc_batch(visible)
            send_ipc_batch(hidden)

        try:
            now = time.monotonic()
            start_children(now)
            refresh_all(slow=True)
            last_slow = now

            while not stopped:
                now = time.monotonic()
                start_children(now)
                if i3_lost_since is not None and now - i3_lost_since >= lost_timeout:
                    break

                fds: list[int] = [wake_r]
                if watcher.fd >= 0:
                    fds.append(watcher.fd)
                cpu_fd = cpu_proc.stdout.fileno() if cpu_proc is not None and cpu_proc.stdout is not None else -1
                if cpu_fd >= 0:
                    fds.append(cpu_fd)
                i3_fd = i3_proc.stdout.fileno() if i3_proc is not None and i3_proc.stdout is not None else -1
                if i3_fd >= 0:
                    fds.append(i3_fd)

                timeout = 1.0
                for target_t in (cpu_retry_at, i3_retry_at):
                    if target_t > now:
                        timeout = min(timeout, target_t - now)
                if i3_lost_since is not None:
                    timeout = min(timeout, max(0.0, i3_lost_since + lost_timeout - now))

                try:
                    readable, _, _ = select.select(fds, [], [], timeout)
                except InterruptedError:
                    continue
                if wake_r in readable:
                    try:
                        while os.read(wake_r, 4096):
                            pass
                    except BlockingIOError:
                        pass
                if stopped:
                    break

                now = time.monotonic()
                theme_hit = watcher.fd in readable and watcher.changed()

                if cpu_fd >= 0 and cpu_fd in readable:
                    chunk = os.read(cpu_fd, 4096)
                    if not chunk:
                        terminate_child(cpu_proc)
                        cpu_proc = None
                        cpu_retry_at = now + retry_delay
                    else:
                        cpu_buf += chunk
                        while b"\n" in cpu_buf:
                            line, cpu_buf = cpu_buf.split(b"\n", 1)
                            text = line.decode(errors="replace").strip()
                            if text:
                                cpu_load = text

                if i3_fd >= 0 and i3_fd in readable:
                    chunk = os.read(i3_fd, 4096)
                    if not chunk:
                        terminate_child(i3_proc)
                        i3_proc = None
                        i3_retry_at = now + retry_delay
                        if i3_lost_since is None or now - i3_started_at >= retry_delay:
                            i3_lost_since = now
                    else:
                        i3_lost_since = None
                        i3_buf += chunk
                        while b"\n" in i3_buf:
                            line, i3_buf = i3_buf.split(b"\n", 1)
                            try:
                                event = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(event, dict) and isinstance(event.get("change"), str):
                                i3_mode = event["change"]

                due_slow = theme_hit or (now - last_slow >= 2.0)
                if due_slow:
                    last_slow = now
                refresh_all(slow=due_slow)
        finally:
            terminate_child(cpu_proc)
            terminate_child(i3_proc)
            watcher.close()
            signal.set_wakeup_fd(old_wakeup)
            os.close(wake_r)
            os.close(wake_w)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    action = args[0] if args else ""
    theme = read_theme()

    if action == "watch":
        return watch()
    if action == "i3":
        print(render_i3(current_i3_mode(), theme))
    elif action == "date":
        print(render_date(theme, False))
    elif action == "date-sel":
        print(render_date(theme, True))
    elif action == "date-toggle":
        flag = date_alt_path()
        if flag.exists():
            flag.unlink(missing_ok=True)
        else:
            flag.write_text("1\n", encoding="utf-8")
        push_date(theme)
    elif action == "cpu":
        print(render_cpu(read_cpu_once(), theme))
    elif action == "memory":
        print(render_memory(theme))
    elif action == "battery":
        print(render_battery(theme, False))
    elif action == "battery-sel":
        print(render_battery(theme, True))
    elif action == "powermenu":
        print(render_powermenu(theme, False))
    elif action == "powermenu-sel":
        print(render_powermenu(theme, True))
    elif action == "powermenu-open" and len(args) == 2 and args[1] in ("0", "1"):
        powermenu_state_path().write_text(args[1] + "\n", encoding="utf-8")
        push_powermenu(theme)
    elif action == "powermenu-close":
        powermenu_state_path().unlink(missing_ok=True)
        push_powermenu(theme)
    elif action == "powermenu-act" and len(args) == 2:
        powermenu_state_path().unlink(missing_ok=True)
        push_powermenu(theme)
        confirm = str(Path(__file__).resolve().parent / "confirm-poweroff.sh")
        lock = str(Path.home() / ".config/i3/lock.sh")
        commands = {
            "poweroff": [confirm, "poweroff"],
            "reboot": [confirm, "reboot"],
            "lock": [lock],
            "exit": ["i3-msg", "exit"],
        }
        cmd = commands.get(args[1])
        if cmd is None:
            return 2
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        print(
            "usage: bar-status.py [watch|i3|date|date-sel|date-toggle|cpu|memory|"
            "battery|battery-sel|powermenu|powermenu-sel|powermenu-open 0|1|"
            "powermenu-close|powermenu-act poweroff|reboot|lock|exit]",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
