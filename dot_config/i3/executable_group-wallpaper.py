#!/usr/bin/python3
"""Per-group solid-color wallpapers."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import fcntl
import json
import os
from pathlib import Path
import random
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, TypedDict

from workspace_groups import (
    ROOT,
    DirWatch,
    GroupError,
    atomic_json,
    definitions,
    owner_alive,
    process_identity,
    request,
    session_dir,
    source_path,
)

DEFAULT_INTERVAL = 600.0
DEFAULT_LOST_TIMEOUT = 10.0
SWATCH_SIZE = 8
BACKDROP_ALPHA = "d9"
HEX_RE = re.compile(r"^#[0-9a-f]{6}$")


class Assignment(TypedDict):
    name: str
    color: str
    swatch: str


class WallpaperState(TypedDict):
    version: int
    interval: float
    rolled_at: float
    selected: str | None
    assignments: dict[str, Assignment]
    seen: list[str]


def boottime() -> float:
    clock = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    return time.clock_gettime(clock)


def positive_env(name: str, fallback: float) -> float:
    raw = os.environ.get(name, "")
    try:
        value = float(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def configured_interval() -> float:
    return positive_env("I3_WALLPAPER_INTERVAL", DEFAULT_INTERVAL)


def colors_path() -> Path:
    return Path(os.environ.get("I3_WALLPAPER_COLORS", ROOT / "wallpaper-colors.json"))


def default_cache_dir() -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return root / "i3-wallpaper"


def default_state_dir() -> Path:
    override = os.environ.get("I3_WALLPAPER_STATE_DIR")
    return Path(override) if override else session_dir()


def normalize_hex(value: str) -> str | None:
    color = value.strip().lower()
    if len(color) == 6 and HEX_RE.fullmatch("#" + color):
        return "#" + color
    return color if HEX_RE.fullmatch(color) else None


def relative_luminance(color: str) -> float:
    def channel(part: str) -> float:
        value = int(part, 16) / 255.0
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(color[1:3])
        + 0.7152 * channel(color[3:5])
        + 0.0722 * channel(color[5:7])
    )


def contrast_ratio(a: str, b: str) -> float:
    la, lb = relative_luminance(a), relative_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def blend_hex(bg: str, overlay: str, alpha: float) -> str:
    br, bg_, bb = int(bg[1:3], 16), int(bg[3:5], 16), int(bg[5:7], 16)
    or_, og, ob = int(overlay[1:3], 16), int(overlay[3:5], 16), int(overlay[5:7], 16)
    r = round(or_ * alpha + br * (1.0 - alpha))
    g = round(og * alpha + bg_ * (1.0 - alpha))
    b = round(ob * alpha + bb * (1.0 - alpha))
    return f"#{r:02x}{g:02x}{b:02x}"


def _pick_contrast(bg: str, candidates: tuple[str, ...], minimum: float, fallback: str) -> str:
    for candidate in candidates:
        if contrast_ratio(bg, candidate) >= minimum:
            return candidate
    return fallback


def bar_theme(bg: str) -> dict[str, Any]:
    color = normalize_hex(bg) or "#000000"
    backdrop = f"#{BACKDROP_ALPHA}{color[1:]}"
    if contrast_ratio(color, "#ffffff") >= contrast_ratio(color, "#000000"):
        fg = "#e0e0e0" if contrast_ratio(color, "#e0e0e0") >= 4.5 else "#ffffff"
        return {
            "bg": color,
            "mode": "dark",
            "foreground": fg,
            "primary": _pick_contrast(color, ("#89b4fa",), 4.5, fg),
            "alert": _pick_contrast(color, ("#f38ba8",), 4.5, fg),
            "accent": _pick_contrast(color, ("#f5c2e7",), 4.5, fg),
            "disabled": _pick_contrast(color, ("#6c7086", "#a6adc8", "#cdd6f4"), 3.0, fg),
            "backdrop": backdrop,
            "focusblock": "#33ffffff",
            "selection": "#4dffffff",
            "peek_focusblock": f"#{BACKDROP_ALPHA}{blend_hex(color, '#ffffff', 0.20)[1:]}",
            "peek_selection": f"#{BACKDROP_ALPHA}{blend_hex(color, '#ffffff', 0.30)[1:]}",
            "marker_fill": 0x4D4D4D4D,
        }
    fg = "#1a1b26" if contrast_ratio(color, "#1a1b26") >= 4.5 else "#000000"
    return {
        "bg": color,
        "mode": "light",
        "foreground": fg,
        "primary": _pick_contrast(color, ("#0f2f7a",), 4.5, fg),
        "alert": _pick_contrast(color, ("#991b1b",), 4.5, fg),
        "accent": _pick_contrast(color, ("#7e22ce",), 4.5, fg),
        "disabled": _pick_contrast(color, ("#4b5563", "#27272a"), 3.0, fg),
        "backdrop": backdrop,
        "focusblock": "#26000000",
        "selection": "#40000000",
        "peek_focusblock": f"#{BACKDROP_ALPHA}{blend_hex(color, '#000000', 0.15)[1:]}",
        "peek_selection": f"#{BACKDROP_ALPHA}{blend_hex(color, '#000000', 0.25)[1:]}",
        "marker_fill": 0x40000000,
    }


def read_palette(path: Path | None = None) -> list[tuple[str, str]] | None:
    """Return palette, [] if missing/empty, or None on parse error."""
    source = colors_path() if path is None else path
    if not source.exists():
        return []
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except OSError:
        return []
    except ValueError:
        return None

    items: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        for name in sorted(raw):
            value = raw[name]
            if isinstance(name, str) and isinstance(value, str):
                items.append((name, value))
    elif isinstance(raw, list):
        for value in raw:
            if isinstance(value, str):
                color = normalize_hex(value)
                if color:
                    items.append((color, color))
    else:
        return None

    seen: set[str] = set()
    palette: list[tuple[str, str]] = []
    for name, value in items:
        color = normalize_hex(value)
        if not color or color in seen:
            continue
        seen.add(color)
        palette.append((name, color))
    return palette


def load_palette(path: Path | None = None) -> list[tuple[str, str]]:
    return read_palette(path) or []


def ppm_bytes(color: str, size: int = SWATCH_SIZE) -> bytes:
    rgb = bytes.fromhex(color[1:])
    return f"P6\n{size} {size}\n255\n".encode("ascii") + rgb * (size * size)


def atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    if mode is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        path.parent.mkdir(mode=mode, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def ensure_swatch(color: str, directory: Path | None = None) -> Path:
    target_dir = default_cache_dir() if directory is None else directory
    path = target_dir / f"{color[1:]}.ppm"
    payload = ppm_bytes(color)
    try:
        if path.is_file() and path.stat().st_size == len(payload):
            return path
    except OSError:
        pass
    atomic_write(path, payload)
    return path


def _assign_order(
    groups: list[str],
    chosen: list[tuple[str, str]],
    prev: dict[str, str],
    rng: random.Random,
) -> dict[str, tuple[str, str]]:
    order = list(chosen)
    best = order
    best_hits = len(groups) + 1
    for _ in range(32):
        rng.shuffle(order)
        hits = sum(
            1 for group, entry in zip(groups, order) if entry[1] == prev.get(group)
        )
        if hits == 0:
            return dict(zip(groups, order))
        if hits < best_hits:
            best, best_hits = list(order), hits
    if len(best) >= 2:
        for shift in range(1, len(best)):
            rotated = best[shift:] + best[:shift]
            hits = sum(
                1 for group, entry in zip(groups, rotated) if entry[1] == prev.get(group)
            )
            if hits < best_hits:
                best, best_hits = rotated, hits
                if hits == 0:
                    break
    return dict(zip(groups, best))


def unseen_colors(palette: list[tuple[str, str]], seen: list[str] | None) -> list[str]:
    seen_set = set(seen or ())
    return [color for _, color in palette if color not in seen_set]


def pick_colors(
    groups: list[str],
    palette: list[tuple[str, str]],
    previous: dict[str, str] | None = None,
    seen: list[str] | None = None,
    rng: random.Random | None = None,
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    if not groups or not palette:
        return {}, []
    rng = rng or random.Random()
    prev = previous or {}
    by_color = {color: (name, color) for name, color in palette}
    all_colors = list(by_color)

    seen_in_palette = [color for color in (seen or ()) if color in by_color]
    seen_set = set(seen_in_palette)
    pool = [color for color in all_colors if color not in seen_set]

    if len(palette) < len(groups):
        chosen: list[tuple[str, str]] = []
        next_seen = list(seen_in_palette)
        next_seen_set = set(next_seen)
        while len(chosen) < len(groups):
            if not pool:
                pool = list(all_colors)
                next_seen = []
                next_seen_set = set()
            picked = pool.pop(rng.randrange(len(pool)))
            chosen.append(by_color[picked])
            if picked not in next_seen_set:
                next_seen.append(picked)
                next_seen_set.add(picked)
        return _assign_order(groups, chosen, prev, rng), next_seen

    if len(pool) >= len(groups):
        picked_colors = rng.sample(pool, len(groups))
        next_seen = seen_in_palette + picked_colors
        chosen = [by_color[color] for color in picked_colors]
        return _assign_order(groups, chosen, prev, rng), next_seen

    taken = list(pool)
    taken_set = set(taken)
    need = len(groups) - len(taken)
    prev_colors = set(prev.values())

    fresh_refill = [
        color for color in all_colors if color not in taken_set and color not in prev_colors
    ]
    if len(fresh_refill) >= need:
        extra = rng.sample(fresh_refill, need)
    else:
        candidates = [color for color in all_colors if color not in taken_set]
        extra = rng.sample(candidates, need)

    picked_colors = taken + extra
    chosen = [by_color[color] for color in picked_colors]
    return _assign_order(groups, chosen, prev, rng), list(picked_colors)


def load_state(path: Path) -> WallpaperState | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or type(data.get("rolled_at")) not in (int, float)
        or not isinstance(data.get("assignments"), dict)
    ):
        return None
    assignments: dict[str, Assignment] = {}
    for group, entry in data["assignments"].items():
        if (
            not isinstance(group, str)
            or not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or not isinstance(entry.get("color"), str)
            or not HEX_RE.fullmatch(entry["color"])
            or not isinstance(entry.get("swatch"), str)
        ):
            return None
        assignments[group] = {
            "name": entry["name"],
            "color": entry["color"],
            "swatch": entry["swatch"],
        }
    seen_raw = data.get("seen", [])
    if not isinstance(seen_raw, list) or any(
        not isinstance(c, str) or not HEX_RE.fullmatch(c) for c in seen_raw
    ):
        return None
    interval_raw = data.get("interval", DEFAULT_INTERVAL)
    interval = float(interval_raw) if type(interval_raw) in (int, float) and interval_raw > 0 else DEFAULT_INTERVAL
    selected_raw = data.get("selected")
    selected = selected_raw if isinstance(selected_raw, str) else None
    return {
        "version": 1,
        "interval": interval,
        "rolled_at": float(data["rolled_at"]),
        "selected": selected,
        "assignments": assignments,
        "seen": list(seen_raw),
    }


def visible_outputs(status: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                ws["output"]
                for ws in status.get("workspaces", [])
                if ws.get("visible") and ws.get("output")
            }
        )
    )


class WallpaperManager:
    def __init__(
        self,
        state_dir: Path,
        cache_dir: Path,
        colors_file: Path,
        setter: Path,
        interval: float = DEFAULT_INTERVAL,
        clock: Callable[[], float] = boottime,
        rng: random.Random | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.cache_dir = cache_dir
        self.colors_file = colors_file
        self.setter = setter
        self.interval = interval
        self.clock = clock
        self.rng = rng or random.Random()
        self.state_path = state_dir / "wallpaper-state.json"
        self.current_path = state_dir / "wallpaper-current"
        self.theme_path = state_dir / "wallpaper-theme.json"
        self.state: WallpaperState | None = load_state(self.state_path)
        self.applied_swatch: str | None = None
        self.written_swatch: str | None = None
        self.applied_theme: dict[str, Any] | None = None
        self.last_outputs: tuple[str, ...] | None = None

    def needs_roll(self, groups: list[str], palette: list[tuple[str, str]], now: float) -> bool:
        if self.state is None:
            return True
        rolled_at = self.state["rolled_at"]
        if now < rolled_at or now - rolled_at >= self.interval:
            return True
        valid_colors = {color for _, color in palette}
        assignments = self.state["assignments"]
        return any(
            group not in assignments or assignments[group]["color"] not in valid_colors
            for group in groups
        )

    def _write_current(self, swatch: str | None) -> None:
        if swatch:
            if swatch == self.written_swatch and self.current_path.exists():
                return
            atomic_write(self.current_path, (swatch + "\n").encode("utf-8"), mode=0o700)
            self.written_swatch = swatch
        else:
            if self.current_path.exists():
                self.current_path.unlink(missing_ok=True)
            self.written_swatch = None

    def _write_theme(self, bg_color: str) -> None:
        theme = bar_theme(bg_color)
        if theme != self.applied_theme or not self.theme_path.exists():
            atomic_json(self.theme_path, theme)
            self.applied_theme = theme

    def apply(self) -> None:
        if not self.setter.exists():
            return
        try:
            subprocess.run(
                ["bash", str(self.setter)],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    def roll(self, groups: list[str], selected: str | None, palette: list[tuple[str, str]], now: float) -> None:
        previous = (
            {group: entry["color"] for group, entry in self.state["assignments"].items()}
            if self.state is not None
            else {}
        )
        seen = self.state["seen"] if self.state is not None else []
        picks, next_seen = pick_colors(groups, palette, previous, seen, self.rng)
        assignments: dict[str, Assignment] = {
            group: {
                "name": name,
                "color": color,
                "swatch": str(ensure_swatch(color, self.cache_dir)),
            }
            for group, (name, color) in picks.items()
        }
        chosen = selected if selected in groups else (groups[0] if groups else None)
        self.state = {
            "version": 1,
            "interval": self.interval,
            "rolled_at": now,
            "selected": chosen,
            "assignments": assignments,
            "seen": next_seen,
        }
        atomic_json(self.state_path, self.state)

    def sync(
        self,
        groups: list[str],
        selected: str,
        outputs: tuple[str, ...] | None = None,
        *,
        force_roll: bool = False,
        force_apply: bool = False,
    ) -> bool:
        now = self.clock()
        palette = read_palette(self.colors_file)
        if palette is None:
            return False
        if not palette:
            self._write_current(None)
            changed = force_apply or self.applied_swatch is not None or (
                outputs is not None and outputs != self.last_outputs
            )
            self.applied_swatch = None
            if outputs is not None:
                self.last_outputs = outputs
            if changed:
                self.apply()
            self._write_theme("#000000")
            return changed

        rolled = force_roll or self.needs_roll(groups, palette, now)
        if rolled:
            self.roll(groups, selected, palette, now)
        else:
            assert self.state is not None
            names_by_color = {color: name for name, color in palette}
            dirty = False
            for group in groups:
                entry = self.state["assignments"][group]
                new_name = names_by_color[entry["color"]]
                if entry["name"] != new_name:
                    entry["name"] = new_name
                    dirty = True
            active = self.state["assignments"][selected]
            swatch_path = str(ensure_swatch(active["color"], self.cache_dir))
            if active["swatch"] != swatch_path or self.state["selected"] != selected:
                active["swatch"] = swatch_path
                self.state["selected"] = selected
                dirty = True
            filtered_seen = [c for c in self.state["seen"] if c in names_by_color]
            if self.state["seen"] != filtered_seen:
                self.state["seen"] = filtered_seen
                dirty = True
            if dirty:
                atomic_json(self.state_path, self.state)

        assert self.state is not None
        active_entry = self.state["assignments"].get(selected)
        swatch = active_entry["swatch"] if active_entry is not None else None
        active_color = active_entry["color"] if active_entry is not None else "#000000"
        self._write_current(swatch)

        should_apply = (
            force_apply
            or rolled
            or swatch != self.applied_swatch
            or (outputs is not None and outputs != self.last_outputs)
        )
        self.applied_swatch = swatch
        if outputs is not None:
            self.last_outputs = outputs
        if should_apply:
            self.apply()
        # Apply feh before publishing theme to avoid flashing on the old root.
        self._write_theme(active_color)
        return should_apply

    def seconds_until_roll(self, now: float | None = None) -> float | None:
        if self.state is None:
            return None
        current = self.clock() if now is None else now
        elapsed = current - self.state["rolled_at"]
        if elapsed < 0:
            return 0.0
        return max(0.0, self.interval - elapsed)


def acquire_daemon_lock(state_dir: Path, wait_seconds: float = 2.0):
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_file = (state_dir / "wallpaper-daemon.lock").open("a+", encoding="utf-8")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pid = os.getpid()
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(json.dumps([pid, process_identity(pid)]) + "\n")
            lock_file.flush()
            return lock_file
        except BlockingIOError:
            if time.monotonic() >= deadline:
                lock_file.close()
                return None
            time.sleep(0.05)


def drain_fd(fd: int) -> None:
    while True:
        try:
            if not os.read(fd, 4096):
                return
        except BlockingIOError:
            return


def watch() -> int:
    state_dir = default_state_dir()
    lost_timeout = positive_env("I3_WALLPAPER_LOST_TIMEOUT", DEFAULT_LOST_TIMEOUT)

    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    old_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

    stopped = False
    reroll_due = False

    def on_stop(_signum, _frame) -> None:
        nonlocal stopped
        stopped = True

    def on_reroll(_signum, _frame) -> None:
        nonlocal reroll_due
        reroll_due = True

    # Register SIGUSR1 before writing the PID lock.
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    signal.signal(signal.SIGUSR1, on_reroll)

    lock_file = acquire_daemon_lock(state_dir)
    if lock_file is None:
        signal.set_wakeup_fd(old_wakeup)
        os.close(wake_r)
        os.close(wake_w)
        return 0

    palette_file = colors_path()
    manager = WallpaperManager(
        state_dir=state_dir,
        cache_dir=default_cache_dir(),
        colors_file=palette_file,
        setter=source_path("wallpaper.sh"),
        interval=configured_interval(),
    )
    colors_watch = DirWatch([palette_file])

    known_groups: list[str] = []
    known_selected: str | None = None
    synced_once = False
    lost_since: float | None = None
    sock_path = str(state_dir / "controller.sock")

    def active_context() -> tuple[list[str], str] | None:
        state = manager.state
        groups = known_groups or (
            list(state["assignments"]) if state is not None else list(definitions())
        )
        if not groups:
            return None
        selected = known_selected or (
            state["selected"]
            if state is not None and state["selected"] in groups
            else groups[0]
        )
        assert selected is not None
        return groups, selected

    def sync_offline(*, palette_changed: bool = False) -> None:
        nonlocal reroll_due
        due = reroll_due or (manager.seconds_until_roll() == 0.0)
        if not due and not palette_changed:
            return
        ctx = active_context()
        if ctx is None:
            reroll_due = False
            return
        groups, selected = ctx
        reroll_due = False
        manager.sync(groups, selected, force_roll=due)

    extra_fds = [colors_watch.fd] if colors_watch.fd >= 0 else []

    try:
        while not stopped:
            sock = socket.socket(socket.AF_UNIX)
            try:
                sock.settimeout(5)
                sock.connect(sock_path)
                sock.sendall(b'{"action": "subscribe"}\n')
                sock.setblocking(False)
                lost_since = None
            except OSError:
                sock.close()
                now = time.monotonic()
                if lost_since is None:
                    lost_since = now
                elif now - lost_since >= lost_timeout:
                    break
                remaining = manager.seconds_until_roll()
                wait = 0.5 if remaining is None else min(0.5, remaining)
                if reroll_due:
                    wait = 0.0
                readable, _, _ = select.select([wake_r, *extra_fds], [], [], wait)
                if wake_r in readable:
                    drain_fd(wake_r)
                palette_changed = colors_watch.fd in readable and colors_watch.changed()
                if not stopped:
                    sync_offline(palette_changed=palette_changed)
                continue

            buf = b""
            try:
                while not stopped:
                    timeout = 0.0 if reroll_due else manager.seconds_until_roll()
                    readable, _, _ = select.select([sock, wake_r, *extra_fds], [], [], timeout)
                    if wake_r in readable:
                        drain_fd(wake_r)
                    palette_changed = colors_watch.fd in readable and colors_watch.changed()
                    if stopped:
                        break

                    disconnected = False
                    latest: dict[str, Any] | None = None
                    if sock in readable:
                        while True:
                            try:
                                chunk = sock.recv(65536)
                            except BlockingIOError:
                                break
                            except OSError:
                                disconnected = True
                                break
                            if not chunk:
                                disconnected = True
                                break
                            buf += chunk

                        while b"\n" in buf:
                            raw_line, buf = buf.split(b"\n", 1)
                            try:
                                msg = json.loads(raw_line)
                            except ValueError:
                                continue
                            if (
                                isinstance(msg, dict)
                                and msg.get("ready")
                                and isinstance(msg.get("groups"), dict)
                                and msg.get("selected") in msg["groups"]
                            ):
                                latest = msg

                    if latest is not None:
                        known_groups = list(latest["groups"])
                        known_selected = latest["selected"]
                        outputs = visible_outputs(latest)
                        force = reroll_due
                        reroll_due = False
                        manager.sync(
                            known_groups,
                            known_selected,
                            outputs=outputs,
                            force_roll=force,
                            force_apply=not synced_once,
                        )
                        synced_once = True
                    else:
                        sync_offline(palette_changed=palette_changed)

                    if disconnected:
                        lost_since = time.monotonic()
                        break
            finally:
                sock.close()

            if not stopped:
                readable, _, _ = select.select([wake_r, *extra_fds], [], [], 0.5)
                if wake_r in readable:
                    drain_fd(wake_r)
                if colors_watch.fd in readable:
                    colors_watch.changed()
    finally:
        colors_watch.close()
        signal.set_wakeup_fd(old_wakeup)
        os.close(wake_r)
        os.close(wake_w)
        try:
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.flush()
        except OSError:
            pass
        lock_file.close()
    return 0


def _read_lock_owner(lock_file) -> list[Any] | None:
    lock_file.seek(0)
    raw = lock_file.read().strip()
    if not raw:
        return None
    try:
        owner = json.loads(raw)
    except ValueError:
        return None
    if isinstance(owner, list) and len(owner) == 2 and type(owner[0]) is int:
        return owner
    return None


def reroll_command() -> int:
    state_dir = default_state_dir()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state_dir / "wallpaper-daemon.lock"
    state_path = state_dir / "wallpaper-state.json"

    with lock_path.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            owner: list[Any] | None = None
            for _ in range(10):
                owner = _read_lock_owner(lock_file)
                if owner is not None:
                    break
                time.sleep(0.02)
            if owner is None or not owner_alive(owner):
                return 1
            existing = load_state(state_path)
            before = existing["rolled_at"] if existing is not None else None
            try:
                os.kill(owner[0], signal.SIGUSR1)
            except OSError:
                return 1
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                current = load_state(state_path)
                after = current["rolled_at"] if current is not None else None
                if after is not None and after != before:
                    return 0
                time.sleep(0.02)
            return 0

        try:
            status = request("status")
            groups = list(status["groups"])
            selected = status["selected"]
        except (GroupError, KeyError, TypeError):
            groups = list(definitions())
            existing = load_state(state_path)
            selected = (
                existing["selected"]
                if existing is not None and existing["selected"] in groups
                else groups[0]
            )
        manager = WallpaperManager(
            state_dir=state_dir,
            cache_dir=default_cache_dir(),
            colors_file=colors_path(),
            setter=source_path("wallpaper.sh"),
            interval=configured_interval(),
        )
        assert selected is not None
        manager.sync(groups, selected, force_roll=True, force_apply=True)
    return 0


def status_command() -> int:
    state_dir = default_state_dir()
    state = load_state(state_dir / "wallpaper-state.json")
    if state is None:
        print("No wallpaper state", file=sys.stderr)
        return 1
    palette = load_palette()
    interval = state["interval"]
    elapsed = boottime() - state["rolled_at"]
    remaining = unseen_colors(palette, state["seen"])
    selected = state["selected"]
    active_entry = state["assignments"].get(selected) if selected is not None else None
    active_color = active_entry["color"] if active_entry is not None else "#000000"
    output: dict[str, Any] = dict(state)
    output.update(
        theme=bar_theme(active_color),
        remaining=remaining,
        remaining_count=len(remaining),
        remaining_seconds=round(max(0.0, interval - max(0.0, elapsed)), 1),
    )
    print(json.dumps(output, indent=2))
    return 0


def list_command() -> int:
    palette = read_palette()
    if palette is None:
        print(f"Invalid palette file: {colors_path()}", file=sys.stderr)
        return 1
    try:
        state = load_state(default_state_dir() / "wallpaper-state.json")
    except (GroupError, OSError):
        state = None
    seen = set(state["seen"]) if state is not None else set()
    for name, color in palette:
        mark = "seen" if color in seen else "unseen"
        print(f"{name}\t{color}\t{mark}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("watch")
    sub.add_parser("reroll")
    sub.add_parser("status")
    sub.add_parser("list")
    args = parser.parse_args(argv)
    if args.action == "watch":
        return watch()
    if args.action == "reroll":
        return reroll_command()
    if args.action == "status":
        return status_command()
    return list_command()


if __name__ == "__main__":
    sys.exit(main())
