#!/usr/bin/python3
"""Snapshot failure and recovery tests; every desktop command is a local mock."""

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import sys


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def source(name):
    path = ROOT / name
    return path if path.exists() else ROOT / ("executable_" + name)


def i3_quoted_string(text):
    end = 1
    while end < len(text) and text[end] != '"':
        end += 2 if text[end] == "\\" else 1
    return re.sub(r'\\(["\\])', r"\1", text[1:end]), text[end + 1:]


SPEC = importlib.util.spec_from_file_location("snapshot", source("i3-resurrect-state.py"))
SNAPSHOT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SNAPSHOT)


MOCK = r'''#!/usr/bin/python3
import json, os, pathlib, shlex, shutil, sys, time
root = pathlib.Path(os.environ["TEST_ROOT"])
tool, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with (root / "events").open("a") as stream:
    stream.write(json.dumps({"tool": tool, "args": args}) + "\n")
tree_path = root / "tree.json"
tree = json.loads(tree_path.read_text())
if tool == "i3-msg":
    if args == ["-t", "get_tree"]:
        print(json.dumps(tree))
    elif args == ["-t", "get_workspaces"]:
        print(json.dumps([dict(num=int(node["name"]), name=node["name"], focused=i == 0)
                          for i, node in enumerate(tree["nodes"])]))
    elif args == ["-t", "get_outputs"]:
        if os.environ.get("OCCUPY_AFTER_PLAN"):
            tree["nodes"].append(dict(type="workspace", name=os.environ["OCCUPY_AFTER_PLAN"],
                                      nodes=[dict(id=901, window=901)]))
            tree_path.write_text(json.dumps(tree))
        print(json.dumps([dict(name="eDP", active=True)] +
                         ([dict(name="DP-1", active=True)] if os.environ.get("EXTERNAL_OUTPUT") else [])))
    else:
        command = shlex.split(args[0])
        if command[0] == "workspace":
            name = command[-1]
            (root / "focused").write_text(name)
            if not any(node["name"] == name for node in tree["nodes"]):
                tree["nodes"].append(dict(type="workspace", name=name, nodes=[]))
        if command[0] == "append_layout":
            focused = (root / "focused").read_text()
            node = next(node for node in tree["nodes"] if node["name"] == focused)
            node.setdefault("nodes", []).extend(json.loads(pathlib.Path(command[1]).read_text())[0])
        tree_path.write_text(json.dumps(tree))
        print(json.dumps([dict(success=not bool(os.environ.get("IPC_FAILURE")))]))
elif tool == "i3-resurrect":
    workspace = args[args.index("-w") + 1]
    directory = pathlib.Path(args[args.index("-d") + 1])
    if args[0] == "save":
        if os.environ.get("BLOCK_SAVE"):
            (root / "blocked").touch()
            deadline = time.monotonic() + 10
            while not (root / "release").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        if os.environ.get("FAIL_SAVE") == workspace:
            sys.exit(7)
        for kind in ("layout", "programs"):
            name = f"workspace_{workspace}_{kind}.json"
            shutil.copyfile(root / "fixtures" / name, directory / name)
        if os.environ.get("CHANGE_TREE"):
            tree["nodes"][0]["nodes"][0]["window"] += 1
            tree_path.write_text(json.dumps(tree))
        if os.environ.get("TRANSIENT_WINDOW"):
            # Save a popup on the first pass and close it on the second.
            if not (root / "transient").exists():
                (root / "transient").touch()
                next(node for node in tree["nodes"] if node["name"] == workspace)["nodes"].append(
                    dict(id=999, window=999, window_properties={"class": "Popup"}))
                path = directory / f"workspace_{workspace}_programs.json"
                path.write_text(json.dumps(json.loads(path.read_text()) +
                                           [dict(command=["popup"], working_directory="/tmp")]))
            else:
                for node in tree["nodes"]:
                    node["nodes"] = [child for child in node.get("nodes", []) if child.get("window") != 999]
            tree_path.write_text(json.dumps(tree))
        if os.environ.get("CHANGE_TITLE"):
            tree["nodes"][0]["nodes"][0]["window_properties"]["title"] = "changed"
            tree_path.write_text(json.dumps(tree))
    elif "--layout-only" in args:
        if os.environ.get("FAIL_LAYOUT") == workspace:
            sys.exit(8)
        layout = json.loads((directory / f"workspace_{workspace}_layout.json").read_text())
        assert layout["name"] == workspace, "i3-resurrect would switch to the name inside the layout"
        tree["nodes"] = [node for node in tree["nodes"] if node["name"] != workspace] + [layout]
        tree_path.write_text(json.dumps(tree))
    else:
        if os.environ.get("FAIL_PROGRAMS") == workspace:
            sys.exit(9)
        with (root / "launches").open("a") as stream:
            stream.write(json.dumps(dict(workspace=workspace,
                programs=json.loads((directory / f"workspace_{workspace}_programs.json").read_text()))) + "\n")
        def fill(node):
            if node.get("swallows"):
                rule = node["swallows"][0]
                node.update(id=100, window=100, window_properties={
                    key: value.strip("^$").replace("\\", "") for key, value in rule.items()}, swallows=[])
                if os.environ.get("WRONG_INSTANCE"):
                    node["window_properties"]["instance"] = "wrong"
            for child in node.get("nodes", []) + node.get("floating_nodes", []):
                fill(child)
        for node in tree["nodes"]:
            if node["name"] == workspace and not os.environ.get("KEEP_PLACEHOLDERS"):
                fill(node)
                if os.environ.get("MISSING_WINDOW"):
                    node["nodes"] = []
        if os.environ.get("MISSING_WORKSPACE"):
            tree["nodes"] = [node for node in tree["nodes"] if node["name"] != workspace]
        if os.environ.get("CLOSE_LATER") == workspace:
            tree["nodes"] = [node for node in tree["nodes"] if node["name"] != os.environ["CLOSE_WORKSPACE"]]
        tree_path.write_text(json.dumps(tree))
elif tool == "notify-send":
    with (root / "notifications").open("a") as stream:
        stream.write(args[-1] + "\n")
'''


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.state = self.root / "state"
        self.meta = self.root / "meta"
        self.applied = self.root / "i3"
        for path in (self.bin, self.state, self.meta, self.applied,
                     self.root / "runtime", self.root / "fixtures", self.root / "proc"):
            path.mkdir()
        for name in ("i3-resurrect-save-all.sh", "i3-resurrect-restore-all.sh",
                     "_resurrect-common.sh", "i3-resurrect-state.py", "_polybar-common.sh",
                     "_snap-common.sh", "ghostty-session-state.py", "workspace_groups.py", "workspace-groups.json",
                     "labroute-restore.sh"):
            (self.applied / name).write_text(source(name).read_text())
        (self.applied / "zen-url-state.py").write_text('print("[]")\n')
        for name in ("i3-msg", "i3-resurrect", "notify-send"):
            (self.bin / name).write_text(MOCK)
            (self.bin / name).chmod(0o755)
        (self.bin / "xdotool").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "xdotool").chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin", TEST_ROOT=str(self.root),
                        XDG_RUNTIME_DIR=str(self.root / "runtime"),
                        I3_RESURRECT=str(self.bin / "i3-resurrect"),
                        I3_SYSTEM_PYTHON="/usr/bin/python3",
                        I3_RESURRECT_GROUP="A",
                        I3_RESURRECT_GROUP_HELPER=str(ROOT / "tests/resurrect_group_fixture.py"),
                        I3_RESURRECT_PROC_ROOT=str(self.root / "proc"),
                        I3_RESURRECT_STATE_DIR=str(self.state), I3_RESURRECT_META_DIR=str(self.meta),
                        I3_RESURRECT_TMUX_RESTORE="", I3_RESURRECT_SAVE_TMUX="0",
                        I3_RESURRECT_KILL_POLL_INTERVAL="0",
                        I3_RESURRECT_KILL_WAIT_ATTEMPTS="1", I3_RESURRECT_WAIT_ATTEMPTS="1",
                        I3_RESURRECT_POLL_INTERVAL="0", ZEN_LIVE_URL_CAPTURE="0",
                        TAILSCALE_REMOTE_MODE_FILE=str(self.root / "route-off"))
        self.live_tree(1)
        self.profile(1)

    def live_tree(self, count):
        self.write(self.root / "tree.json", dict(type="root", nodes=[
            dict(type="workspace", name=str(n), num=n, nodes=[dict(id=100+n, window=100+n,
                 window_properties={"class": "Example"})]) for n in range(1, count+1)]))

    def profile(self, count):
        (self.meta / "workspaces.txt").write_text("".join(f"{n}\n" for n in range(1, count+1)))
        for n in range(1, count+1):
            layout = dict(type="workspace", name=str(n), nodes=[{"swallows": [{"class": "^Example$"}]}])
            programs = [dict(command=["example"], working_directory="/tmp")]
            for directory in (self.state, self.root / "fixtures"):
                self.write(directory / f"workspace_{n}_layout.json", layout)
                self.write(directory / f"workspace_{n}_programs.json", programs)

    @staticmethod
    def write(path, data):
        path.write_text(json.dumps(data))

    def run_script(self, action="restore", *args, **overrides):
        return subprocess.run(["bash", str(self.applied / f"i3-resurrect-{action}-all.sh"), *args],
                              env=dict(self.env, **overrides), text=True, capture_output=True, timeout=15)

    def events(self):
        path = self.root / "events"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def killed(self):
        return any("kill" in " ".join(event["args"]) for event in self.events())

    def notifications(self):
        path = self.root / "notifications"
        text = path.read_text() if path.exists() else ""
        path.unlink(missing_ok=True)
        return text

    def test_check_validates_without_desktop_calls_or_writes(self):
        before = set(self.root.rglob("*"))
        result = self.run_script("restore", "--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(event["tool"] == "i3-msg" and event["args"] == ["-t", "get_tree"] for event in self.events()))
        self.assertEqual(before, set(self.root.rglob("*")) - {self.root / "events"})

    def test_bad_snapshots_never_close_windows(self):
        cases = [("state", "workspace_1_programs.json", "{broken"),
                 ("state", "workspace_1_layout.json", "[]"),
                 ("state", "workspace_1_programs.json", '[{"command":null}]'),
                 ("meta", "labroute.txt", "maybe"),
                 ("meta", "ghostty-sessions.json", '[{"workspace":"1"}]')]
        for directory, name, contents in cases:
            with self.subTest(name=name, contents=contents):
                path = self.root / directory / name
                original = path.read_text() if path.exists() else None
                path.write_text(contents)
                result = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.killed(), result.stderr)
                if original is None:
                    path.unlink()
                else:
                    path.write_text(original)
        (self.state / "workspace_1_layout.json").unlink()
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertFalse(self.killed())

    def test_failed_save_keeps_last_complete_generation(self):
        self.assertEqual(self.run_script("save").returncode, 0)
        manifest = (self.meta / "snapshot.json").read_bytes()
        state, meta = SNAPSHOT.resolve(self.state, self.meta)
        original = (state / "workspace_1_programs.json").read_bytes()
        self.live_tree(2)
        self.profile(2)
        result = self.run_script("save", FAIL_SAVE="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.meta / "snapshot.json").read_bytes(), manifest)
        self.assertEqual((state / "workspace_1_programs.json").read_bytes(), original)
        self.assertEqual((meta / "workspaces.txt").read_text(), "1\n")
        self.assertEqual(self.run_script("restore", "--check").returncode, 0)

    def test_previous_generation_is_selectable(self):
        self.assertEqual(self.run_script("save").returncode, 0)
        first = SNAPSHOT.resolve(self.state, self.meta)
        self.live_tree(2)
        self.profile(2)
        self.assertEqual(self.run_script("save").returncode, 0)
        self.assertEqual(SNAPSHOT.resolve(self.state, self.meta, True), first)
        result = self.run_script("restore", "--previous")
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = [event["args"][2] for event in self.events()
                    if event["tool"] == "i3-resurrect" and event["args"][0] == "restore"]
        self.assertEqual(restored, ["3", "3"])

    def test_saves_keep_only_current_and_previous_generations(self):
        (self.state / "snapshots").mkdir()
        (self.state / "snapshots" / "generation.orphan").mkdir()
        for _ in range(3):
            self.assertEqual(self.run_script("save").returncode, 0)
        manifest = SNAPSHOT.read_json(self.meta / "snapshot.json")
        self.assertEqual({path.name for path in (self.state / "snapshots").iterdir()},
                         {manifest["current"], manifest["previous"]})
        self.assertEqual(self.run_script("restore", "--previous", "--check").returncode, 0)

    def test_missing_current_generation_names_the_recovery(self):
        self.assertEqual(self.run_script("save").returncode, 0)
        manifest = SNAPSHOT.read_json(self.meta / "snapshot.json")
        shutil.rmtree(self.state / "snapshots" / manifest["current"])
        result = self.run_script("restore")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("snapshot.json to start over", result.stderr)

    def test_first_save_archives_valid_legacy_snapshot(self):
        self.assertEqual(self.run_script("save").returncode, 0)
        state, meta = SNAPSHOT.resolve(self.state, self.meta, True)
        self.assertEqual(SNAPSHOT.validate(state, meta), ["1"])
        self.assertEqual((state / "workspace_1_programs.json").read_bytes(),
                         (self.state / "workspace_1_programs.json").read_bytes())

    def test_browser_metadata_is_joined_by_window_id_and_preserves_unknown_slots(self):
        for browser, command in (("zen", ["flatpak", "run", "app.zen_browser.zen"]),
                                 ("helium", ["helium"])):
            with self.subTest(browser=browser):
                self.write(self.meta / "tree.json", dict(type="workspace", name="1", nodes=[
                    dict(window=n, window_properties={"class": browser}) for n in (1, 2, 3)]))
                self.write(self.meta / "zen-pages.json", [
                    dict(workspace="1", window_id="3", browser=browser, url="https://three.test"),
                    dict(workspace="1", window_id="2", browser=browser, url="https://two.test")])
                programs = [dict(command=command.copy(), working_directory="/tmp") for _ in range(3)]
                path = self.state / "workspace_1_programs.json"
                self.write(path, programs)
                SNAPSHOT.browser_commands(self.state, self.meta, "1")
                result = SNAPSHOT.read_json(path)
                self.assertEqual(result[0]["command"], command)
                self.assertEqual(result[1]["command"][-1], "https://two.test")
                self.assertEqual(result[2]["command"][-1], "https://three.test")

    def test_an_inferred_page_never_replaces_a_complete_capture(self):
        complete = [dict(workspace="1", window_id="1", browser="helium", url="https://right.test",
                         capture_status="captured", session_file="/s", session_window_index=0)]
        inferred = [dict(complete[0], url="https://other.test", capture_status="inferred")]
        recovery = {"helium": complete}
        SNAPSHOT.remember_browser_capture(recovery, "helium", inferred, allow_complete=True)
        self.assertEqual(recovery["helium"], complete)
        self.assertFalse(SNAPSHOT.complete_browser_capture(inferred))

    def test_browser_count_mismatch_warns_without_rewriting_commands(self):
        self.write(self.meta / "tree.json", dict(type="workspace", name="1", nodes=[
            dict(window=n, window_properties={"class": "zen"}) for n in (1, 2)]))
        pages = [dict(workspace="1", window_id=str(n), browser="zen", url=f"https://example.test/{n}",
                      capture_status="captured") for n in (1, 2)]
        pages_path = self.meta / "zen-pages.json"
        self.write(pages_path, pages)
        path = self.state / "workspace_1_programs.json"
        programs = [dict(command=["zen"], working_directory="/tmp")]
        self.write(path, programs)
        SNAPSHOT.browser_commands(self.state, self.meta, "1")
        self.assertEqual(SNAPSHOT.read_json(path), programs)
        self.assertEqual(SNAPSHOT.read_json(pages_path), [dict(page, launch_skipped=True) for page in pages])
        result = self.run_script("restore", "--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Zen 2 URL(s) could not be matched to launch commands", result.stdout)

        self.write(path, programs * 2)
        SNAPSHOT.browser_commands(self.state, self.meta, "1")
        self.assertEqual(SNAPSHOT.read_json(pages_path), pages)

    def test_unresolved_browser_page_drops_a_stale_url_from_the_launch(self):
        for browser, command in (("zen", ["flatpak", "run", "app.zen_browser.zen"]),
                                 ("helium", ["helium"])):
            self.write(self.meta / "tree.json", dict(type="workspace", name="1", nodes=[
                dict(window=1, window_properties={"class": browser})]))
            self.write(self.meta / "zen-pages.json", [
                dict(workspace="1", window_id="1", browser=browser, url=None, capture_status="ambiguous")])
            path = self.state / "workspace_1_programs.json"
            for flag in ("--new-window", "-new-window", "--new-tab", "-new-tab"):
                for destination in ("https://stale.test", "stale.test/path"):
                    for args in ([flag, destination], [f"{flag}={destination}"]):
                        with self.subTest(browser=browser, args=args):
                            self.write(path, [dict(command=command + args, working_directory="/tmp")])
                            SNAPSHOT.browser_commands(self.state, self.meta, "1")
                            self.assertEqual(SNAPSHOT.read_json(path)[0]["command"], command)
            with self.subTest(browser=browser, dangling=True):
                args = ["--new-window", "--profile", "work", "-new-tab"]
                self.write(path, [dict(command=command + args, working_directory="/tmp")])
                SNAPSHOT.browser_commands(self.state, self.meta, "1")
                self.assertEqual(SNAPSHOT.read_json(path)[0]["command"], command + ["--profile", "work"])

    def test_browser_page_replacement_preserves_unrelated_launch_arguments(self):
        self.write(self.meta / "tree.json", dict(type="workspace", name="1", nodes=[
            dict(window=1, window_properties={"class": "zen"})]))
        page = "https://captured.test"
        self.write(self.meta / "zen-pages.json", [
            dict(workspace="1", window_id="1", browser="zen", url=page, capture_status="captured")])
        path = self.state / "workspace_1_programs.json"
        launcher = ["flatpak", "run", "--filesystem", "home:ro", "app.zen_browser.zen"]
        options = ["--profile", "profile:local", "--name=desktop:work"]
        args = launcher + options + ["https://stale.test/one", "-new-tab=stale.test",
                                      "--", "https://stale.test/two", "relative-file.html"]
        self.write(path, [dict(command=args, working_directory="/tmp")])
        SNAPSHOT.browser_commands(self.state, self.meta, "1")
        self.assertEqual(SNAPSHOT.read_json(path)[0]["command"],
                         launcher + options + ["--new-window", page, "--", "relative-file.html"])

    def test_browser_launch_drops_positional_url_after_boolean_flags(self):
        path = self.state / "workspace_1_programs.json"
        cases = (
            ("helium", ["helium", "--proxy-server=socks5://proxy.test"], "--disable-gpu"),
            ("helium", ["helium"], "-disable-gpu"),
            ("helium", ["helium"], "--incognito"),
            ("helium", ["helium"], "--start-maximized"),
            ("zen", ["zen", "--profile", "profile:local"], "--kiosk"),
        )
        for browser, prefix, flag in cases:
            self.write(self.meta / "tree.json", dict(type="workspace", name="1", nodes=[
                dict(window=1, window_properties={"class": browser})]))
            for page in (None, "https://captured.test"):
                with self.subTest(flag=flag, page=page):
                    self.write(self.meta / "zen-pages.json", [
                        dict(workspace="1", window_id="1", browser=browser, url=page)])
                    command = prefix + [flag]
                    self.write(path, [dict(command=command + ["https://stale.test"], working_directory="/tmp")])
                    SNAPSHOT.browser_commands(self.state, self.meta, "1")
                    expected = command + (["--new-window", page] if page else [])
                    self.assertEqual(SNAPSHOT.read_json(path)[0]["command"], expected)

    def test_tree_changes_abort_save(self):
        result = self.run_script("save", CHANGE_TREE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("windows changed", result.stderr)
        self.assertIn("windows changed", self.notifications())
        self.assertFalse((self.meta / "snapshot.json").exists())

    def test_window_that_opens_and_closes_during_save_aborts_save(self):
        self.live_tree(2)
        self.profile(2)
        result = self.run_script("save", TRANSIENT_WINDOW="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("windows changed during save: 1", result.stderr)
        self.assertFalse((self.meta / "snapshot.json").exists())

    def test_title_changes_do_not_abort_save(self):
        result = self.run_script("save", CHANGE_TITLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unreadable_zathura_window_does_not_abort_save(self):
        self.write(self.root / "tree.json", dict(type="root", nodes=[dict(type="workspace", name="1", num=1, nodes=[
            dict(id=101, window=101, window_properties={"class": "Zathura", "instance": "org.pwmt.zathura"})])]))
        for xprop in ("exit 1", "echo '_NET_WM_PID(CARDINAL) = 4242'"):
            with self.subTest(xprop=xprop):
                for name, body in (("xprop", xprop), ("busctl", "exit 1")):
                    (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
                    (self.bin / name).chmod(0o755)
                result = self.run_script("save")
                self.assertEqual(result.returncode, 0, result.stderr)
                _, meta = SNAPSHOT.resolve(self.state, self.meta)
                self.assertEqual(SNAPSHOT.read_json(meta / "zathura-pages.json"), [])

    def test_unavailable_dependency_is_notified_except_under_check(self):
        for action in ("save", "restore"):
            for args in ((), ("--check",)):
                with self.subTest(action=action, args=args):
                    result = self.run_script(action, *args, I3_RESURRECT=str(self.root / "missing"))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("i3-resurrect not found", result.stderr)
                    self.assertEqual("i3-resurrect not found" in self.notifications(), not args)

    def test_restore_commands_reach_programs_literally(self):
        marker = self.root / "injected"
        args = [f"https://x.test/?q=$(touch${{IFS}}{marker})", f"`touch {marker}`", 'a"b', "c\\d",
                'x\\"y', "end\\", "$HOME", "it's", "two words", "semi;colon,comma"]
        entry = SNAPSHOT.quoted_program(dict(working_directory=str(self.root), command=[
            "/usr/bin/python3", "-c", "import json, sys; print(json.dumps(sys.argv[1:]))", *args]))
        directory, command = entry["working_directory"], entry["command"]
        shell, rest = i3_quoted_string(f'"cd \\"{directory}\\" && {command}"')
        self.assertEqual(rest, "")
        result = subprocess.run(["sh", "-c", shell], capture_output=True, text=True, timeout=5)
        self.assertEqual(json.loads(result.stdout), args, result.stderr)
        self.assertFalse(marker.exists())
        for directory in ("/tmp/$(x)", "/tmp/`x`", '/tmp/"x', "/tmp/x\\y"):
            self.assertEqual(SNAPSHOT.quoted_program(dict(command=["x"], working_directory=directory))
                             ["working_directory"], str(Path.home()))

    def blocked_save(self):
        process = subprocess.Popen(["bash", str(self.applied / "i3-resurrect-save-all.sh")],
                                   env=dict(self.env, BLOCK_SAVE="1"), start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def cleanup():
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
            process.communicate(timeout=5)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 5
        while not (self.root / "blocked").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((self.root / "blocked").exists())
        return process

    def test_overlapping_profiles_share_one_lock(self):
        process = self.blocked_save()
        for action in ("save", "restore"):
            result = self.run_script(action, I3_RESURRECT_STATE_DIR=str(self.root / "other-state"),
                                     I3_RESURRECT_META_DIR=str(self.root / "other-meta"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("already running", result.stderr)
        self.assertFalse(self.killed())
        (self.root / "release").touch()
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stdout + stderr)

    def test_interrupted_save_preserves_legacy_profile(self):
        before = (self.meta / "workspaces.txt").read_bytes()
        process = self.blocked_save()
        os.killpg(process.pid, signal.SIGTERM)
        process.communicate(timeout=5)
        self.assertFalse((self.meta / "snapshot.json").exists())
        self.assertEqual((self.meta / "workspaces.txt").read_bytes(), before)
        self.assertEqual(list((self.state / "snapshots").iterdir()), [])
        self.assertEqual(self.run_script("restore", "--check").returncode, 0)

    def route(self, body):
        (self.meta / "labroute.txt").write_text("on\n")
        helper = self.root / "remote.zsh"
        helper.write_text('labroute() {\n' +
                          'print -r -- \'{"tool":"route","args":[]}\' >> "$TEST_ROOT/events"\n' + body + '\n}\n')
        self.env["I3_RESURRECT_REMOTE_HELPERS"] = str(helper)

    def test_restore_skips_empty_saved_workspaces_and_preserves_live_windows(self):
        self.write(self.root / "tree.json", dict(type="root", nodes=[
            dict(type="workspace", name=str(n), num=n, nodes=[dict(id=100+n, window=100+n,
                 window_properties={"class": "Example"})]) for n in (3, 4, 5, 6)]))
        self.profile(3)
        (self.meta / "workspaces.txt").write_text("1\n2\n3\n6\n")
        self.write(self.state / "workspace_6_layout.json", dict(type="workspace", name="6", nodes=[]))
        self.write(self.state / "workspace_6_programs.json", [])
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        kills = [event["args"][0] for event in self.events() if "kill" in " ".join(event["args"])]
        self.assertEqual(kills, [])
        restored = {event["args"][2] for event in self.events() if event["tool"] == "i3-resurrect"}
        self.assertEqual(restored, {"1", "2", "7"})
        tree = SNAPSHOT.read_json(self.root / "tree.json")
        windows = {node["name"]: [child["window"] for child in node["nodes"]] for node in tree["nodes"]}
        self.assertEqual({name: windows[name] for name in ("3", "4", "5", "6")},
                         {"3": [103], "4": [104], "5": [105], "6": [106]})
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual([(item["workspace"], item["status"]) for item in report["workspaces"]],
                         [("1", "ready"), ("2", "ready"), ("7", "ready")])

    def test_saved_1_to_5_fit_around_live_1_and_4_without_changing_snapshot(self):
        self.live_tree(4)
        tree = SNAPSHOT.read_json(self.root / "tree.json")
        tree["nodes"] = [node for node in tree["nodes"] if node["name"] in ("1", "4")]
        self.write(self.root / "tree.json", tree)
        self.profile(5)
        (self.meta / "focused-workspace.txt").write_text("4\n")
        for number in range(1, 6):
            self.write(self.state / f"workspace_{number}_programs.json",
                       [dict(command=[f"example-{number}"], working_directory="/tmp")])
        before = {path: path.read_bytes() for directory in (self.state, self.meta)
                  for path in directory.iterdir()}
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        targets = ["7", "2", "3", "6", "5"]
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual([(item["source_workspace"], item["workspace"]) for item in report["workspaces"]],
                         list(zip(["1", "2", "3", "4", "5"], targets)))
        launches = [json.loads(line) for line in (self.root / "launches").read_text().splitlines()]
        self.assertEqual([(item["workspace"], item["programs"][0]["command"]) for item in launches],
                         [(target, [f"example-{number}"]) for number, target in enumerate(targets, 1)])
        current = SNAPSHOT.read_json(self.root / "tree.json")
        self.assertEqual([node for node in current["nodes"] if node["name"] in ("1", "4")], tree["nodes"])
        focus = [event["args"][0] for event in self.events()
                 if event["tool"] == "i3-msg" and event["args"][0].startswith("workspace ")]
        self.assertEqual(focus[-1], 'workspace --no-auto-back-and-forth "6"')
        self.assertTrue(all(path.read_bytes() == contents for path, contents in before.items()))
        self.assertEqual(report["snapshot"], str(self.state))
        temporary = {event["args"][4] for event in self.events() if event["tool"] == "i3-resurrect"}
        self.assertTrue(temporary)
        self.assertTrue(all(not Path(path).exists() for path in temporary))

    def test_exactly_ten_workspaces_does_not_close_any_windows(self):
        self.live_tree(2)
        self.profile(8)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual([item["workspace"] for item in report["workspaces"]],
                         ["9", "10", *map(str, range(3, 9))])

    def test_overflow_opens_alongside_its_own_occupied_slot(self):
        self.live_tree(4)
        tree = SNAPSHOT.read_json(self.root / "tree.json")
        tree["nodes"] = [node for node in tree["nodes"] if node["name"] in ("1", "4")]
        self.write(self.root / "tree.json", tree)
        self.profile(9)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual([(item["workspace"], item["status"]) for item in report["workspaces"]],
                         [(name, "ready") for name in ("1", "2", "3", "10", "5", "6", "7", "8", "9")])
        self.assertEqual([item["workspace"] for item in report["mapping"] if item["merging"]], ["1"])
        current = SNAPSHOT.read_json(self.root / "tree.json")
        self.assertEqual([child["window"] for child in SNAPSHOT.workspace_node(current, "1")["nodes"]], [101, 100])
        self.assertEqual(SNAPSHOT.workspace_node(current, "4"), tree["nodes"][1])
        self.assertIn("Opened alongside existing windows: 1", self.notifications())

    def test_full_desktop_keeps_every_window(self):
        self.live_tree(10)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        restores = [event["args"] for event in self.events() if event["tool"] == "i3-resurrect"]
        self.assertEqual([args[-1] for args in restores], ["--programs-only"])
        current = SNAPSHOT.read_json(self.root / "tree.json")
        self.assertEqual([child["window"] for child in SNAPSHOT.workspace_node(current, "1")["nodes"]], [101, 100])

    def test_restore_copies_match_without_titles(self):
        self.write(self.state / "workspace_1_layout.json", dict(type="workspace", name="1", nodes=[
            {"swallows": [{"class": "^Zathura$", "title": "^/doc\\.pdf$"}]}, {"swallows": [{"title": "^only$"}]}]))
        directory = self.root / "restore"
        directory.mkdir()
        SNAPSHOT.prepare_restore(self.state, self.meta, dict(type="root", nodes=[]), directory)
        layout = SNAPSHOT.read_json(directory / "workspace_1_layout.json")
        self.assertEqual([node["swallows"] for node in layout["nodes"]],
                         [[{"class": "^Zathura$"}], [{"title": "^only$"}]])
        self.assertIn("title", (self.state / "workspace_1_layout.json").read_text())

    def test_preserved_windows_do_not_count_as_restored(self):
        self.live_tree(10)
        self.write(self.state / "workspace_1_layout.json", dict(type="workspace", name="1", nodes=[]))
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("0/1 expected windows", (self.meta / "last-restore.json").read_text())

    def test_floating_windows_reserve_slots_but_empty_workspaces_do_not(self):
        tree = dict(type="root", nodes=[
            dict(type="workspace", name="1", nodes=[], floating_nodes=[dict(nodes=[dict(id=101, window=101)])]),
            dict(type="workspace", name="2", nodes=[]),
            dict(type="workspace", name="__i3_scratch", nodes=[dict(id=999, window=999)])])
        self.write(self.root / "tree.json", tree)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual(report["workspaces"][0]["workspace"], "2")
        current = SNAPSHOT.read_json(self.root / "tree.json")
        self.assertEqual(SNAPSHOT.workspace_node(current, "1"), tree["nodes"][0])
        self.assertEqual(SNAPSHOT.workspace_node(current, "__i3_scratch"), tree["nodes"][2])

    def test_more_than_ten_saved_workspaces_aborts_before_desktop_changes(self):
        self.profile(11)
        for args in ((), ("--check",)):
            with self.subTest(args=args):
                result = self.run_script("restore", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("more than 10", result.stderr)
                self.assertEqual("more than 10" in self.notifications(), not args)
        self.assertFalse(self.killed())
        self.assertFalse(any(event["tool"] == "i3-resurrect" for event in self.events()))

    def test_output_policy_uses_destination_number(self):
        self.live_tree(2)
        result = self.run_script(EXTERNAL_OUTPUT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = [event["args"][0] for event in self.events() if event["tool"] == "i3-msg"]
        self.assertIn('workspace --no-auto-back-and-forth "3"', commands)
        self.assertIn('move workspace to output "DP-1"', commands)

    def test_window_arriving_after_planning_is_preserved_and_reported(self):
        result = self.run_script(OCCUPY_AFTER_PLAN="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.killed())
        self.assertFalse(any(event["tool"] == "i3-resurrect" for event in self.events()))
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual(report["workspaces"][0]["status"], "failed")
        self.assertIn("destination became occupied", report["workspaces"][0]["detail"])
        self.assertEqual(SNAPSHOT.workspace_node(SNAPSHOT.read_json(self.root / "tree.json"), "2")["nodes"],
                         [dict(id=901, window=901)])

    def test_named_workspace_slots_are_reserved_and_saved_order_is_numeric(self):
        self.write(self.root / "tree.json", dict(type="root", nodes=[
            dict(type="workspace", name="1: work", nodes=[dict(id=101, window=101)]),
            dict(type="workspace", name="4: chat", nodes=[dict(id=104, window=104)])]))
        self.profile(10)
        (self.meta / "workspaces.txt").write_text("10\n2\n1\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual([(item["source_workspace"], item["workspace"]) for item in report["mapping"]],
                         [("1", "3"), ("2", "2"), ("10", "10")])

    def test_all_empty_saved_workspaces_preserve_the_desktop(self):
        self.write(self.state / "workspace_1_layout.json", dict(type="workspace", name="1", nodes=[]))
        self.write(self.state / "workspace_1_programs.json", [])
        before = (self.root / "tree.json").read_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.killed())
        self.assertFalse(any(event["tool"] == "i3-resurrect" for event in self.events()))
        self.assertEqual((self.root / "tree.json").read_bytes(), before)
        self.assertEqual(SNAPSHOT.read_json(self.meta / "last-restore.json")["mapping"], [])

    def wait_for(self, check, seconds=6.0):
        deadline = time.monotonic() + seconds
        while not check() and time.monotonic() < deadline:
            time.sleep(0.05)
        return check()

    def route_lock_held(self):
        lock = self.root / "runtime/i3-resurrect-labroute.lock"
        return lock.exists() and subprocess.run(["flock", "-n", str(lock), "true"]).returncode != 0

    def notified(self, text):
        path = self.root / "notifications"
        return path.exists() and text in path.read_text()

    def test_route_failure_and_timeout_are_reported_without_holding_windows(self):
        for body, reason in (("print -u2 'labroute: exit node is offline'; return 1", "labroute: exit node is offline"),
                             ("sleep 2", "labroute on timed out after 0.05s")):
            with self.subTest(body=body):
                self.route(body)
                result = self.run_script(I3_RESURRECT_LABROUTE_TIMEOUT="0.05")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(any(event["tool"] == "i3-resurrect" for event in self.events()))
                self.assertTrue(self.wait_for(lambda: self.notified(f"Lab route not restored: {reason}")),
                                (self.root / "notifications").read_text())
                self.assertTrue(self.wait_for(lambda: not self.route_lock_held()))
                # A stalled route still blocks direct SSH.
                self.assertTrue((self.root / "route-off").exists(), "restored shells could connect directly")
                (self.root / "route-off").unlink()

    def test_route_comes_up_beside_window_creation(self):
        self.route("sleep 3")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(event["tool"] == "i3-resurrect" for event in self.events()))
        self.assertTrue(self.route_lock_held(), "remote windows have no lock to wait on")
        self.assertTrue(self.wait_for(lambda: not self.route_lock_held()))
        self.assertTrue(any(event["tool"] == "route" for event in self.events()))
        self.assertFalse(self.notified("Lab route not restored"))

    def test_validated_generations_skip_resolve_and_validation(self):
        log = self.root / "python.log"
        wrapper = self.bin / "python-log"
        wrapper.write_text(f'#!/bin/sh\nprintf "%s\\n" "$2" >>"{log}"\nexec /usr/bin/python3 "$@"\n')
        wrapper.chmod(0o755)
        for validated, checked in (("0", True), ("1", False)):
            with self.subTest(validated=validated):
                self.live_tree(1)
                log.unlink(missing_ok=True)
                result = self.run_script(I3_SYSTEM_PYTHON=str(wrapper), I3_RESURRECT_VALIDATED=validated)
                self.assertEqual(result.returncode, 0, result.stderr)
                actions = log.read_text().split()
                self.assertEqual({"resolve", "validate", "occupied"} <= set(actions), checked, actions)
                self.assertIn("prepare-restore", actions)

    def test_controller_requests_use_its_socket_without_python(self):
        address = str(self.root / "controller.sock")
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(address)
        server.listen()
        received = []
        replies = [dict(ok=True, result=dict(selected="A")), dict(ok=False, error="Restore was cancelled"), None]

        def serve():
            for reply in replies:
                client, _ = server.accept()
                with client, client.makefile("rb") as stream:
                    received.append(stream.readline())
                    if reply is not None:
                        client.sendall(json.dumps(reply).encode() + b"\n")

        threading.Thread(target=serve, daemon=True).start()
        env = {key: value for key, value in self.env.items() if key != "I3_RESURRECT_GROUP_HELPER"}
        env.update(I3_RESURRECT_CONTROLLER=address, I3_SYSTEM_PYTHON="/nonexistent")

        def request():
            return subprocess.run(["bash", "-c", 'DIR=$1; . "$DIR/_resurrect-common.sh"; jq -n \'{action: "status"}\' | resurrect_group',
                                   "bash", str(self.applied)], env=env, text=True, capture_output=True, timeout=10)

        self.assertEqual(request().stdout, '{"selected":"A"}\n')
        error = request()
        self.assertEqual((error.returncode, error.stderr), (1, "Restore was cancelled\n"))
        closed = request()
        self.assertEqual(closed.returncode, 1)
        self.assertIn("Workspace controller unavailable", closed.stderr)
        self.assertEqual([json.loads(line) for line in received], [dict(action="status")] * 3)
        self.assertTrue(all(line.count(b"\n") == 1 for line in received), received)

    def test_missing_windows_and_failed_commands_cannot_report_success(self):
        cases = [("MISSING_WORKSPACE", "workspace is missing"),
                 ("MISSING_WINDOW", "0/1 expected windows"),
                 ("KEEP_PLACEHOLDERS", "placeholder(s) remain"),
                 ("FAIL_LAYOUT", "layout restore failed"),
                 ("FAIL_PROGRAMS", "program launch failed"),
                 ("IPC_FAILURE", "could not select workspace")]
        for variable, reason in cases:
            with self.subTest(variable=variable):
                self.live_tree(1)
                result = self.run_script(**{variable: "2"})
                self.assertNotEqual(result.returncode, 0)
                report = SNAPSHOT.read_json(self.meta / "last-restore.json")
                self.assertEqual(report["workspaces"][0]["status"], "failed")
                self.assertIn(reason, report["workspaces"][0]["detail"])

    def test_final_check_catches_windows_lost_during_later_workspaces(self):
        self.live_tree(2)
        self.profile(2)
        result = self.run_script(CLOSE_LATER="4", CLOSE_WORKSPACE="3")
        self.assertNotEqual(result.returncode, 0)
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertEqual([item["status"] for item in report["workspaces"]], ["failed", "ready"])

    def test_attach_requests_remain_explicitly_unverified(self):
        self.write(self.meta / "ghostty-sessions.json", [dict(workspace="1", window_id="101", cwd="/tmp",
                   sessions=[dict(kind="tmux", name="dev"), dict(kind="zmx", name="shell")])])
        self.write(self.state / "workspace_1_programs.json", [dict(working_directory="/tmp", command=[
            "ghostty", "--initial-command=env I3_RESURRECT_REMOTE_SESSION=tmux:dev zsh"])])
        self.assertEqual(self.run_script().returncode, 0)
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertIn("Remote attach requested (unverified): hpc dev", report["sessions"])
        self.assertIn("Reattach by hand: hpcz shell", report["sessions"])
        self.live_tree(1)
        self.assertNotEqual(self.run_script(FAIL_PROGRAMS="2").returncode, 0)
        report = SNAPSHOT.read_json(self.meta / "last-restore.json")
        self.assertIn("Reattach by hand: hpc dev, hpcz shell", report["sessions"])
        self.assertNotIn("requested", report["sessions"])

    def test_wrong_ghostty_instance_is_not_ready(self):
        self.write(self.state / "workspace_1_layout.json", dict(type="workspace", name="1", nodes=[
            {"swallows": [{"class": "^com\\.mitchellh\\.ghostty$", "instance": "^ghostty-ws1-1$"}]}]))
        result = self.run_script(WRONG_INSTANCE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("A launched window is missing", (self.meta / "last-restore.json").read_text())

    def test_programs_without_placeholders_still_require_windows(self):
        self.write(self.state / "workspace_1_layout.json", dict(type="workspace", name="1", nodes=[]))
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("0/1 expected windows", (self.meta / "last-restore.json").read_text())

    def test_workspace_list_without_final_newline_is_restored(self):
        (self.meta / "workspaces.txt").write_text("1")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = [event for event in self.events() if event["tool"] == "i3-resurrect"]
        self.assertEqual(len(restored), 2)


if __name__ == "__main__":
    unittest.main()
