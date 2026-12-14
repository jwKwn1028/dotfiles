#!/usr/bin/python3
"""Group identities, snapshot portability, and relocation guards."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workspace_groups import SCRATCH_CLASS, GroupError, filtered_tree, identity, number  # noqa: E402
from group_controller import Controller  # noqa: E402

path = ROOT / "i3-resurrect-state.py"
if not path.exists():
    path = ROOT / "executable_i3-resurrect-state.py"
spec = importlib.util.spec_from_file_location("group_snapshot", path)
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)

path = ROOT / "workspace-groups.py"
if not path.exists():
    path = ROOT / "executable_workspace-groups.py"
spec = importlib.util.spec_from_file_location("group_entry", path)
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)


def workspace(num, windows=()):
    return dict(type="workspace", id=num, num=num, name=str(num), nodes=[
        dict(id=value, window=value, window_properties={"class": "Example"}) for value in windows])


class GroupTests(unittest.TestCase):
    def test_roundtrip_and_stable_indices(self):
        groups = {"C": 2, "A": 0}
        for group in groups:
            for slot in range(1, 11):
                self.assertEqual(identity(number(group, slot, groups), groups), (group, slot))
        self.assertIsNone(identity(11, groups))
        for value in (-1, 0, 31, None):
            self.assertIsNone(identity(value))
        for slot in (0, 11):
            with self.assertRaises(GroupError):
                number("B", slot)

    def test_snapshot_capture_filters_other_groups_and_shown_scratch(self):
        a, b, c = workspace(1, [101]), workspace(13, [113]), workspace(21, [121])
        b["nodes"].append(dict(id=999, window=999,
                               window_properties={"class": "com.mitchellh.ghostty.scratchpad"}))
        tree = dict(type="root", nodes=[a, b, c])
        before = copy.deepcopy(tree)
        captured = filtered_tree(tree, "B")
        self.assertEqual([node["num"] for node in captured["nodes"]], [13])
        self.assertEqual([node["window"] for node in captured["nodes"][0]["nodes"]], [113])
        self.assertEqual(tree, before)

    def test_ordinary_relocation_cannot_request_another_group(self):
        con = SimpleNamespace(window=123, workspace=lambda: SimpleNamespace(name="14", num=14))
        controller = object.__new__(Controller)
        controller.groups = {"A": 0, "B": 1, "C": 2}
        controller.tree = lambda: SimpleNamespace(find_by_id=lambda _: con)
        controller.command = lambda _: self.fail("No IPC move may be issued")
        with self.assertRaisesRegex(GroupError, "cannot cross"):
            controller.move(99, "14", "C", 4)
        with self.assertRaisesRegex(GroupError, "source changed"):
            controller.move(99, "4", "A", 5)

    def test_duplicate_numeric_identities_reject_actions(self):
        controller = object.__new__(Controller)
        controller.groups = {"A": 0, "B": 1}
        controller.i3 = SimpleNamespace(get_tree=lambda: SimpleNamespace(workspaces=lambda: [
            SimpleNamespace(num=11), SimpleNamespace(num=11)]))
        with self.assertRaisesRegex(GroupError, "Multiple workspaces"):
            controller.tree()


class EntryTests(unittest.TestCase):
    def test_read_requests_leave_subscriber_snapshot_valid_but_errors_and_events_refresh(self):
        import queue
        from collections import deque

        subscriber = mock.Mock()
        received, refreshes = [], []
        subscriber.sendall.side_effect = lambda data: received.append(json.loads(data))
        current = [None]
        connected = [True]
        controller = mock.Mock(ready=True)

        def initialize():
            connected[0], controller.ready = True, True

        def available():
            if not connected[0]:
                raise OSError("i3 is down")

        def dispatch(action, **values):
            if current[0] == "failed read":
                connected[0] = False
                raise OSError("i3 is down")
            return True

        def bar_status():
            refreshes.append(current[0])
            available()
            return dict(ready=controller.ready)

        controller.initialize.side_effect = initialize
        controller.i3.get_version.side_effect = available
        controller.dispatch.side_effect = dispatch
        controller.bar_status.side_effect = bar_status
        actions = ["status", "window-menu", "session-view", "placement", "restore-status", "restore-ready",
                   "restore-session-status", "restore-session-ready", "restore-session-missing"]
        script = deque([("subscribe", ("client", subscriber, dict(action="subscribe"))),
                        *[(action, ("client", mock.Mock(), dict(action=action))) for action in actions],
                        ("mutation", ("client", mock.Mock(), dict(action="select", group="B"))),
                        ("failed read", ("client", mock.Mock(), dict(action="status"))),
                        ("disconnected", ("disconnected", "down", None)),
                        ("reconnect", ("reconnect", "", None)),
                        ("stop", ("client", mock.Mock(), dict(action="stop")))])

        class Events:
            def get(self, timeout):
                current[0], event = script.popleft()
                return event

            def get_nowait(self):
                raise queue.Empty

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(entry, "session_dir", return_value=Path(directory)), \
                mock.patch.object(entry, "socket_path", return_value="unused"), \
                mock.patch.object(entry.socket, "socket"), \
                mock.patch.object(entry.signal, "signal"), \
                mock.patch.object(entry.threading, "Thread"), \
                mock.patch.object(entry.queue, "SimpleQueue", return_value=Events()), \
                mock.patch.object(entry.time, "monotonic", return_value=10), \
                mock.patch.dict(sys.modules, i3ipc=SimpleNamespace(Connection=lambda **_: controller.i3)), \
                mock.patch("group_controller.Controller", return_value=controller), \
                mock.patch("group_restore.Restore", return_value=mock.Mock()):
            entry.serve()
        self.assertFalse(script)
        self.assertEqual(refreshes, ["subscribe", "mutation", "failed read", "disconnected", "reconnect", "stop"])
        self.assertEqual(received, [dict(ready=True), dict(ready=False), dict(ready=True)])

    def test_legacy_workers_match_but_controller_processes_do_not(self):
        for command in ("bash /cfg/i3/focus-tracker.sh", "bash /cfg/i3/snap-watcher.sh",
                        "/venvs/autotiling/bin/python /opt/bin/autotiling",
                        "/usr/bin/python3 /cfg/i3/overflow-watcher.py -d"):
            self.assertTrue(entry.LEGACY.search(command), command)
        for command in ("/usr/bin/python3 /cfg/i3/workspace-groups.py serve",
                        "bash /cfg/i3/kakaotalk-float-watcher.sh", "vim /cfg/i3/snap-watcher.sh"):
            self.assertFalse(entry.LEGACY.search(command), command)

    def test_bar_shows_selected_group_slots_and_inactive_urgency(self):
        groups = {"A": 0, "B": 1, "C": 2}
        workspaces = [dict(num=num, name=name, focused=num == 13, visible=num in (11, 13),
                           urgent=num == 25, output="eDP")
                      for num, name in ((1, "1"), (11, "11"), (13, "13: project"), (25, "25"))]
        windows = [dict(id=num, name="", group=list(identity(num, groups))) for num in (13, 25)]
        text = entry.bar_text(dict(ready=True, selected="B", groups=groups, workspaces=workspaces,
                                   windows=windows))
        self.assertIn(" C! ", text)
        self.assertNotIn("select A:", text)
        self.assertIn("select B:", text)
        self.assertIn("switch 3 --group B --click:", text)
        self.assertIn("select C:", text)
        self.assertNotIn("switch 5", text)
        self.assertNotIn(" 13 ", text)
        self.assertIn("cycle 1 --group B:", text)
        boundary = text.index("%{A4:", 1)
        tabs, slots = text[:boundary], text[boundary:]
        self.assertIn("group-relative 1 --quiet:", tabs)
        self.assertNotIn("cycle", tabs)
        self.assertNotIn("group-relative", slots)
        self.assertIn("unavailable", entry.bar_text(dict(ready=False)))
        theme = dict(foreground="#1a1b26", primary="#0f2f7a", alert="#991b1b", disabled="#4b5563",
                     focusblock="#26000000", backdrop="#d9f8f9fe", peek_focusblock="#d9d3d4d8")
        status = dict(ready=True, selected="B", groups=groups, workspaces=workspaces, windows=windows)
        bare = entry.bar_text(status, theme, peek=False)
        self.assertNotIn("#d9f8f9fe", bare)
        self.assertIn("%{B#26000000}", bare)
        peeking = entry.bar_text(status, theme, peek=True)
        self.assertIn("%{B#d9f8f9fe}", peeking)
        self.assertIn("%{B#d9d3d4d8}", peeking)
        self.assertIn("%{B-}", peeking)
        self.assertNotIn("%{{B-}}", peeking)
        unavail_peek = entry.bar_text(dict(ready=False), theme, peek=True)
        self.assertIn("%{B#d9f8f9fe}", unavail_peek)
        self.assertTrue(unavail_peek.endswith("%{B-}"))
        self.assertNotIn("%{{B-}}", unavail_peek)


class SnapshotGroupsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state, self.meta = self.root / "state", self.root / "meta"
        self.state.mkdir()
        self.meta.mkdir()

    def make_snapshot(self, group):
        num = number(group, 4)
        name = f"{num}: project"
        tree = dict(type="root", nodes=[dict(workspace(num, [101]), name=name)])
        snapshot.capture_group(self.meta, tree, group)
        layout = dict(name=name, nodes=[dict(swallows=[dict(instance=f"^ghostty-ws{num}__project-1$")])])
        program = dict(command=["ghostty", f"--x11-instance-name=ghostty-ws{num}__project-1",
                                "--initial-command=echo 14 /tmp/24 https://example.test/34"], working_directory="/tmp")
        for kind, value in (("layout", layout), ("programs", [program])):
            (self.state / f"workspace_{snapshot.file_id(name)}_{kind}.json").write_text(json.dumps(value))
        (self.meta / "ghostty-sessions.json").write_text(json.dumps([
            dict(workspace=name, window_id="101", cwd="/tmp", sessions=[])]))
        snapshot.normalize_group(self.state, self.meta, group)

    def test_all_source_destination_pairs_and_unique_launches(self):
        for source in ("A", "B", "C"):
            self.make_snapshot(source)
            self.assertEqual((self.meta / "workspaces.txt").read_text(), "4\n")
            for destination in ("A", "B", "C"):
                with self.subTest(source=source, destination=destination):
                    directory = self.root / (source + destination)
                    directory.mkdir()
                    occupied = number(destination, 1)
                    tree = dict(type="root", nodes=[workspace(occupied, [999])])
                    before = copy.deepcopy(tree)
                    operation = uuid.uuid4().hex
                    plan = snapshot.prepare_restore(self.state, self.meta, tree, directory,
                                                    destination, operation)
                    target = number(destination, 4)
                    self.assertEqual(plan[0]["workspace"], str(target))
                    programs = snapshot.read_json(directory / f"workspace_{target}_programs.json")
                    launch = programs[0]["group_launch"]
                    self.assertEqual((launch["group"], launch["slot"]), (destination, 4))
                    self.assertIn("--initial-command=echo 14 /tmp/24 https://example.test/34", programs[0]["command"])
                    self.assertIn("--gtk-single-instance=false", programs[0]["command"])
                    layout = snapshot.read_json(directory / f"workspace_{target}_layout.json")
                    self.assertEqual(layout["nodes"][0]["swallows"], [{"instance": "^never-" + launch["token"] + "$"}])
                    self.assertNotIn("never-", json.dumps(launch["match"]))
                    self.assertTrue(launch["match"])
                    self.assertEqual(tree, before)

    def test_flatpak_launch_passes_token_into_sandbox(self):
        command = ["flatpak", "run", "app.zen_browser.zen", "--new-window"]
        previous = [*command[:2], "--env=I3_GROUP_LAUNCH=old", "--env=DESKTOP_STARTUP_ID=old", *command[2:]]
        programs = [dict(command=previous, working_directory="/tmp")]
        entry, = snapshot.launch_plan(dict(nodes=[]), programs, uuid.uuid4().hex, "A", 1)
        token = entry["group_launch"]["token"]
        self.assertEqual(entry["command"], [*command[:2], f"--env=I3_GROUP_LAUNCH={token}",
                                            f"--env=DESKTOP_STARTUP_ID={token}", *command[2:]])

    def test_full_destination_shares_only_its_own_slots(self):
        self.make_snapshot("A")
        tree = dict(type="root", nodes=[workspace(num, [1000 + num]) for num in range(11, 21)])
        directory = self.root / "restore"
        directory.mkdir()
        plan = snapshot.prepare_restore(self.state, self.meta, tree, directory, "B", uuid.uuid4().hex)
        self.assertEqual(plan, [dict(source_workspace="4", workspace="14", merging=True, layout=True)])
        self.assertEqual(snapshot.read_json(directory / "preserved_14.json"), [1014])

    def test_restore_slots_keep_their_display(self):
        pool = list(range(1, 11))
        cases = (
            ([3], {}, [3]),
            ([1], {1: [1]}, [2]),
            ([4], {4: [4]}, [3]),
            ([1, 2], {1: [1], 2: [2]}, [3, 4]),
            ([1, 4], {n: [n] for n in range(1, 10)}, [1, 10]),
        )
        for saved, occupied, expected in cases:
            with self.subTest(saved=saved, occupied=sorted(occupied)):
                self.assertEqual(snapshot.restore_slots(saved, pool, occupied), expected)
        self.assertEqual(snapshot.restore_slots([3], list(range(21, 31)), {}), [23])

    def test_unsupported_launch_rejected_before_desktop_work(self):
        self.make_snapshot("B")
        path = self.state / "workspace_4_programs.json"
        path.write_text(json.dumps([dict(command=["xdg-open", "https://example.test"], working_directory="/tmp")]))
        directory = self.root / "restore"
        directory.mkdir()
        with self.assertRaisesRegex(ValueError, "ownership"):
            snapshot.prepare_restore(self.state, self.meta, dict(type="root", nodes=[]), directory,
                                     "C", uuid.uuid4().hex)

    def test_unpaired_placeholders_open_without_layout(self):
        self.make_snapshot("C")
        path = self.state / "workspace_4_programs.json"
        programs = json.loads(path.read_text())
        path.write_text(json.dumps(programs * 2))
        directory = self.root / "restore"
        directory.mkdir()
        plan = snapshot.prepare_restore(self.state, self.meta, dict(type="root", nodes=[]), directory,
                                        "A", uuid.uuid4().hex)
        self.assertFalse(plan[0]["layout"])
        layout = snapshot.read_json(directory / "workspace_4_layout.json")
        self.assertEqual((layout["nodes"], layout["floating_nodes"]), ([], []))
        launches = [entry["group_launch"] for entry in snapshot.read_json(directory / "workspace_4_programs.json")]
        self.assertEqual([launch["mark"] for launch in launches], [None, None])
        self.assertEqual(len({launch["token"] for launch in launches}), 2)

    def test_missing_appimage_resolves_to_newest_version(self):
        self.make_snapshot("A")
        apps = self.root / "apps"
        apps.mkdir()
        current = apps / "helium-0.19.4.1-x86_64.AppImage"
        current.write_text("")
        path = self.state / "workspace_4_programs.json"
        path.write_text(json.dumps([dict(command=[str(apps / "helium-0.14.5.1-x86_64.AppImage"), "--new-window",
                                                  "https://example.test"], working_directory="/tmp")]))
        directory = self.root / "restore"
        directory.mkdir()
        snapshot.prepare_restore(self.state, self.meta, dict(type="root", nodes=[]), directory, "B", uuid.uuid4().hex)
        command = snapshot.read_json(directory / "workspace_14_programs.json")[0]["command"]
        self.assertEqual(command, [str(current), "--new-window", "https://example.test"])

    def test_empty_group_does_not_publish(self):
        with self.assertRaisesRegex(ValueError, "no savable"):
            snapshot.capture_group(self.meta, dict(type="root", nodes=[workspace(1, [1])]), "B")
        self.assertFalse((self.meta / "workspaces.txt").exists())


class ShellClientTests(unittest.TestCase):
    def setUp(self):
        import workspace_groups
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        runtime = Path(self.temporary.name)
        self.env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), DISPLAY=":7",
                        I3SOCK=str(runtime / "i3" / "ipc-socket.42"))
        self.env.pop("I3_GROUP_HELPER", None)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.directory = workspace_groups.session_dir()
        self.directory.mkdir(parents=True)
        self.client = ROOT / "workspace-action.sh"
        if not self.client.exists():
            self.client = ROOT / "executable_workspace-action.sh"

    def exchange(self, args, *replies):
        received = []
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.directory / "controller.sock"))
            server.listen(1)
            server.settimeout(5)

            def serve():
                for reply in replies:
                    client, _ = server.accept()
                    with client, client.makefile("rb") as stream:
                        received.append(json.loads(stream.readline()))
                        client.sendall(reply.encode() + b"\n")

            thread = threading.Thread(target=serve)
            thread.start()
            result = subprocess.run(["/bin/sh", str(self.client), *args], env=self.env,
                                    capture_output=True, text=True, timeout=10)
            thread.join(5)
        (self.directory / "controller.sock").unlink()
        self.stdout = result.stdout
        self.received = received
        return result.returncode, received[0] if received else None

    def run_client(self, *args):
        return subprocess.run(["/bin/sh", str(self.client), *args], env=self.env,
                              capture_output=True, text=True, timeout=10).returncode

    def test_requests_match_the_python_client(self):
        code, request = self.exchange(["switch", "3", "--group", "B", "--click"],
                                      '{"ok": true, "result": false}')
        self.assertEqual(code, 0)
        self.assertEqual(request, dict(action="switch", quiet=False, value="3", group="B", click=True))
        code, request = self.exchange(["group-relative", "-1", "--quiet"], '{"ok": true, "result": true}')
        self.assertEqual((code, request), (0, dict(action="group-relative", quiet=True, value="-1")))
        code, request = self.exchange(["select", "A"], '{"ok": true, "result": true}')
        self.assertEqual(request, dict(action="select", quiet=False, group="A"))

    def test_placement_and_errors_set_the_exit_status(self):
        self.assertEqual(self.exchange(["placement", "42"], '{"ok": true, "result": true}')[0], 0)
        self.assertEqual(self.exchange(["placement", "42"], '{"ok": true, "result": false}')[0], 1)
        self.assertEqual(self.exchange(["kill-begin"], '{"ok": false, "error": "no"}')[0], 1)
        self.assertEqual(self.run_client("kill-begin"), 1)

    def test_what_the_shell_cannot_express_goes_to_the_python_cli(self):
        code, request = self.exchange(["--quiet", "status"], '{"ok": true, "result": {"ready": true}}')
        self.assertEqual((code, request, self.stdout.strip()),
                         (0, dict(action="status", quiet=True), '{"ready": true}'))
        self.assertEqual(self.run_client("switch", "3", "--group", "--click"), 2)
        self.assertEqual(self.run_client("switch", "-1x"), 2)

    def test_window_menu_pipes_the_controller_menu_to_rofi(self):
        bin_dir = Path(self.temporary.name) / "bin"
        bin_dir.mkdir()
        rofi = bin_dir / "rofi"
        rofi.write_text('#!/bin/sh\ncat > "$ROFI_INPUT"\nprintf "%s\\n" "$ROFI_CHOICE"\n[ -n "$ROFI_CHOICE" ]\n')
        rofi.chmod(0o755)
        self.env.update(PATH=f"{bin_dir}:{self.env['PATH']}", ROFI_INPUT=str(bin_dir / "input"),
                        ROFI_CHOICE="1")
        menu = dict(menu="A:1  one\0icon\x1fa\nB:2  two\0icon\x1fb", ids=[11, 22])
        reply = json.dumps(dict(ok=True, result=menu))
        code, _ = self.exchange(["window-menu"], reply, '{"ok": true, "result": true}')
        self.assertEqual(code, 0)
        self.assertEqual(self.received, [dict(action="window-menu", quiet=False),
                                         dict(action="focus", quiet=False, value="22")])
        self.assertEqual((bin_dir / "input").read_bytes(), menu["menu"].encode())
        self.env["ROFI_CHOICE"] = ""
        self.assertEqual(self.exchange(["window-menu"], reply)[0], 0)
        self.assertEqual(len(self.received), 1)


class WindowMenuTests(unittest.TestCase):
    def test_menu_lines_use_cached_desktop_icons(self):
        with tempfile.TemporaryDirectory() as directory:
            apps = Path(directory, "data", "applications")
            apps.mkdir(parents=True)
            (apps / "org.example.Viewer.desktop").write_text(
                "[Desktop Entry]\nIcon=viewer\nStartupWMClass=Viewer\n")
            controller = Controller(SimpleNamespace(), directory)
            controller.status = lambda tree=None: dict(windows=[
                {"id": 11, "name": "one\ntwo", "class": "Viewer", "instance": "viewer", "group": ["A", 1]},
                {"id": 22, "name": "term", "class": "Term", "instance": "term", "group": ["B", 2]}])
            data = dict(XDG_DATA_HOME=str(Path(directory, "data")), XDG_DATA_DIRS=str(Path(directory, "none")))
            with mock.patch.dict(os.environ, data):
                self.assertEqual(controller.window_menu(), dict(
                    menu="A:1  one two\0icon\x1fviewer\nB:2  term\0icon\x1fterm", ids=[11, 22]))
                (apps / "term.desktop").write_text("[Desktop Entry]\nIcon=utilities-terminal\n")
                stamp = apps.stat()
                os.utime(apps, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1))
                self.assertIn("\0icon\x1futilities-terminal", controller.window_menu()["menu"])

    def test_python_fallback_focuses_the_choice(self):
        calls = []

        def request(action, **values):
            calls.append((action, values))
            return dict(menu="A:1  one\0icon\x1fa", ids=[11]) if action == "window-menu" else True

        chosen = SimpleNamespace(returncode=0, stdout="0\n")
        with mock.patch.object(entry, "request", request), \
                mock.patch.object(entry.subprocess, "run", return_value=chosen) as run:
            entry.window_menu()
        self.assertEqual(run.call_args.kwargs["input"], "A:1  one\0icon\x1fa")
        self.assertEqual(calls, [("window-menu", {}), ("focus", {"value": 11})])


class ReadOnlyQueryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.space = SimpleNamespace(name="1", num=1, focused=True, visible=True, urgent=False, output="primary")
        self.con = SimpleNamespace(id=101, window=77, name="editor", window_class="Ghostty",
                                   window_instance="ghostty", workspace=lambda: self.space)
        self.tree = SimpleNamespace(workspaces=lambda: [self.space], leaves=lambda: [self.con],
                                    find_focused=lambda: self.con,
                                    find_by_id=lambda value: self.con if value == self.con.id else None)
        self.i3 = mock.Mock()
        self.i3.get_tree.return_value = self.tree
        self.i3.get_workspaces.return_value = [self.space]
        self.controller = Controller(self.i3, self.temporary.name)
        self.controller.ready = True

    def test_each_read_validates_and_reuses_one_fresh_tree_even_before_selection(self):
        for action, values in [("status", {}), ("window-menu", {}), ("session-view", {}),
                               ("placement", dict(value=101))]:
            with self.subTest(action=action), mock.patch("group_controller.application_dirs", return_value=[]):
                self.controller.state["selected"] = None
                self.i3.reset_mock()
                result = self.controller.dispatch(action, **values)
                self.i3.get_tree.assert_called_once_with()
                self.assertEqual(self.controller.state["selected"], "A")
                if action == "placement":
                    self.assertTrue(result)
                elif action == "status":
                    self.assertEqual(result["windows"][0]["id"], 101)
        self.space.num = 11
        self.controller.state["selected"] = None
        self.assertEqual(self.controller.dispatch("status")["selected"], "B")

    def test_read_actions_still_reject_duplicate_workspace_numbers(self):
        self.tree.workspaces = lambda: [self.space, self.space]
        self.controller.restore = mock.Mock()
        for action, values in [("status", {}), ("window-menu", {}), ("session-view", {}),
                               ("placement", dict(value=101)), ("restore-session-missing", dict(token="token"))]:
            with self.subTest(action=action), self.assertRaisesRegex(GroupError, "Multiple workspaces"):
                self.controller.dispatch(action, **values)
        self.controller.restore.dispatch.assert_not_called()

    def test_shared_placement_snapshot_preserves_restore_and_readiness_guards(self):
        restore = self.controller.restore = mock.Mock()
        restore.window_token.return_value = None
        restore.reserved.return_value = False
        for pending, reserved, ready, expected in [(None, False, True, True), ("token", False, True, False),
                                                    (None, True, True, False), (None, False, False, False)]:
            with self.subTest(pending=pending, reserved=reserved, ready=ready):
                restore.window_token.return_value = pending
                restore.reserved.return_value = reserved
                self.controller.ready = ready
                self.i3.reset_mock()
                self.assertEqual(self.controller.dispatch("placement", value=101), expected)
                self.i3.get_tree.assert_called_once_with()


class KillTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)

        def leaf(con_id, window, window_class=None, swallows=()):
            return SimpleNamespace(id=con_id, window=window, window_class=window_class,
                                   ipc_data=dict(id=con_id, swallows=list(swallows)))

        self.placeholder = leaf(3, 503, swallows=[{"instance": "^never-i3-group-" + "a" * 32 + "$"}])
        slot = SimpleNamespace(num=1, name="1", focused=True, visible=True, urgent=False, output="primary",
                               leaves=lambda: [leaf(1, 501, "Editor"), leaf(2, None), self.placeholder,
                                               leaf(4, 504, SCRATCH_CLASS)])
        other = SimpleNamespace(num=11, name="11", focused=False, visible=False, urgent=False, output="primary",
                                leaves=lambda: [leaf(5, 505, "Browser")])
        tree = SimpleNamespace(workspaces=lambda: [slot, other], find_focused=lambda: None)
        i3 = mock.Mock()
        i3.get_tree.return_value = tree
        i3.get_workspaces.return_value = [slot, other]
        self.controller = Controller(i3, temporary.name)
        self.controller.ready = True
        self.controller.state["selected"] = "A"
        self.commands = []
        self.controller.command = self.commands.append
        self.controller.restore = mock.Mock()

    def kill(self, action, **values):
        self.controller.state["kill_group"] = "A"
        self.controller.dispatch(action, **values)
        return [text for text in self.commands if "kill" in text]

    def test_slot_kill_closes_its_windows_but_retires_placeholders(self):
        self.assertEqual(self.kill("kill", value=1), ["[con_id=1] kill; [con_id=4] kill"])
        self.controller.restore.retire_placeholders.assert_called_once_with([self.placeholder.ipc_data])

    def test_group_kills_keep_the_scratch_terminal_and_retire_placeholders(self):
        self.assertEqual(self.kill("kill-group"), ["[con_id=1] kill"])
        self.controller.restore.retire_placeholders.assert_called_once_with([self.placeholder.ipc_data])
        self.commands.clear()
        self.assertEqual(self.kill("kill-all-groups"), ["[con_id=1] kill; [con_id=5] kill"])

    def test_without_a_restore_placeholders_are_left_alone(self):
        self.controller.restore = None
        self.assertEqual(self.kill("kill", value=1), ["[con_id=1] kill; [con_id=4] kill"])


class StaticI3:
    """Two outputs whose visible workspaces never change; records commands."""

    def __init__(self, shown, windows=()):
        self.outputs = [SimpleNamespace(name="eDP-1", active=True, primary=True),
                        SimpleNamespace(name="DP-2", active=True, primary=False)]
        self.spaces = [SimpleNamespace(num=num, name=str(num), output=output, visible=True, urgent=False,
                                       focused=output == "eDP-1", id=1000 + num,
                                       leaves=lambda num=num: [SimpleNamespace(id=num)] if num in windows else [])
                       for output, num in shown.items()]
        self.commands = []
        self.tree_reads = 0

    def get_outputs(self):
        return self.outputs

    def get_workspaces(self):
        return self.spaces

    def get_tree(self):
        self.tree_reads += 1
        focused = SimpleNamespace(id=1, window=None, workspace=lambda: self.spaces[0])
        return SimpleNamespace(workspaces=lambda: self.spaces, find_focused=lambda: focused)

    def command(self, text):
        self.commands.append(text)
        return [SimpleNamespace(success=True, error=None)]

    def shown(self):
        """The slot each `focus output` in a reselect asked i3 to show."""
        result, output = {}, None
        for text in self.commands:
            if text.startswith("focus output "):
                output = json.loads(text.removeprefix("focus output "))
            elif text.startswith("workspace ") and output:
                result[output] = int(json.loads(text.split(" ", 2)[2]))
                output = None
        return result


class DisplayMemoryTests(unittest.TestCase):
    def reselect(self, shown, windows=(), how=lambda controller: controller.dispatch("reconcile")):
        i3 = StaticI3(shown, windows)
        with tempfile.TemporaryDirectory() as directory:
            how(Controller(i3, directory))
        return i3.shown()

    def test_primary_change_drops_memory_that_breaks_the_slot_policy(self):
        self.assertEqual(self.reselect({"eDP-1": 3, "DP-2": 1}, (1, 3),
                                       how=lambda controller: controller.on_event("output", "unspecified")),
                         {"eDP-1": 1, "DP-2": 3})

    def test_display_setup_replaces_empty_filler_but_keeps_occupied_slots(self):
        self.assertEqual(self.reselect({"eDP-1": 2, "DP-2": 4}), {"eDP-1": 1, "DP-2": 3})
        self.assertEqual(self.reselect({"eDP-1": 2, "DP-2": 4}, (2, 4)), {"eDP-1": 2, "DP-2": 4})

    def test_ordinary_reselect_keeps_an_empty_slot_the_user_chose(self):
        self.assertEqual(self.reselect({"eDP-1": 2, "DP-2": 4},
                                       how=lambda controller: controller.select("A", force=True)),
                         {"eDP-1": 2, "DP-2": 4})

    def test_focus_in_another_group_cancels_only_outside_an_all_groups_restore(self):
        from group_restore import Restore
        from workspace_groups import process_identity
        for restoring in (True, False):
            i3 = StaticI3({"eDP-1": 1, "DP-2": 3})
            with tempfile.TemporaryDirectory() as directory, self.subTest(restoring=restoring):
                controller = Controller(i3, directory)
                controller.restore = Restore(controller)
                controller.state["selected"] = "B"
                if restoring:
                    controller.state["session_restore"] = dict(
                        token=uuid.uuid4().hex, owner=[os.getpid(), process_identity(os.getpid())],
                        groups=["A", "B", "C"], cancelled=False)
                with mock.patch.object(controller, "select") as select:
                    controller.on_event("workspace", "focus")
                self.assertEqual(select.call_args,
                                 mock.call("B", force=True) if restoring else mock.call("A", 1, external=True))

    def test_reselect_reuses_the_tree_it_read(self):
        i3 = StaticI3({"eDP-1": 1, "DP-2": 3})
        with tempfile.TemporaryDirectory() as directory:
            Controller(i3, directory).select("A", force=True)
        self.assertLessEqual(i3.tree_reads, 4)


if __name__ == "__main__":
    unittest.main()
