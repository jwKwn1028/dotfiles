#!/usr/bin/python3
"""Edge gesture bookkeeping and fullscreen detection for top-edge-peek.py.

The state machine is fed synthetic pointer positions and the tree walk a
synthetic i3 tree, so no X server, no real Polybar, and no i3 are involved. The
watcher is imported through the package rather than by path, which would drop a
__pycache__ beside it in a directory chezmoi manages. The fixture puts the
laptop right of an external head, the layout this profile actually runs, with
the external offset downwards so the two tops differ.

The method names carry the cases. The one they under-state: crossing to the other
head at its top edge must keep the bar up rather than flap, since both positions
are the top of *a* monitor.

The tree cases guard a regression that took the external head's peek out for
whole sessions: i3 keeps a switched-away workspace in the tree with its rect and
its fullscreen window intact, so walking every workspace reported the monitor as
covered by a window nobody could see, and restarting i3 restored the same layout
rather than clearing it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("top_edge_peek", ROOT / "top-edge-peek.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

MONITORS = [(1920, 0, 1920, 1200), (0, 120, 1920, 1080)]


class Recorder:
    def __init__(self):
        self.events = []

    def make(self, enter_px=2, leave_px=40, suppressed=None):
        return module.EdgeGesture(
            on_hold_start=lambda: self.events.append("start"),
            on_hold_end=lambda: self.events.append("end"),
            enter_px=enter_px,
            leave_px=leave_px,
            suppressed=suppressed,
        )


def check(condition, message):
    if not condition:
        print(f"FAIL: {message}", file=sys.stderr)
        raise SystemExit(1)


EXTERNAL_RECT = {"x": 0, "y": 0, "width": 1920, "height": 1080}
EXTERNAL = (0, 0, 1920, 1080)


def workspace(ws_id, children=(), floating=()):
    """A workspace node, carrying the `fullscreen_mode` i3 sets on its own."""
    return {
        "type": "workspace",
        "id": ws_id,
        "name": str(ws_id),
        "rect": dict(EXTERNAL_RECT),
        "fullscreen_mode": 1,
        "nodes": list(children),
        "floating_nodes": list(floating),
    }


def fullscreen_window(win_id):
    return {
        "type": "con",
        "id": win_id,
        "window": win_id,
        "fullscreen_mode": 1,
        "rect": dict(EXTERNAL_RECT),
        "nodes": [],
        "floating_nodes": [],
    }


def tree(shown_id, workspaces):
    """One output whose content container shows `shown_id`."""
    content = {
        "type": "con",
        "name": "content",
        "id": 100,
        "focus": [shown_id],
        "nodes": list(workspaces),
        "floating_nodes": [],
    }
    output = {
        "type": "output",
        "name": "DisplayPort-1",
        "id": 10,
        "focus": [100],
        "nodes": [content],
        "floating_nodes": [],
    }
    return {"type": "root", "id": 1, "nodes": [output], "floating_nodes": []}


def main() -> int:
    rec = Recorder()
    g = rec.make()
    for _ in range(5):
        g.update(MONITORS, 2500, 0)
    check(rec.events == ["start"], f"edge should hold once, got {rec.events}")

    for y in (1, 10, 27, 40):
        g.update(MONITORS, 2500, y)
    check(rec.events == ["start"], f"bar dismissed while pointer on it: {rec.events}")

    g.update(MONITORS, 2500, 41)
    check(rec.events == ["start", "end"], f"leaving should release, got {rec.events}")

    g.update(MONITORS, 2500, 0)
    check(rec.events[-1] == "start", "gesture did not re-arm after release")

    rec = Recorder()
    g = rec.make()
    for y in (3, 50, 600, 1199):
        g.update(MONITORS, 2500, y)
    check(rec.events == [], f"non-edge positions raised the bar: {rec.events}")

    rec = Recorder()
    g = rec.make()
    g.update(MONITORS, 500, 0)
    check(rec.events == [], "y=0 outside any monitor should do nothing")
    g.update(MONITORS, 500, 120)
    check(rec.events == ["start"], f"offset monitor top missed, got {rec.events}")
    g.update(MONITORS, 500, 161)
    check(rec.events == ["start", "end"], f"offset monitor leave missed: {rec.events}")

    rec = Recorder()
    g = rec.make()
    g.update(MONITORS, 500, 120)
    g.update(MONITORS, 2500, 0)
    check(rec.events == ["start"], f"crossing heads at the edge flapped: {rec.events}")

    g.update(MONITORS, 9000, 9000)
    check(rec.events == ["start", "end"], f"unknown position held on: {rec.events}")

    rec = Recorder()
    g = rec.make()
    g.release()
    check(rec.events == [], "release with no hold emitted an event")
    g.update(MONITORS, 2500, 0)
    g.release()
    g.release()
    check(rec.events == ["start", "end"], f"release not idempotent: {rec.events}")

    calls = []

    def external_is_fullscreen(monitors, x, y):
        calls.append((x, y))
        return x < 1920

    rec = Recorder()
    g = rec.make(suppressed=external_is_fullscreen)
    for _ in range(5):
        g.update(MONITORS, 500, 120)
    check(rec.events == [], f"peeked over a fullscreen screen: {rec.events}")
    check(len(calls) == 1, f"asked i3 once per poll, not once per entry: {calls}")

    g.update(MONITORS, 500, 161)
    g.update(MONITORS, 2500, 0)
    check(rec.events == ["start"], f"free head should still peek: {rec.events}")

    left_behind = workspace(7, children=[fullscreen_window(42)])
    empty = workspace(9)

    check(
        module.fullscreen_rects(tree(9, [left_behind, empty])) == [],
        "fullscreen left on a hidden workspace still covered the monitor",
    )
    check(
        module.fullscreen_rects(tree(7, [left_behind, empty])) == [EXTERNAL],
        "fullscreen on the displayed workspace went unnoticed",
    )
    check(
        module.fullscreen_rects(
            tree(9, [left_behind, workspace(9, floating=[fullscreen_window(43)])])
        )
        == [EXTERNAL],
        "floating fullscreen on the displayed workspace went unnoticed",
    )
    check(
        module.fullscreen_rects(tree(9, [empty])) == [],
        "a workspace's own fullscreen_mode counted as a fullscreen window",
    )
    check(module.fullscreen_rects({}) == [], "empty tree produced rects")
    check(module.fullscreen_rects([]) == [], "unreachable i3 produced rects")

    check(motion_subscription(1) == (True, [True]), "XI 2.1 motion subscription failed")
    check(motion_subscription(1, rejected=True) == (False, [True]),
          "async XISelectEvents error did not disable event waits")
    check(motion_subscription(0) == (False, []), "XI 2.0 tried to subscribe to motion")

    hidden = watch_waits([(2500, 600)] * 3)
    check(hidden.waits == 3, "a still pointer away from the edge was polled, not waited for")
    check(all(timeout is not None and timeout <= 1 for timeout in hidden.timeouts),
          f"waited for motion without a timeout, so a warped pointer goes unseen: {hidden.timeouts}")
    check(watch_waits([(2500, 0)] * 3).waits == 0, "a shown bar stopped polling; a warped pointer would keep it up")
    check(watch_waits([(2500, 0), (2500, 0), (2500, 600)]).waits == 1, "waiting did not resume once the bar hid")
    check(watch_waits([(2500, 600)] * 3, motion=False).waits == 0, "without XInput the watcher did not poll")
    shown = watch_waits([(2500, 0)] * 100, moving=True)
    check(shown.peak <= 3, f"motion events piled up while the bar was shown: {shown.peak} queued")

    print("PASS: top-edge peek gesture and motion waits")
    return 0


class Stop(Exception):
    pass


def motion_subscription(minor_version, *, rejected=False):
    requests = []

    def sync():
        if rejected:
            requests[-1][0]._set_error(RuntimeError("XISelectEvents rejected"))

    connection = SimpleNamespace(
        get_extension_major=lambda _: 131,
        send_request=lambda request, watches_errors: requests.append((request, watches_errors)),
    )
    display = SimpleNamespace(display=connection, has_extension=lambda _: True, sync=sync)
    version = SimpleNamespace(major_version=2, minor_version=minor_version)
    with patch.object(module.xinput, "XIQueryVersion", return_value=version):
        listening = module.listen_for_motion(display, 1)
    return listening, [watches_errors for _, watches_errors in requests]


def watch_waits(positions, motion=True, moving=False):
    """Record waits, timeouts, and peak queue size with three events per poll when moving."""
    display = SimpleNamespace(queued=0, waits=0, timeouts=[], peak=0)
    display.pending_events = lambda: display.queued
    display.next_event = lambda: setattr(display, "queued", display.queued - 1)

    def query_pointer():
        if not positions:
            raise Stop
        if moving:
            display.queued += 3
            display.peak = max(display.peak, display.queued)
        x, y = positions.pop(0)
        return SimpleNamespace(root_x=x, root_y=y)

    def select(_read, _write, _error, timeout=None):
        display.waits += 1
        display.timeouts.append(timeout)
        display.queued = 1
        return [display], [], []

    saved = module.read_monitors, module.listen_for_motion, module.select
    module.read_monitors = lambda root: MONITORS
    module.listen_for_motion = lambda display, root: motion
    module.select = SimpleNamespace(select=select)
    try:
        module.watch(display, SimpleNamespace(query_pointer=query_pointer), Recorder().make(), 0)
    except Stop:
        pass
    finally:
        module.read_monitors, module.listen_for_motion, module.select = saved
    return display


if __name__ == "__main__":
    sys.exit(main())
