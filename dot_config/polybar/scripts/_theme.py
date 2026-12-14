#!/usr/bin/python3
"""Polybar theme loader, parallel IPC, and DirWatch."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess

DEFAULT_THEME: dict[str, str] = {
    "foreground": "#e0e0e0",
    "primary": "#89b4fa",
    "alert": "#f38ba8",
    "accent": "#f5c2e7",
    "disabled": "#6c7086",
    "backdrop": "#d9000000",
    "focusblock": "#33ffffff",
    "selection": "#4dffffff",
    "peek_focusblock": "#d9333333",
    "peek_selection": "#d94d4d4d",
}


def peek_owner_path() -> Path:
    root = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return root / "i3-polybar-peek.owner"


def is_peeking() -> bool:
    return peek_owner_path().exists()


def theme_path() -> Path | None:
    override = os.environ.get("I3_WALLPAPER_STATE_DIR")
    if override:
        return Path(override) / "wallpaper-theme.json"
    sock = os.environ.get("I3SOCK")
    if not sock:
        try:
            sock = subprocess.check_output(
                ["i3", "--get-socketpath"], text=True, stderr=subprocess.DEVNULL, timeout=1
            ).strip()
        except (OSError, subprocess.SubprocessError):
            return None
    if not sock:
        return None
    key = hashlib.sha256((os.environ.get("DISPLAY", "") + "\0" + sock).encode()).hexdigest()[:20]
    root = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/i3-user-{os.getuid()}"))
    return root / ("i3-groups-" + key) / "wallpaper-theme.json"


def read_theme(
    target: Path | None = None,
    fallback: dict[str, str] | None = None,
) -> dict[str, str]:
    theme = dict(DEFAULT_THEME if fallback is None else fallback)
    path = theme_path() if target is None else target
    if path is None:
        return theme
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return theme
    if isinstance(data, dict):
        for key in theme:
            value = data.get(key)
            if isinstance(value, str):
                theme[key] = value
    return theme


def send_ipc_batch(items: list[tuple[str, str]]) -> None:
    if not items:
        return
    procs: list[subprocess.Popen[bytes]] = []
    for module, text in items:
        try:
            procs.append(
                subprocess.Popen(
                    ["polybar-msg", "action", module, "send", text],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
        except OSError:
            pass
    for proc in procs:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class DirWatch:
    _HEADER = struct.Struct("=iIII")

    def __init__(self, targets: list[Path]) -> None:
        self.fd = -1
        self.files: dict[tuple[int, bytes], bool] = {}
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
            if fd < 0:
                return
            dirs: dict[Path, int] = {}
            for target in targets:
                parent = target.parent
                parent.mkdir(parents=True, exist_ok=True)
                if parent not in dirs:
                    wd = libc.inotify_add_watch(fd, os.fsencode(str(parent)), 0x000002C8)
                    if wd < 0:
                        continue
                    dirs[parent] = wd
                self.files[dirs[parent], os.fsencode(target.name)] = True
            if not dirs:
                os.close(fd)
                return
            self.fd = fd
        except OSError:
            self.close()

    def changed(self) -> bool:
        if self.fd < 0:
            return False
        hit = False
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return hit
            except OSError:
                return False
            if not data:
                return hit
            offset = 0
            while offset < len(data):
                wd, mask, _, size = self._HEADER.unpack_from(data, offset)
                offset += self._HEADER.size
                name = data[offset : offset + size].split(b"\0", 1)[0]
                offset += size
                if (mask & 0x00004000) or (wd, name) in self.files:
                    hit = True

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
