#!/usr/bin/python3
"""Peek Polybar at the screen edge without intercepting clicks.

Own only bars opened by this helper; drop holds on monitor changes."""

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

from Xlib import display as xdisplay
from Xlib import error
from Xlib.ext import xinput

ENTER_PX = 2
LEAVE_PX = 40
POLL_SECONDS = 0.025
WARP_CHECK_SECONDS = 1.0
MONITOR_REFRESH_SECONDS = 5.0


class StopWatcher(Exception):
    pass


class EdgeGesture:
    """Hysteresis over the pointer's distance from the top of its monitor."""

    def __init__(
        self, on_hold_start, on_hold_end, enter_px, leave_px, suppressed=None
    ):
        self.on_hold_start = on_hold_start
        self.on_hold_end = on_hold_end
        self.enter_px = enter_px
        self.leave_px = leave_px
        self.suppressed = suppressed or (lambda monitors, x, y: False)
        self.holding = False
        self.blocked = False

    def update(self, monitors, x, y) -> None:
        top = monitor_top(monitors, x, y)
        if top is None:
            self.release()
            return

        offset = y - top
        if self.holding:
            if offset > self.leave_px:
                self.holding = False
                self.on_hold_end()
            return

        if self.blocked:
            if offset > self.leave_px:
                self.blocked = False
            return

        if offset <= self.enter_px:
            if self.suppressed(monitors, x, y):
                self.blocked = True
                return
            self.holding = True
            self.on_hold_start()

    def release(self) -> None:
        self.blocked = False
        if self.holding:
            self.holding = False
            self.on_hold_end()


def monitor_top(monitors, x, y):
    """Top edge of the monitor under the pointer, or None if there is none."""
    for mx, my, width, height in monitors:
        if mx <= x < mx + width and my <= y < my + height:
            return my
    return None


def i3_tree():
    """i3's layout tree, or None when the IPC call fails."""
    try:
        return json.loads(
            subprocess.run(
                ["i3-msg", "-t", "get_tree"],
                check=True,
                capture_output=True,
                text=True,
                timeout=2,
            ).stdout
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def shown_children(node):
    """Walk visible children using the workspace parent's first focus entry."""
    children = list(node.get("nodes") or [])
    children.extend(node.get("floating_nodes") or [])

    focus = node.get("focus") or []
    shown = focus[0] if focus else None
    return [
        child
        for child in children
        if not isinstance(child, dict)
        or child.get("type") != "workspace"
        or child.get("id") == shown
    ]


def fullscreen_rects(tree=None):
    """Return visible fullscreen X11 window rectangles from the supplied tree."""
    if tree is None:
        tree = i3_tree()
    if not isinstance(tree, dict):
        return []

    rects = []
    pending = [tree]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        if node.get("window") is not None and node.get("fullscreen_mode"):
            rect = node.get("rect") or {}
            rects.append(
                (
                    rect.get("x", 0),
                    rect.get("y", 0),
                    rect.get("width", 0),
                    rect.get("height", 0),
                )
            )
        pending.extend(shown_children(node))
    return rects


def monitor_is_fullscreen(monitors, x, y) -> bool:
    """Avoid peeking another bar when this monitor is fullscreen."""
    for mx, my, width, height in monitors:
        if mx <= x < mx + width and my <= y < my + height:
            return any(
                fx <= mx
                and fy <= my
                and fx + fw >= mx + width
                and fy + fh >= my + height
                for fx, fy, fw, fh in fullscreen_rects()
            )
    return False


def read_monitors(root):
    try:
        reply = root.xrandr_get_monitors()
    except Exception:
        return []
    return [
        (m.x, m.y, m.width_in_pixels, m.height_in_pixels)
        for m in reply.monitors
        if m.width_in_pixels > 0 and m.height_in_pixels > 0
    ]


def listen_for_motion(display, root) -> bool:
    try:
        if not display.has_extension(xinput.extname):
            return False
        # XI 2.1 reports motion during grabs.
        opcode = display.display.get_extension_major(xinput.extname)
        version = xinput.XIQueryVersion(
            display=display.display, opcode=opcode, major_version=2, minor_version=1
        )
        if (version.major_version, version.minor_version) < (2, 1):
            return False
        select_error = error.CatchError()
        xinput.XISelectEvents(
            display=display.display,
            opcode=opcode,
            window=root,
            masks=[(xinput.AllMasterDevices, xinput.RawMotionMask)],
            onerror=select_error,
        )
        display.sync()
    except Exception:
        return False
    return select_error.get_error() is None


def drain(display) -> None:
    for _ in range(display.pending_events()):
        display.next_event()


def wait_for_motion(display, timeout) -> None:
    if not display.pending_events():
        select.select([display], [], [], timeout)
    drain(display)


def watch(display, root, gesture, poll) -> None:
    monitors = read_monitors(root)
    refreshed = time.monotonic()
    motion = listen_for_motion(display, root)
    while True:
        now = time.monotonic()
        if now - refreshed >= MONITOR_REFRESH_SECONDS:
            monitors = read_monitors(root)
            refreshed = now
        pointer = root.query_pointer()
        gesture.update(monitors, pointer.root_x, pointer.root_y)
        time.sleep(poll)
        if not motion:
            continue
        if gesture.holding:
            drain(display)
        else:
            wait_for_motion(display, WARP_CHECK_SECONDS)  # Warps emit no raw motion.


def peek_command(script: Path, holder_pid: str, action: str) -> None:
    try:
        subprocess.run(
            [str(script), action, holder_pid],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def runtime_lock():
    runtime_dir = Path(
        os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    )
    runtime_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (runtime_dir / "i3-top-edge-peek.lock").open("a+")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    return lock_file


def positive_number(name, fallback):
    raw = os.environ.get(name, "")
    try:
        value = float(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def main() -> int:
    lock_file = runtime_lock()
    if lock_file is None:
        return 0

    script = Path(__file__).resolve().parent / "polybar-peek.sh"
    holder_pid = str(os.getpid())
    enter_px = positive_number("I3_POLYBAR_EDGE_ENTER_PX", ENTER_PX)
    leave_px = positive_number("I3_POLYBAR_EDGE_LEAVE_PX", LEAVE_PX)
    poll = positive_number("I3_POLYBAR_EDGE_POLL_MS", POLL_SECONDS * 1000) / 1000

    gesture = EdgeGesture(
        on_hold_start=lambda: peek_command(script, holder_pid, "--hold-start"),
        on_hold_end=lambda: peek_command(script, holder_pid, "--hold-end"),
        enter_px=enter_px,
        leave_px=leave_px,
        suppressed=monitor_is_fullscreen,
    )

    def stop(_signum, _frame):
        raise StopWatcher

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    try:
        while True:
            try:
                display = xdisplay.Display()
                watch(display, display.screen().root, gesture, poll)
            except StopWatcher:
                raise
            except Exception:
                gesture.release()
                time.sleep(1)
    except (StopWatcher, KeyboardInterrupt):
        return 0
    finally:
        gesture.release()
        lock_file.close()


if __name__ == "__main__":
    sys.exit(main())
