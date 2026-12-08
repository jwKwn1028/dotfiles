#!/usr/bin/env python3
"""Exercise modifier release and focus guards without sending real X11 input."""

import os
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


SOURCE = Path(__file__).resolve().parent.parent / "executable_ghostty-tmux-mode"
if not SOURCE.exists():
    SOURCE = SOURCE.with_name("ghostty-tmux-mode")
os.environ["GHOSTTY_TMUX_MODE_LOG"] = ""  # Keep test runs out of the restore log.
main = runpy.run_path(str(SOURCE))["main"]
GLOBALS = main.__globals__


class FakeDisplay:
    def __init__(self, held=(), focus=(42, 42), wm_class=("i3-group-1", "com.mitchellh.ghostty")):
        self.held = iter(held)
        self.focus = iter(focus)
        self.wm_class = wm_class
        self.reads = 0
        self.root = SimpleNamespace(get_full_property=lambda *_: SimpleNamespace(value=[next(self.focus)]))

    def create_resource_object(self, kind, _):
        assert kind == "window"
        return SimpleNamespace(get_wm_class=lambda: self.wm_class)

    def has_extension(self, _):
        return True

    def screen(self):
        return SimpleNamespace(root=self.root)

    def intern_atom(self, _):
        return 1

    def get_modifier_mapping(self):
        return [[*range(1, 9), 9]]

    def keycode_to_keysym(self, code, _):
        return GLOBALS["XK"].XK_Caps_Lock if code == 9 else code

    def query_keymap(self):
        self.reads += 1
        bitmap = bytearray(32)
        for code in next(self.held, ()):
            bitmap[code // 8] |= 1 << (code % 8)
        return bitmap

    def keysym_to_keycode(self, sym):
        return sym % 255 + 1

    def sync(self):
        pass


class GhosttyModeTests(unittest.TestCase):
    def invoke(self, display, *, argv=("on",), grabbed=False, clock=None, extra=None):
        self.input = Mock()
        self.sleep = Mock(side_effect=lambda _: self.input.assert_not_called())
        guard = Mock(return_value=grabbed)
        clock = clock or Mock(return_value=0)
        patches = dict(keyboard_grabbed=guard, time=SimpleNamespace(monotonic=clock, sleep=self.sleep), **(extra or {}))
        with patch.object(GLOBALS["display"], "Display", return_value=display), \
                patch.object(GLOBALS["xtest"], "fake_input", self.input), \
                patch.dict(GLOBALS, **patches), \
                patch("sys.argv", [str(SOURCE), *argv]):
            result = main()
        return result, guard

    def test_released_modifiers_use_one_keymap_and_send_the_whole_binding(self):
        display = FakeDisplay()
        result, guard = self.invoke(display)
        self.assertEqual(result, 0)
        self.assertEqual(display.reads, 1)
        guard.assert_called_once_with(display, display.root)
        presses = self.input.call_args_list[:4]
        releases = self.input.call_args_list[4:]
        self.assertEqual(len(releases), 4)
        self.assertTrue(all(call.args[1] == GLOBALS["X"].KeyPress for call in presses))
        self.assertTrue(all(call.args[1] == GLOBALS["X"].KeyRelease for call in releases))
        self.assertEqual([call.args[2] for call in presses], [call.args[2] for call in reversed(releases)])

    def test_waits_until_every_modifier_and_trigger_key_is_released_but_ignores_caps_lock(self):
        display = FakeDisplay(held=[(8, 40), (40,), (9,)])
        result, _ = self.invoke(display)
        self.assertEqual(result, 0)
        self.assertEqual(display.reads, 3)
        self.assertEqual(self.sleep.call_args_list, [call(0.01), call(0.01)])

    def test_held_modifier_times_out_without_sending_input(self):
        display = FakeDisplay(held=[(8,)])
        result, guard = self.invoke(display, clock=Mock(side_effect=[0, 1.01]))
        self.assertEqual(result, 1)
        self.assertEqual(display.reads, 1)
        self.input.assert_not_called()
        guard.assert_not_called()

    def test_focus_change_cancels_without_sending_input(self):
        result, guard = self.invoke(FakeDisplay(focus=(42, 43)))
        self.assertEqual(result, 1)
        self.input.assert_not_called()
        guard.assert_not_called()

    def test_keyboard_grab_cancels_without_sending_input(self):
        result, guard = self.invoke(FakeDisplay(), grabbed=True)
        self.assertEqual(result, 1)
        self.input.assert_not_called()
        guard.assert_called_once()

    def test_restored_on_attach_waits_without_timeout_and_retries_after_focus_flicker(self):
        # start=10 (other window), wait_for_focus -> focus flickered to 11 before send -> retry wait_for_focus -> 42.
        wait = Mock(side_effect=[True, True])
        display = FakeDisplay(focus=(10, 11, 11, 42))
        result, _ = self.invoke(
            display,
            argv=("on", "--tmux-client", "999", "--on-attach"),
            extra=dict(client_window=Mock(return_value=(42, True)), wait_for_focus=wait, tmux_uptime=lambda: ""),
        )
        self.assertEqual(result, 0)
        self.assertEqual(wait.call_count, 2)
        self.assertTrue(all(c.kwargs.get("timeout") is None for c in wait.call_args_list))
        self.assertEqual(len(self.input.call_args_list), 8)

    def test_focus_in_hook_absorbs_brief_dual_monitor_focus_flicker(self):
        wait = Mock(return_value=True)
        display = FakeDisplay(focus=(10, 42))
        result, _ = self.invoke(
            display,
            argv=("on", "--tmux-client", "999"),
            extra=dict(client_window=Mock(return_value=(42, False)), wait_for_focus=wait),
        )
        self.assertEqual(result, 0)
        wait.assert_called_once()
        self.assertEqual(wait.call_args.kwargs.get("timeout"), 0.5)
        self.assertEqual(len(self.input.call_args_list), 8)


if __name__ == "__main__":
    unittest.main()
