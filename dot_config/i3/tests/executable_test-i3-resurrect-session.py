#!/usr/bin/python3
"""Atomic all-groups snapshots, recovery, and cancellation."""

from contextlib import contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workspace_groups import ControllerUnavailable, GroupError, process_identity  # noqa: E402
from group_restore import Restore  # noqa: E402

path = ROOT / "i3-resurrect-session.py"
if not path.exists():
    path = ROOT / "executable_i3-resurrect-session.py"
spec = importlib.util.spec_from_file_location("resurrect_session", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
snapshot = module.snapshot
SLOTS = {"A": 4, "B": 6, "C": 9}


def tree():
    return dict(type="root", nodes=[dict(type="workspace", name=str(number), num=number, nodes=[
        dict(window=number + 100, window_properties={"class": "Example"})]) for number in (4, 16, 29)])


def child_snapshot(state, meta, group, live_tree=None, browser_pages=None):
    slot = SLOTS[group]
    state.joinpath("snapshots").mkdir(parents=True)
    meta.mkdir(parents=True)
    staging = Path(tempfile.mkdtemp(prefix="generation.", dir=state / "snapshots"))
    payload, metadata = staging / "state", staging / "meta"
    payload.mkdir()
    metadata.mkdir()
    command, window_class = ["example"], "Example"
    if live_tree is None:
        workspace = str(slot)
        (metadata / "workspaces.txt").write_text(f"{workspace}\n")
        (metadata / "group-format.json").write_text(json.dumps(dict(version=1, slots=10, source_group=group)))
    else:
        snapshot.capture_group(metadata, live_tree, group)
        (workspace,) = (metadata / "workspaces.txt").read_text().splitlines()
        captured = snapshot.read_json(metadata / "tree.json")
        window_class = next(node["window_properties"]["class"] for node in snapshot.walk(captured) if node.get("window"))
        if window_class.lower() == "zen":
            command = ["flatpak", "run", "app.zen_browser.zen"]
        elif window_class.lower() == "helium":
            command = ["helium"]
    layout = dict(name=workspace, nodes=[dict(swallows=[{"class": window_class}])])
    (payload / f"workspace_{workspace}_layout.json").write_text(json.dumps(layout))
    (payload / f"workspace_{workspace}_programs.json").write_text(
        json.dumps([dict(command=command, working_directory="/tmp")]))
    if live_tree is not None:
        snapshot.write_browser_pages(metadata, browser_pages)
        snapshot.browser_commands(payload, metadata, workspace)
        snapshot.normalize_group(payload, metadata, group)
    snapshot.publish(state, meta, staging.name)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        environment = patch.dict(os.environ, I3_RESURRECT_STATE_DIR=str(self.root / "state"),
                                 I3_RESURRECT_META_DIR=str(self.root / "meta"), XDG_RUNTIME_DIR=str(self.root / "runtime"),
                                 I3SOCK=str(self.root / "i3.sock"), I3_RESURRECT_SAVE_TMUX="0")
        environment.start()
        self.addCleanup(environment.stop)
        self.session = module.Session()
        self.session.tree = tree
        self.view = dict(selected="C", views={"C": dict(slot=9, output="primary", outputs={"primary": 1, "external": 9})})
        self.calls = []
        self.order = []
        self.interrupt = None
        self.bar_visible = True
        self.rpc_calls = []
        self.fail = None
        self.placements = {group: {str(slot): slot} for group, slot in SLOTS.items()}
        self.cancelled = False
        self.missing = [[]]
        self.cleanup = True
        self.browser_tree = None
        self.session.rpc = self.rpc
        self.session.child = self.child
        self.session.run_children = lambda action, jobs: [self.child(action, state, meta, group, **options)
                                                          for state, meta, group, options in jobs]
        self.session.polybar = self.polybar

    def polybar(self, function):
        self.order.append(function)
        if self.interrupt == function:
            self.interrupt = None
            raise InterruptedError("Snapshot interrupted")
        return self.bar_visible if function == "polybar_visible" else True

    def rpc(self, action, **values):
        self.rpc_calls.append((action, values))
        if action == "status":
            return dict(groups=self.session.groups)
        if action == "session-view":
            return self.view
        if action == "restore-session-status" and self.cancelled:
            raise GroupError("All-groups restore was cancelled")
        if action == "restore-session-missing":
            return self.missing.pop(0) if len(self.missing) > 1 else self.missing[0]
        if action == "restore-session-ready" and self.missing[-1]:
            raise GroupError("A launched window is missing, ambiguous, or moved by the user")
        if action == "restore-session-end":
            return self.cleanup
        return True

    def child(self, action, state, meta, group, check=False, **values):
        self.calls.append((action, group, check, state, meta, values))
        self.order.append(f"{action} {group}{' --check' if check else ''}")
        if not check and self.fail == group:
            raise GroupError(f"Group {group}: launch failed")
        if action == "save" and not check:
            child_snapshot(state, meta, group, self.browser_tree, values.get("browser_pages"))
        if action == "restore" and not check:
            mapping = [dict(source_workspace=source, workspace=str(self.session.groups[group] * 10 + target))
                       for source, target in self.placements[group].items()]
            snapshot.atomic_json(values["report"] / "last-restore.json", dict(
                mapping=mapping, workspaces=[dict(entry, status="launched", detail="") for entry in mapping]))
        return f"Group {group} plan"

    def publish(self):
        self.session.save()
        self.calls.clear()
        self.order.clear()
        self.rpc_calls.clear()

    def test_complete_save_is_one_recoverable_generation(self):
        self.publish()
        manifest = snapshot.read_json(self.session.meta / "snapshot.json")
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        data = snapshot.validate_session(state, meta)
        self.assertEqual(data["saved"], ["A", "B", "C"])
        self.assertEqual(data["view"], self.view)
        self.session.save()
        self.assertEqual(snapshot.read_json(self.session.meta / "snapshot.json")["previous"], manifest["current"])
        old_state, old_meta = snapshot.resolve(self.session.state, self.session.meta, previous=True)
        self.assertEqual(snapshot.validate_session(old_state, old_meta)["groups"], self.session.groups)

    def zen_pages(self):
        self.browser_tree = tree()
        self.session.tree = lambda: self.browser_tree
        pages = []
        for workspace in self.browser_tree["nodes"][:2]:
            (window,) = workspace["nodes"]
            window["window_properties"] = {"class": "zen", "window_role": "browser", "title": "Same title"}
            pages.append(dict(workspace=workspace["name"], window_id=str(window["window"]),
                              browser="zen", url=f"https://example.test/{workspace['num']}",
                              capture_status="captured"))
        return pages

    def test_save_captures_browser_windows_across_groups_once(self):
        pages = self.zen_pages()
        self.browser_tree["nodes"].append(dict(
            type="workspace", name="__i3_scratch", num=-1, nodes=[
                dict(window=999, window_properties={"class": "zen"}),
            ],
        ))
        with patch.object(snapshot, "capture_browser_pages", return_value=pages) as capture:
            self.session.save()
        capture.assert_called_once()
        (captured_tree,) = capture.call_args.args
        self.assertEqual(
            {str(node["window"]) for node in snapshot.walk(captured_tree)
             if node.get("window_properties", {}).get("class") == "zen"},
            {page["window_id"] for page in pages},
        )
        paths = {call[5]["browser_pages"] for call in self.calls if call[0] == "save"}
        self.assertEqual(len(paths), 1)
        self.assertIsInstance(next(iter(paths)), Path)

        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        for group, page in zip(("A", "B"), pages):
            child_state, child_meta = snapshot.resolve(state / group, meta / group)
            slot = str(SLOTS[group])
            self.assertEqual(snapshot.read_json(child_meta / "zen-pages.json"), [dict(page, workspace=slot)])
            (program,) = snapshot.read_json(child_state / f"workspace_{slot}_programs.json")
            self.assertEqual(program["command"][-2:], ["--new-window", page["url"]])
        _, child_meta = snapshot.resolve(state / "C", meta / "C")
        self.assertEqual(snapshot.read_json(child_meta / "zen-pages.json"), [])

    def test_standalone_capture_preserves_browser_metadata(self):
        _, page = self.zen_pages()
        state, meta = self.root / "standalone-state", self.root / "standalone-meta"
        with patch.object(snapshot, "capture_browser_pages", return_value=[page]) as capture:
            child_snapshot(state, meta, "B", live_tree=self.browser_tree)
        capture.assert_called_once()
        (captured_tree,) = capture.call_args.args
        self.assertEqual([node["name"] for node in snapshot.walk(captured_tree) if node.get("type") == "workspace"],
                         [page["workspace"]])
        child_state, child_meta = snapshot.resolve(state, meta)
        slot = str(SLOTS["B"])
        self.assertEqual(snapshot.read_json(child_meta / "zen-pages.json"), [dict(page, workspace=slot)])
        (program,) = snapshot.read_json(child_state / f"workspace_{slot}_programs.json")
        self.assertEqual(program["command"][-2:], ["--new-window", page["url"]])

    def test_automatic_save_disables_live_browser_capture(self):
        with patch.object(snapshot, "capture_browser_pages", return_value=[]) as capture:
            self.session.save(automatic=True)
        self.assertEqual(capture.call_args.kwargs, dict(allow_live=False))

    def test_save_child_receives_the_shared_browser_capture_path(self):
        path = self.root / "browser-pages.json"
        process = Mock(returncode=0)
        process.communicate.return_value = ("", "")
        with patch.object(module.subprocess, "Popen", return_value=process) as popen:
            module.Session.child(self.session, "save", self.session.state, self.session.meta, "A",
                                 browser_pages=path)
        self.assertEqual(popen.call_args.kwargs["env"]["I3_RESURRECT_BROWSER_PAGES"], str(path))

    def test_incomplete_saves_keep_the_last_complete_browser_capture(self):
        pages = self.zen_pages()
        with patch.object(snapshot, "capture_browser_pages", return_value=pages):
            self.assertNotIn("Browser pages incomplete", self.session.save())
        _, meta = snapshot.resolve(self.session.state, self.session.meta)
        expected = snapshot.read_json(meta / "browser-recovery.json")["zen"]
        self.assertEqual(
            {(page["group"], page["workspace"], page["url"]) for page in expected},
            {(group, str(SLOTS[group]), page["url"]) for group, page in zip(("A", "B"), pages)},
        )

        incomplete = [pages[0], dict(pages[1], url=None, capture_status="missing",
                                     capture_reason="no matching session page")]
        for _ in range(2):
            with patch.object(snapshot, "capture_browser_pages", return_value=incomplete):
                self.assertIn("Browser pages incomplete (Zen 1/2 saved).", self.session.save())
            state, meta = snapshot.resolve(self.session.state, self.session.meta)
            self.assertEqual(snapshot.read_json(meta / "browser-recovery.json")["zen"], expected)
            child_state, child_meta = snapshot.resolve(state / "B", meta / "B")
            slot = str(SLOTS["B"])
            self.assertEqual(snapshot.read_json(child_meta / "zen-pages.json"), [dict(incomplete[1], workspace=slot)])
            (program,) = snapshot.read_json(child_state / f"workspace_{slot}_programs.json")
            self.assertNotIn("--new-window", program["command"])

        self.assertIn("Browser pages incomplete (Zen 1/2 saved).", self.session.restore())
        report = snapshot.read_json(self.session.meta / "last-restore.json")
        self.assertEqual(report["browser_warning"], "Browser pages incomplete (Zen 1/2 saved).")

        self.browser_tree = tree()
        with patch.object(snapshot, "capture_browser_pages", return_value=[]):
            self.assertNotIn("Browser pages incomplete", self.session.save())
        _, meta = snapshot.resolve(self.session.state, self.session.meta)
        self.assertEqual(snapshot.read_json(meta / "browser-recovery.json")["zen"], expected)

    def test_incomplete_save_keeps_unverified_legacy_urls(self):
        pages = self.zen_pages()
        with patch.object(snapshot, "capture_browser_pages", return_value=pages):
            self.session.save()
        incomplete = [dict(pages[0], url="https://example.test/changed"),
                      dict(pages[1], url=None, capture_status="missing")]
        with patch.object(snapshot, "capture_browser_pages", return_value=incomplete):
            self.session.save()

        for previous in (False, True):
            state, meta = snapshot.resolve(self.session.state, self.session.meta, previous=previous)
            (meta / "browser-recovery.json").unlink()
            for group in ("A", "B"):
                _, child_meta = snapshot.resolve(state / group, meta / group)
                (child_meta / "browser-recovery.json").unlink(missing_ok=True)
                if previous and group == "B":
                    (child_meta / "tree.json").unlink()
                path = child_meta / "zen-pages.json"
                rows = [row for row in snapshot.read_json(path) if row.get("url")]
                for row in rows:
                    row.pop("capture_status")
                snapshot.atomic_json(path, rows)

        with patch.object(snapshot, "capture_browser_pages", return_value=incomplete):
            for _ in range(2):
                self.session.save()
        self.assertFalse(state.exists())
        _, meta = snapshot.resolve(self.session.state, self.session.meta)
        recovered = snapshot.read_json(meta / "browser-recovery.json")["zen"]
        self.assertEqual({row["url"] for row in recovered}, {page["url"] for page in pages})
        self.assertEqual({row["capture_status"] for row in recovered}, {"unverified"})

    def test_partial_browser_capture_survives_another_browsers_archive_and_rotation(self):
        zen, other = self.zen_pages()
        for workspace in self.browser_tree["nodes"][1:]:
            workspace["nodes"][0]["window_properties"] = {"class": "helium"}
        helium = dict(other, browser="helium")
        with patch.object(snapshot, "capture_browser_pages", return_value=[zen, helium]):
            self.assertIn("Helium 1/2 saved", self.session.save())
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        archive = meta / "browser-recovery.json"
        expected = snapshot.read_json(archive)
        self.assertEqual(expected["zen"], [dict(zen, group="A", workspace=str(SLOTS["A"]))])
        self.assertEqual(expected["helium"], [dict(
            helium, group="B", workspace=str(SLOTS["B"]), capture_status="unverified")])

        snapshot.atomic_json(archive, {"zen": expected["zen"]})
        with patch.object(snapshot, "capture_browser_pages", return_value=[]):
            self.session.save()
            self.session.save()
        self.assertFalse(state.exists())
        _, meta = snapshot.resolve(self.session.state, self.session.meta)
        self.assertEqual(snapshot.read_json(meta / "browser-recovery.json"), expected)

    def test_restore_check_warns_when_legacy_browser_sidecars_are_empty_or_absent(self):
        pages = self.zen_pages()
        with patch.object(snapshot, "capture_browser_pages", return_value=pages):
            self.session.save()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        _, group_a = snapshot.resolve(state / "A", meta / "A")
        _, group_b = snapshot.resolve(state / "B", meta / "B")
        snapshot.atomic_json(group_a / "zen-pages.json", [])
        (group_b / "zen-pages.json").unlink()
        self.assertIn("Browser pages incomplete (Zen 0/2 saved).", self.session.restore(check=True))

    def test_already_archived_duplicate_session_rows_are_unverified(self):
        self.session.meta.mkdir()
        pages = [dict(page, session_file="browser-session", session_window_index=0,
                      url="https://example.test/shared") for page in self.zen_pages()]
        snapshot.atomic_json(self.session.meta / "browser-recovery.json", {"zen": pages})
        recovery = snapshot.read_browser_recovery(self.session.state, self.session.meta)
        self.assertEqual(recovery["zen"], [dict(page, capture_status="unverified") for page in pages])

    def test_older_complete_capture_takes_priority_over_unverified_urls(self):
        pages = self.zen_pages()
        with patch.object(snapshot, "capture_browser_pages", return_value=pages):
            self.session.save()
        _, meta = snapshot.resolve(self.session.state, self.session.meta)
        expected = snapshot.read_json(meta / "browser-recovery.json")["zen"]

        incomplete = [dict(page, url=None, capture_status="missing") for page in pages]
        with patch.object(snapshot, "capture_browser_pages", return_value=incomplete):
            self.session.save()
            _, meta = snapshot.resolve(self.session.state, self.session.meta)
            legacy = [dict(page, url="https://example.test/older") for page in pages]
            for row in legacy:
                row.pop("capture_status")
            snapshot.atomic_json(meta / "browser-recovery.json", {"zen": legacy})
            self.session.save()

        _, meta = snapshot.resolve(self.session.state, self.session.meta)
        self.assertEqual(snapshot.read_json(meta / "browser-recovery.json")["zen"], expected)

    def test_failed_group_does_not_publish_partial_session(self):
        self.publish()
        before = (self.session.meta / "snapshot.json").read_bytes()
        self.fail = "B"
        with self.assertRaisesRegex(GroupError, "Group B"):
            self.session.save()
        self.assertEqual((self.session.meta / "snapshot.json").read_bytes(), before)
        self.assertEqual(len(list((self.session.state / "snapshots").iterdir())), 1)

    def test_moving_windows_during_save_preserves_previous(self):
        self.publish()
        before = (self.session.meta / "snapshot.json").read_bytes()
        changed = tree()
        changed["nodes"][0]["nodes"][0]["window"] = 999
        with patch.object(self.session, "tree", side_effect=[tree(), changed]):
            with self.assertRaisesRegex(GroupError, "changed during save"):
                self.session.save()
        self.assertEqual((self.session.meta / "snapshot.json").read_bytes(), before)

    def test_empty_groups_are_skipped_and_empty_session_is_rejected(self):
        self.session.tree = lambda: dict(type="root", nodes=[tree()["nodes"][1]])
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        self.assertEqual(snapshot.validate_session(state, meta)["saved"], ["B"])
        before = (self.session.meta / "snapshot.json").read_bytes()
        self.session.tree = lambda: dict(type="root", nodes=[])
        with self.assertRaisesRegex(GroupError, "No savable"):
            self.session.save()
        self.assertEqual((self.session.meta / "snapshot.json").read_bytes(), before)

    def test_check_does_not_acquire_lease_or_modify_snapshot(self):
        self.publish()
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.session.restore(check=True)
        self.assertEqual(self.rpc_calls, [])
        self.assertTrue(all(call[2] for call in self.calls))
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

    def test_restore_keeps_snapshot_immutable_and_restores_view(self):
        self.publish()
        state, _ = snapshot.resolve(self.session.state, self.session.meta)
        generation = state.parent
        before = {path: path.read_bytes() for path in generation.rglob("*") if path.is_file()}
        self.session.restore()
        self.assertEqual([call[1] for call in self.calls if not call[2]], ["A", "B", "C"])
        for call in self.calls:
            if not call[2]:
                self.assertTrue(call[5]["report"].is_relative_to(self.session.meta / "reports"))
                self.assertIn("session", call[5])
        self.assertEqual(before, {path: path.read_bytes() for path in generation.rglob("*") if path.is_file()})
        actions = dict(self.rpc_calls)
        self.assertEqual(actions["restore-session-views"]["view"], self.view)
        self.assertEqual(actions["restore-session-views"]["mappings"], self.placements)
        self.assertIn("restore-session-ready", actions)
        self.assertIn("restore-session-end", actions)

    def reports(self):
        token = next(path for path in (self.session.meta / "reports").iterdir())
        return {group: snapshot.read_json(token / group / "last-restore.json")["workspaces"][0]["status"]
                for group in SLOTS}

    def test_late_window_is_ready_after_one_wait_for_all_groups(self):
        self.publish()
        self.missing = [["16"], ["16"], []]
        self.session.restore()
        self.assertEqual(self.reports(), dict(A="ready", B="ready", C="ready"))

    def test_window_that_never_appears_fails_only_its_workspace(self):
        self.publish()
        self.session.armed_path().unlink()
        self.missing = [["16"]]
        with patch.dict(os.environ, I3_RESURRECT_SESSION_WAIT="0.3"):
            with self.assertRaisesRegex(GroupError, "window did not appear in time"):
                self.session.restore()
        self.assertEqual(self.reports(), dict(A="ready", B="failed", C="ready"))
        self.assertFalse(self.session.may_autosave())

    def test_restore_deadline_reports_the_placement_error(self):
        self.publish()
        error = "i3 did not retire the saved layout placeholder"
        self.missing = [{"16": error}]
        with patch.dict(os.environ, I3_RESURRECT_SESSION_WAIT="0"), self.assertRaisesRegex(GroupError, error):
            self.session.restore()
        report = snapshot.read_json(self.session.meta / "last-restore.json")
        child = self.session.meta / "reports" / report["operation"] / "B" / "last-restore.json"
        self.assertEqual(snapshot.read_json(child)["workspaces"][0]["detail"], error)
        self.assertIn(error, report["groups"][-1]["detail"])

    def test_terminal_failure_does_not_extend_wait_for_pending_launch(self):
        self.publish()
        error = "program launch failed: executable missing"
        self.missing = [
            dict(pending={"16": "window still expected"}, failed={"16": error}),
            dict(pending={}, failed={"16": error}),
        ]
        self.cleanup = dict(cleanup_pending=1, cleanup_failed=0)
        with patch.object(module.time, "sleep") as sleep, \
                patch.dict(os.environ, I3_RESURRECT_SESSION_WAIT="0.1"), self.assertRaisesRegex(GroupError, error):
            self.session.restore()
        sleep.assert_called_once_with(0.25)
        self.assertEqual(self.reports(), dict(A="ready", B="failed", C="ready"))
        report = snapshot.read_json(self.session.meta / "last-restore.json")
        self.assertEqual(report["cleanup"], self.cleanup)
        self.assertTrue(dict(self.rpc_calls)["restore-session-missing"]["outcomes"])

    def test_controller_restarts_are_retryable_and_refusals_are_not(self):
        import socket
        import threading
        from workspace_groups import request, session_dir
        with self.assertRaises(ControllerUnavailable):
            request("status")  # No controller socket yet.
        session_dir().mkdir(parents=True, exist_ok=True)
        replies = [dict(ok=False, error="[Errno 32] Broken pipe", transient=True), dict(ok=False, error="Refused")]
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(session_dir() / "controller.sock"))
            server.listen(2)

            def serve():
                for reply in replies:
                    client, _ = server.accept()
                    with client:
                        client.makefile("rb").readline()
                        client.sendall(json.dumps(reply).encode() + b"\n")
            thread = threading.Thread(target=serve)
            thread.start()
            with self.assertRaises(ControllerUnavailable):
                request("status")
            with self.assertRaises(GroupError) as refused:
                request("status")
            thread.join(5)
        self.assertNotIsInstance(refused.exception, ControllerUnavailable)

    def test_requests_retry_while_i3_restarts(self):
        session, replies = module.Session(), [ControllerUnavailable("down"), ControllerUnavailable("down"), "ok"]

        def once(action, **values):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        session.rpc_once = once
        with patch.object(module.time, "sleep"):
            self.assertEqual(session.rpc("status"), "ok")
            session.rpc_once = lambda action, **values: (_ for _ in ()).throw(ControllerUnavailable("down"))
            with patch.dict(os.environ, I3_RESURRECT_CONTROLLER_WAIT="0"), self.assertRaises(ControllerUnavailable):
                session.rpc("status")
            session.rpc_once = lambda action, **values: (_ for _ in ()).throw(GroupError("logic"))
            with self.assertRaisesRegex(GroupError, "logic"):
                session.rpc("status")

    def test_window_wait_does_not_count_an_i3_restart(self):
        answers = [["16"], []]

        def rpc(action, **values):
            if len(answers) == 2:
                self.session.outage = getattr(self.session, "outage", 0) + 5  # This call waited out a restart.
            return answers.pop(0)
        self.session.rpc = rpc
        with patch.dict(os.environ, I3_RESURRECT_SESSION_WAIT="0"), patch.object(module.time, "sleep"):
            self.assertEqual(self.session.wait_for_windows("token"), {})

    def test_automatic_save_waits_for_a_restore_or_manual_save(self):
        self.assertTrue(self.session.may_autosave())
        self.publish()
        self.assertTrue(self.session.may_autosave())
        with patch.dict(os.environ, I3SOCK=str(self.root / "next-login.sock")):
            self.assertFalse(self.session.may_autosave())
            self.session.restore()
            self.assertTrue(self.session.may_autosave())

    def test_save_check_keeps_last_automatic_save_error(self):
        self.session.meta.mkdir()
        failure = self.session.meta / "auto-save-failed.txt"
        failure.write_text("Previous automatic save failed\n")
        with patch.object(module, "Session", return_value=self.session), \
                patch.object(module.signal, "signal"), \
                patch.object(sys, "argv", ["i3-resurrect-session.py", "save", "--check"]), patch("builtins.print"):
            self.assertEqual(module.main(), 0)
        self.assertEqual(failure.read_text(), "Previous automatic save failed\n")

    def test_automatic_save_skips_if_i3_has_already_exited(self):
        self.publish()
        failure = self.session.meta / "auto-save-failed.txt"
        previous = "Previous automatic save failed\n"
        failure.write_text(previous)
        with (
            patch.dict(os.environ, I3SOCK=""),
            patch.object(module.subprocess, "check_output", side_effect=subprocess.CalledProcessError(1, "i3")),
            patch.object(module.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout="I3_SOCKET_PATH:  no such atom on any window.\n", stderr="")),
            patch.object(module, "stopping", return_value=False),
            patch.object(module, "Session", return_value=self.session),
            patch.object(self.session, "save") as save,
            patch.object(module.signal, "signal"),
            patch.object(sys, "argv", ["i3-resurrect-session.py", "save", "--auto"]),
            patch("builtins.print"),
        ):
            self.assertEqual(module.main(), 0)
        save.assert_not_called()
        self.assertEqual(failure.read_text(), previous)

    def test_automatic_save_records_socket_discovery_failure(self):
        with (
            patch.dict(os.environ, I3SOCK=""),
            patch.object(module.subprocess, "check_output", side_effect=subprocess.CalledProcessError(1, "i3")),
            patch.object(module.subprocess, "run", return_value=SimpleNamespace(
                returncode=1, stdout="", stderr="xprop: unable to open display")),
            patch.object(module, "stopping", return_value=False),
            patch.object(module, "Session", return_value=self.session),
            patch.object(self.session, "save") as save,
            patch.object(module.signal, "signal"),
            patch.object(sys, "argv", ["i3-resurrect-session.py", "save", "--auto"]),
            patch("builtins.print"),
        ):
            self.assertEqual(module.main(), 1)
        save.assert_not_called()
        self.assertIn("unable to open display", (self.session.meta / "auto-save-failed.txt").read_text())

    def test_automatic_save_preserves_previous_failure_if_i3_exits_during_save(self):
        self.publish()
        failure = self.session.meta / "auto-save-failed.txt"
        previous = "Previous automatic save failed\n"
        failure.write_text(previous)
        with socket.socket(socket.AF_UNIX) as i3:
            i3.bind(os.environ["I3SOCK"])
            i3.listen()

            def logout_during_save(_check, *, automatic):
                i3.close()  # i3 exits; its socket file stays.
                raise GroupError("i3 exited during save")

            with (
                patch.object(module, "Session", return_value=self.session),
                patch.object(self.session, "save", side_effect=logout_during_save) as save,
                patch.object(module.subprocess, "run", return_value=SimpleNamespace(stdout="running\n")),
                patch.object(module.signal, "signal"),
                patch.object(sys, "argv", ["i3-resurrect-session.py", "save", "--auto"]),
                patch("builtins.print"),
            ):
                self.assertEqual(module.main(), 1)
                self.assertEqual(module.main(), 0)
            save.assert_called_once_with(False, automatic=True)
        self.assertEqual(failure.read_text(), previous)

    def test_automatic_save_failure_reporting_respects_systemd_state(self):
        failure = self.session.meta / "auto-save-failed.txt"
        cases = (
            (("stopping",), 0, False),
            (("running", "stopping"), 0, False),
            (("running", "running", "stopping"), 1, False),
            (("running", "running", "running", "stopping"), 1, False),
            (("running", "running", "running", "running"), 1, True),
        )
        with (
            socket.socket(socket.AF_UNIX) as i3,
            patch.object(module, "Session", return_value=self.session),
            patch.object(self.session, "save", side_effect=GroupError("Automatic save failed")) as save,
            patch.object(module.signal, "signal"),
            patch.object(sys, "argv", ["i3-resurrect-session.py", "save", "--auto"]),
            patch("builtins.print"),
        ):
            i3.bind(os.environ["I3SOCK"])
            i3.listen()
            for states, exit_code, recorded in cases:
                replies = [SimpleNamespace(stdout=state + "\n") for state in states]
                with self.subTest(states=states), patch.object(module.subprocess, "run", side_effect=replies):
                    save.reset_mock()
                    self.assertEqual(module.main(), exit_code)
                    self.assertEqual(save.call_count, exit_code)
                    self.assertEqual(failure.exists(), recorded)
                    failure.unlink(missing_ok=True)

    def test_failed_restore_says_automatic_saves_stay_off(self):
        self.publish()
        with patch.dict(os.environ, I3SOCK=str(self.root / "next-login.sock")), \
                patch.object(module, "Session", return_value=self.session), \
                patch.object(self.session, "restore", side_effect=GroupError("Restore failed")), \
                patch.object(module, "notify") as notify, patch.object(module.signal, "signal"), \
                patch.object(sys, "argv", ["i3-resurrect-session.py", "restore"]), patch("builtins.print"):
            self.assertEqual(module.main(), 1)
        notify.assert_called_once_with("Restore failed\nAutomatic saves stay off until Super+Ctrl+Y saves.")

    def test_failed_restore_group_reports_failure_and_continues(self):
        self.publish()
        self.fail = "B"
        with self.assertRaisesRegex(GroupError, "Group B"):
            self.session.restore()
        self.assertEqual([call[1] for call in self.calls if not call[2]], ["A", "B", "C"])
        report = snapshot.read_json(self.session.meta / "last-restore.json")
        self.assertEqual([group["status"] for group in report["groups"]], ["ready", "failed", "ready"])
        self.assertFalse(report["cancelled"])

    def test_manual_group_change_stops_later_groups(self):
        self.publish()
        child = self.child

        def cancel(*args, **kwargs):
            result = child(*args, **kwargs)
            if args[0] == "restore" and not kwargs.get("check"):
                self.cancelled = True
            return result

        self.session.child = cancel
        with self.assertRaisesRegex(GroupError, "cancelled"):
            self.session.restore()
        self.assertEqual([call[1] for call in self.calls if not call[2]], ["A"])
        self.assertTrue(snapshot.read_json(self.session.meta / "last-restore.json")["cancelled"])
        self.assertNotIn("restore-session-views", dict(self.rpc_calls))
        self.assertIn("restore-session-end", dict(self.rpc_calls))

    def test_changed_group_indices_are_rejected_before_desktop_work(self):
        self.publish()
        self.session.groups["B"] = 4
        with self.assertRaisesRegex(GroupError, "indices changed"):
            self.session.restore()
        self.assertEqual(self.rpc_calls, [])
        self.assertEqual(self.calls, [])

    def test_groups_restore_validated_generations_inside_one_bar_toggle(self):
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        children = {group: snapshot.resolve(state / group, meta / group) for group in self.session.groups}
        validate_child = snapshot.validate

        def validate_under_lock(child_state, child_meta):
            self.assertIsNotNone(self.session.lock_path)
            return validate_child(child_state, child_meta)

        with (
            patch.object(snapshot, "resolve", wraps=snapshot.resolve) as resolve,
            patch.object(snapshot, "validate", side_effect=validate_under_lock) as validate,
        ):
            self.session.restore()
        self.assertCountEqual([call.args[:2] for call in resolve.call_args_list],
                              [(self.session.state, self.session.meta),
                               *((state / group, meta / group) for group in children)])
        self.assertCountEqual([call.args for call in validate.call_args_list], children.values())
        for _, group, check, child_state, child_meta, values in self.calls:
            with self.subTest(group=group, check=check):
                self.assertEqual((child_state, child_meta), children[group])
                self.assertTrue(values["validated"])
        self.assertEqual(self.order, ["restore A --check", "restore B --check", "restore C --check", "polybar_visible",
                                      "polybar_hide_for_restore", "restore A", "restore B", "restore C",
                                      "polybar_show_after_restore"])
        self.order.clear()
        self.fail = "B"
        with self.assertRaises(GroupError):
            self.session.restore()
        self.assertEqual(self.order.count("polybar_show_after_restore"), 1)

    def test_check_uses_validated_children_of_the_previous_generation(self):
        self.publish()
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta, previous=True)
        children = {group: snapshot.resolve(state / group, meta / group) for group in self.session.groups}

        self.assertEqual(self.session.restore(check=True, previous=True).splitlines(),
                         [f"Group {group} plan" for group in children])
        self.assertEqual(self.rpc_calls, [])
        self.assertEqual(len(self.calls), len(children))
        for action, group, check, child_state, child_meta, values in self.calls:
            with self.subTest(group=group):
                self.assertEqual((action, check), ("restore", True))
                self.assertEqual((child_state, child_meta), children[group])
                self.assertTrue(values["validated"])

    def test_interrupted_bar_toggle_cancels_the_restore_and_shows_the_bar(self):
        self.publish()
        checks = ["restore A --check", "restore B --check", "restore C --check", "polybar_visible"]
        groups = ["restore A", "restore B", "restore C"]
        for function, launched in (("polybar_hide_for_restore", []), ("polybar_show_after_restore", groups)):
            with self.subTest(interrupted=function):
                self.order.clear()
                self.rpc_calls.clear()
                self.interrupt = function
                with self.assertRaises(InterruptedError):
                    self.session.restore()
                self.assertEqual(self.order, checks + ["polybar_hide_for_restore", *launched,
                                                       *["polybar_show_after_restore"] * (2 if launched else 1)])
                self.assertIn("restore-session-end", [action for action, _ in self.rpc_calls])
        self.order.clear()
        self.bar_visible = False
        self.session.restore()
        self.assertEqual([call for call in self.order if call.startswith("polybar")], ["polybar_visible"])

    def test_bar_calls_let_cancellation_through(self):
        for error, outcome in ((InterruptedError("Snapshot interrupted"), InterruptedError), (OSError("no bash"), False)):
            with self.subTest(error=type(error).__name__), patch.object(module.subprocess, "run", side_effect=error):
                if outcome is False:
                    self.assertFalse(module.Session.polybar(self.session, "polybar_visible"))
                else:
                    with self.assertRaises(outcome):
                        module.Session.polybar(self.session, "polybar_visible")

    def test_restore_starts_the_lab_route_once_when_a_group_saved_it_on(self):
        log = self.root / "labroute.log"
        script = self.root / "labroute-restore.sh"
        script.write_text(f"echo started >>'{log}'\n")
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        with patch.dict(os.environ, I3_RESURRECT_LABROUTE_RESTORE=str(script)):
            self.session.restore()
            self.assertFalse(log.exists())
            (snapshot.resolve(state / "B", meta / "B")[1] / "labroute.txt").write_text("on\n")
            self.session.restore(check=True)
            self.assertFalse(log.exists())
            self.session.restore()
        self.assertEqual(log.read_text(), "started\n")

    def test_restore_starts_tmux_once_only_for_a_saved_local_tmux_attach(self):
        log = self.root / "tmux-restore.log"
        script = self.root / "tmux-restore-if-empty"
        script.write_text(f"#!/bin/sh\necho started >>'{log}'\n")
        script.chmod(0o755)
        self.publish()
        with patch.dict(os.environ, I3_RESURRECT_TMUX_RESTORE=str(script)):
            self.session.restore()
            state, meta = snapshot.resolve(self.session.state, self.session.meta)
            child_state, _ = snapshot.resolve(state / "B", meta / "B")
            (child_state / f"workspace_{SLOTS['B']}_programs.json").write_text(json.dumps([dict(
                command=["ghostty", snapshot.LOCAL_TMUX_ARG + "d29yaw== zsh"], working_directory="/tmp")]))
            self.session.restore(check=True)
            self.assertFalse(log.exists())
            self.session.restore()
            for _ in range(40):
                if log.exists():
                    break
                time.sleep(0.05)
            time.sleep(0.2)
        self.assertEqual(log.read_text(), "started\n")

    def test_restore_passes_actual_destinations_to_saved_views(self):
        self.publish()
        self.placements = {group: {str(slot): index + 1} for index, (group, slot) in enumerate(SLOTS.items())}
        self.session.restore()
        self.assertEqual(dict(self.rpc_calls)["restore-session-views"]["mappings"], self.placements)

    def test_restore_keeps_saved_slots_and_moves_off_taken_ones_on_the_same_display(self):
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        for taken, expected in ((1, SLOTS), (None, {group: slot - 1 for group, slot in SLOTS.items()})):
            for group, index in self.session.groups.items():
                with self.subTest(group=group, taken=taken or "saved slot"):
                    child_state, child_meta = snapshot.resolve(state / group, meta / group)
                    output = self.root / f"{group}{taken}"
                    output.mkdir()
                    num = index * 10 + (taken or SLOTS[group])
                    live = dict(type="root", nodes=[dict(type="workspace", name=str(num), num=num,
                                                         nodes=[dict(window=200 + index)])])
                    before = json.dumps(live)
                    plan = snapshot.prepare_restore(child_state, child_meta, live, output, group, uuid.uuid4().hex)
                    self.assertEqual(plan[0]["workspace"], str(index * 10 + expected[group]))
                    self.assertFalse(plan[0]["merging"])
                    self.assertEqual(json.dumps(live), before)

    def test_full_groups_share_only_their_own_occupied_slots(self):
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        live = dict(type="root", nodes=[dict(type="workspace", name=str(num), num=num,
                                           nodes=[dict(window=num + 100)]) for num in range(1, 31)])
        for group, index in self.session.groups.items():
            with self.subTest(group=group):
                child_state, child_meta = snapshot.resolve(state / group, meta / group)
                output = self.root / group
                output.mkdir()
                plan = snapshot.prepare_restore(child_state, child_meta, live, output, group, uuid.uuid4().hex)
                self.assertEqual(plan[0]["workspace"], str(index * 10 + SLOTS[group]))
                self.assertTrue(plan[0]["merging"])

    def test_inherited_lock_accepts_children_and_blocks_other_operations(self):
        command = ['bash', '-c', 'DIR="$1"; . "$DIR/_resurrect-common.sh"; notify() { :; }; resurrect_lock',
                   'session-lock-test', str(ROOT)]
        with self.session.lock():
            environment = dict(os.environ, I3_RESURRECT_PARENT_LOCK=str(self.session.lock_path))
            result = subprocess.run(command, env=environment, pass_fds=(9,), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            environment.pop("I3_RESURRECT_PARENT_LOCK")
            result = subprocess.run(command, env=environment, capture_output=True)
            self.assertNotEqual(result.returncode, 0)

    def test_invalid_later_group_aborts_before_any_restore(self):
        self.publish()
        state, meta = snapshot.resolve(self.session.state, self.session.meta)
        child_state, _ = snapshot.resolve(state / "C", meta / "C")
        (child_state / "workspace_9_programs.json").write_text("broken")
        with self.assertRaises(ValueError):
            self.session.restore()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rpc_calls, [])


class ParallelChildrenTests(unittest.TestCase):
    """Run child processes with a stub group script."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        script = self.root / "group.sh"
        script.write_text('group=${1#--group=}\necho $$ >"$PID_DIR/$group"\n'
                          'case $group in\n  F) sleep 0.2; echo "F broke" >&2; exit 1 ;;\n  S) sleep 30 ;;\n'
                          '  *) sleep 0.5 ;;\nesac\necho "saved $group"\n')
        for patcher in (patch.object(module, "source_path", lambda name: script),
                        patch.dict(os.environ, PID_DIR=str(self.root), XDG_RUNTIME_DIR=str(self.root),
                                   I3SOCK=str(self.root / "i3.sock"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.session = module.Session()

    def jobs(self, *groups):
        return [(self.root, self.root, group, {}) for group in groups]

    def test_groups_run_at_once_and_report_in_order(self):
        started = time.monotonic()
        self.assertEqual(self.session.run_children("save", self.jobs("A", "B")), ["saved A", "saved B"])
        self.assertLess(time.monotonic() - started, 0.95)  # Sequential saves take at least 1 s.

    def test_a_later_failure_stops_an_earlier_group_too(self):
        started = time.monotonic()
        with self.assertRaisesRegex(GroupError, "Group F: F broke"):
            self.session.run_children("save", self.jobs("S", "F"))
        self.assertLess(time.monotonic() - started, 5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "S").read_text()), 0)

    def test_a_failure_stops_the_other_groups(self):
        started = time.monotonic()
        with self.assertRaisesRegex(GroupError, "Group F: F broke"):
            self.session.run_children("save", self.jobs("F", "S"))
        self.assertLess(time.monotonic() - started, 5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "S").read_text()), 0)


class ControllerSessionTests(unittest.TestCase):
    def setUp(self):
        self.owner = [os.getpid(), process_identity(os.getpid())]
        self.controller = SimpleNamespace(state=dict(leases={}, launches={}, views={}), groups={"A": 0, "B": 1, "C": 2},
                                          save=lambda: None, pause_workers=lambda: None, resume_workers=lambda: None,
                                          select=lambda *args, **kwargs: True,
                                          target_output=lambda slot: "primary" if slot <= 2 else "external")
        self.restore = Restore(self.controller)
        self.token = uuid.uuid4().hex
        self.restore.session_begin(self.token, self.owner, ["A", "B", "C"])

    def test_internal_group_transition_keeps_session_active(self):
        self.restore.cancel_group_change("B", self.token)
        self.assertTrue(self.restore.session_active())
        self.assertTrue(self.restore.reserved("C"))

    def test_saved_focus_follows_new_slot_and_monitor(self):
        view = dict(selected="B", views={"B": dict(slot=6, output="external", outputs={"primary": 1, "external": 6})})
        self.restore.session_views(self.token, view, mappings={"B": {"6": 2}})
        self.assertEqual(self.controller.state["views"]["B"], dict(slot=2, output="primary", outputs={"primary": 2}))
        self.assertEqual(view["views"]["B"]["slot"], 6)

    def test_two_saved_output_views_can_swap_monitors_without_losing_focus(self):
        view = dict(selected="B", views={"B": dict(slot=6, output="external", outputs={"primary": 1, "external": 6})})
        self.restore.session_views(self.token, view, mappings={"B": {"1": 3, "6": 2}})
        self.assertEqual(self.controller.state["views"]["B"],
                         dict(slot=2, output="primary", outputs={"primary": 2, "external": 3}))

    def test_saved_output_views_collapsing_onto_one_monitor_keep_focused_slot(self):
        view = dict(selected="B", views={"B": dict(slot=6, output="external", outputs={"primary": 1, "external": 6})})
        self.controller.target_output = lambda slot: "primary"
        self.restore.session_views(self.token, view, mappings={"B": {"1": 2, "6": 3}})
        self.assertEqual(self.controller.state["views"]["B"], dict(slot=3, output="primary", outputs={"primary": 3}))

    def test_user_group_change_cancels_session(self):
        self.restore.cancel_group_change("B")
        self.assertFalse(self.restore.session_active())
        self.assertFalse(self.restore.reserved("C"))
        with self.assertRaisesRegex(GroupError, "cancelled"):
            self.restore.session_lease(self.token)

    def test_wrong_parent_token_does_not_authorize_child(self):
        with self.assertRaisesRegex(GroupError, "cancelled"):
            self.restore.begin("B", self.owner, uuid.uuid4().hex, session=uuid.uuid4().hex)

    def test_completed_launches_survive_until_final_session_verification(self):
        self.controller.state["launches"]["launch"] = dict(session=self.token, operation="child", done=True,
                                                          owner=None, created=0)
        self.restore.maintain()
        self.assertIn("launch", self.controller.state["launches"])

    def test_session_keeps_group_placeholders_until_it_ends(self):
        operation = uuid.uuid4().hex
        self.controller.state["leases"][operation] = dict(group="A", owner=self.owner, placeholders={"123": 5},
                                                          session=self.token, before=[])
        cleanup = Mock(return_value=(0, 0))
        self.restore.cleanup_placeholders = cleanup
        self.restore.release(operation)
        cleanup.assert_not_called()
        self.assertIs(self.restore.dispatch("session-end", token=self.token), True)
        cleanup.assert_called_once_with(operation, {"123": 5})

    def test_window_without_launch_identity_takes_the_oldest_launch_saved_like_it(self):
        self.restore.property = lambda window, name: None
        self.restore.x11_client_pid = lambda window: None
        zen = SimpleNamespace(window=7, window_instance="Navigator", window_class="zen", window_role="browser",
                              pid=None)
        rules = [{"class": "^zen$", "instance": "^Navigator$", "title": "^Inbox"}]
        self.controller.state["launches"].update(
            newer=dict(done=False, before=[], created=2, match=rules),
            older=dict(done=False, before=[], created=1, match=rules),
            other=dict(done=False, before=[], created=0, match=[{"class": "^helium$"}]))
        self.assertEqual(self.restore.window_token(zen), "older")
        dialog = SimpleNamespace(window=8, window_instance="Toolkit", window_class="zen", pid=None)
        self.assertIsNone(self.restore.window_token(dialog))

    def test_flatpak_window_uses_x11_host_pid_for_launch_token(self):
        self.restore.property = lambda window, name: None
        self.restore.display = SimpleNamespace(has_extension=lambda name: True,
                                               res_query_client_ids=lambda specs: SimpleNamespace(
                                                   ids=[SimpleNamespace(value=[12345])]))
        zen = SimpleNamespace(window=7, window_instance="Navigator", pid=2)
        self.controller.state["launches"]["one"] = dict(done=False, before=[])
        with patch.object(Path, "read_bytes", autospec=True, return_value=b"I3_GROUP_LAUNCH=one\x00") as read:
            self.assertEqual(self.restore.window_token(zen), "one")
        read.assert_called_once_with(Path("/proc/12345/environ"))

    def test_window_startup_id_takes_precedence_over_shared_browser_process(self):
        self.restore.property = lambda window, name: "second" if name == "_NET_STARTUP_ID" else None
        self.restore.x11_client_pid = lambda window: 12345
        window = SimpleNamespace(window=7, window_instance="Navigator", pid=2)
        self.controller.state["launches"].update(first=dict(done=False, before=[]),
                                                 second=dict(done=False, before=[]))
        with patch.object(Path, "read_bytes", return_value=b"I3_GROUP_LAUNCH=first\x00"):
            self.assertEqual(self.restore.window_token(window), "second")

    def test_missing_windows_are_named_by_workspace(self):
        self.controller.tree = lambda: SimpleNamespace(find_by_id=lambda con_id: None)
        self.controller.state["launches"]["launch"] = dict(session=self.token, operation="child", done=False,
                                                          workspace="16", group="B", slot=6)
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token), ["16"])
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token, details=True),
                         {"16": "window did not appear in time"})
        with self.assertRaisesRegex(GroupError, "workspace 16"):
            self.restore.dispatch("session-ready", token=self.token)

    def test_restore_outcomes_keep_pending_and_terminal_errors_in_one_workspace(self):
        operation = uuid.uuid4().hex
        self.controller.state["leases"][operation] = dict(group="B", owner=self.owner, before=[],
                                                          session=self.token, placeholders={})
        self.controller.tree = lambda: SimpleNamespace(find_by_id=lambda _: None, find_by_window=lambda _: None)
        record = dict(session=self.token, operation=operation, workspace="16", group="B", slot=6)
        retry = dict(record, done=False, xwindow=77, error="i3 did not retire the layout placeholder")
        self.controller.state["launches"].update(
            rejected=dict(record, done=True, error="swap was rejected"),
            timed_out=retry,
            transferred=dict(record, done=True, transferred=True),
        )

        self.assertEqual(self.restore.dispatch("session-missing", token=self.token), ["16"])
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token, details=True), {"16": retry["error"]})
        expected = {"pending": {"16": retry["error"]},
                    "failed": {"16": "swap was rejected, window was moved by the user"}}
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token, outcomes=True), expected)

    def test_launch_failure_saves_the_popen_error_as_terminal(self):
        operation = uuid.uuid4().hex
        self.controller.state["leases"][operation] = dict(group="B", owner=self.owner, before=[],
                                                          session=self.token, placeholders={})
        entry = dict(command=["missing-browser"], working_directory="/tmp",
                     group_launch=dict(operation=operation, token="launch", group="B", slot=6))
        self.controller.tree = lambda: SimpleNamespace(find_by_id=lambda _: None)
        error = FileNotFoundError("missing browser executable")
        with patch("group_restore.subprocess.Popen", side_effect=error), self.assertRaises(FileNotFoundError):
            self.restore.launch(operation, "16", entry)
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token, outcomes=True),
                         {"pending": {}, "failed": {"16": str(error)}})

    def test_windows_stranded_by_an_i3_restart_are_shown(self):
        rules = [{"class": "^zen$", "instance": "^Navigator$"}]
        self.controller.state["launches"].update(
            old=dict(done=False, before=[], created=self.restore.started_at - 10, match=rules),
            new=dict(done=False, before=[], created=self.restore.started_at + 1, match=[{"class": "^helium$"}]))
        self.restore.property = lambda window, name: None
        self.restore.x11_client_pid = lambda window: None
        windows = [SimpleNamespace(window=7, window_instance="Navigator", window_class="zen", window_role="", pid=None),
                   SimpleNamespace(window=8, window_instance="helium", window_class="Helium", window_role="", pid=None),
                   SimpleNamespace(window=9, window_instance="other", window_class="Other", window_role="", pid=None)]
        self.restore.hidden_windows = lambda: windows
        shown = []
        self.restore.map_window = shown.append
        clock = [100.0]
        with patch("group_restore.time.monotonic", side_effect=lambda: clock[0]):
            self.restore.show_stranded()
            self.assertEqual(shown, [], "a window is shown only after staying hidden")
            clock[0] += 2.5
            self.restore.show_stranded()
        # Only the pre-restart launch's window.
        self.assertEqual(shown, [7])

    def test_placed_windows_are_found_after_i3_renumbers_containers(self):
        self.controller.groups["B"] = 4
        con = SimpleNamespace(workspace=lambda: SimpleNamespace(num=46))
        self.controller.tree = lambda: SimpleNamespace(find_by_id=lambda con_id: None,
                                                       find_by_window=lambda window: con if window == 77 else None)
        self.controller.state["launches"]["launch"] = dict(session=self.token, operation="child", done=True, window=5,
                                                          xwindow=77, workspace="46", group="B", slot=6)
        tree = SimpleNamespace(find_by_id=lambda _: None, find_by_window=lambda _: None)
        with patch.object(self.controller, "tree", return_value=tree):
            self.assertEqual(self.restore.dispatch("session-missing", token=self.token, outcomes=True),
                             {"pending": {"46": "window did not appear in time"}, "failed": {}})
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token), [])
        self.assertEqual(self.restore.dispatch("session-missing", token=self.token, outcomes=True),
                         {"pending": {}, "failed": {}})

    def test_owner_death_releases_session_reservations(self):
        self.controller.state["session_restore"]["owner"] = [99999999, "0"]
        self.restore.maintain()
        self.assertNotIn("session_restore", self.controller.state)
        self.assertFalse(self.restore.reserved("A"))


class PlaceholderRestoreTests(unittest.TestCase):
    def setUp(self):
        self.operation = "a" * 32
        self.token = "i3-group-" + "b" * 32
        self.mark = f"_group_{self.operation}_4_0"
        self.instance = "never-" + self.token
        self.slot = self.container(20, 200, 4, [self.mark], [{}, {"instance": f"^{self.instance}$"}])
        self.app = self.container(10, 100, 1)
        self.temporary = self.container(20, 300, 4, [self.mark])
        owner = [os.getpid(), process_identity(os.getpid())]
        self.lease = dict(group="A", owner=owner, placeholders={"200": 20})
        self.launch = dict(mark=self.mark, operation=self.operation, group="A", slot=4, workspace="4",
                           owner=owner, done=False, before=[])
        self.controller = SimpleNamespace(
            state=dict(leases={self.operation: self.lease}, launches={self.token: self.launch}),
            groups={"A": 0}, known={}, overflow_seen=set(), save=Mock(),
            selected=lambda: "A", current_slot=lambda: 1,
            tree=Mock(), command=Mock(), resume_workers=Mock(),
            workspace_name=lambda group, slot: str(slot))
        self.restore = Restore(self.controller)
        self.launch["created"] = time.time()
        self.restore.window_token = Mock(side_effect=lambda con:
                                         self.token if con.window == self.app.window and not self.launch["done"] else None)

    @staticmethod
    def container(con_id, window, workspace, marks=(), swallows=()):
        data = dict(id=con_id, window=window, marks=list(marks), swallows=list(swallows))
        return SimpleNamespace(**data, ipc_data=data, window_instance=None,
                               workspace=lambda: SimpleNamespace(num=workspace, name=str(workspace)))

    @staticmethod
    def tree(*nodes):
        return SimpleNamespace(
            ipc_data={"nodes": [node.ipc_data for node in nodes]},
            descendants=lambda: list(nodes),
            leaves=lambda: list(nodes),
            find_by_id=lambda con_id: next((node for node in nodes if node.id == con_id), None),
            find_by_window=lambda window: next((node for node in nodes if node.window == window), None))

    def temporary_display(self, events=()):
        display = self.restore.display = Mock()
        root = display.screen.return_value.root
        root.id = 1
        dummy = root.create_window.return_value
        dummy.id = self.temporary.window
        pending = list(events)
        display.pending_events.side_effect = lambda: len(pending)
        display.next_event.side_effect = lambda: pending.pop(0)
        display.intern_atom.side_effect = lambda name: name
        return root, dummy

    def reparent(self):
        from Xlib import X
        return SimpleNamespace(type=X.ReparentNotify, window=SimpleNamespace(id=self.temporary.window),
                               parent=SimpleNamespace(id=500))

    def test_claim_uses_i3_swallow_and_destroys_only_its_temporary_window(self):
        from Xlib import X, Xatom
        root, dummy = self.temporary_display([self.reparent()])
        confirmed = self.tree(self.temporary, self.app)
        self.controller.tree.return_value = confirmed
        with self.restore.claim_placeholders([self.slot.ipc_data]) as (tree, claimed):
            self.assertIs(tree, confirmed)
            self.assertEqual(claimed, {self.slot.id: self.temporary})
            dummy.destroy.assert_not_called()
        self.assertEqual(root.create_window.call_args.kwargs["event_mask"], X.StructureNotifyMask)
        dummy.set_wm_class.assert_called_once_with(self.instance, "I3GroupRestore")
        dummy.change_property.assert_called_once_with("_NET_WM_USER_TIME", Xatom.CARDINAL, 32, [0])
        dummy.map.assert_called_once_with()
        dummy.destroy.assert_called_once_with()
        self.restore.display.create_resource_object.assert_not_called()

    def test_reparent_alone_does_not_confirm_a_claim_in_the_wrong_slot(self):
        _, dummy = self.temporary_display([self.reparent()])
        misplaced = self.container(30, self.temporary.window, 4)
        self.controller.tree.return_value = self.tree(self.slot, misplaced)
        with self.restore.claim_placeholders([self.slot.ipc_data]) as (_, claimed):
            self.assertEqual(claimed, {})
        dummy.destroy.assert_called_once_with()

    def test_claim_timeout_destroys_temporary_window_and_leaves_placeholder_alone(self):
        _, dummy = self.temporary_display()
        self.controller.tree.return_value = self.tree(self.slot)
        with patch("group_restore.select", return_value=([], [], [])):
            with self.restore.claim_placeholders([self.slot.ipc_data]) as (_, claimed):
                self.assertEqual(claimed, {})
        dummy.destroy.assert_called_once_with()
        self.restore.display.create_resource_object.assert_not_called()

    def test_malformed_swallow_rule_does_not_create_a_window(self):
        root, _ = self.temporary_display()
        for rule in ({"instance": "^never-i3-group-.*$"},
                     {"instance": f"^{self.instance}$", "class": "^AnApplication$"},
                     {"window_role": "^settings$"}):
            with self.subTest(rule=rule):
                self.slot.ipc_data["swallows"] = [{}, rule]
                with self.restore.claim_placeholders([self.slot.ipc_data]) as (_, claimed):
                    self.assertEqual(claimed, {})
        root.create_window.assert_not_called()

    def test_route_swaps_while_temporary_window_occupies_the_saved_slot(self):
        actions = []

        @contextmanager
        def claim(placeholders):
            self.assertEqual(placeholders, [self.slot.ipc_data])
            actions.append("claimed")
            yield self.tree(self.temporary, self.app), {self.slot.id: self.temporary}
            actions.append("closed")

        self.restore.claim_placeholders = claim
        self.controller.command.side_effect = actions.append
        moved = self.container(self.app.id, self.app.window, 4)
        self.controller.tree.side_effect = [self.tree(self.slot, self.app), self.tree(moved)]
        self.assertTrue(self.restore.route(self.app))
        self.assertEqual(actions, ["claimed", "[id=100] swap container with con_id 20", "closed"])
        self.assertEqual(self.launch["window"], self.app.id)
        self.assertTrue(self.launch["done"])

    def test_timed_out_claim_retries_placement(self):
        claims = []
        current = [self.slot, self.app]
        moved = self.container(self.app.id, self.app.window, 4)
        self.controller.tree.side_effect = lambda: self.tree(*current)

        def swap(_command):
            current[:] = [moved]

        self.controller.command.side_effect = swap

        @contextmanager
        def claim(placeholders):
            claims.append(placeholders)
            if len(claims) == 1:
                yield None, {}
            else:
                yield self.tree(self.temporary, self.app), {self.slot.id: self.temporary}

        self.restore.claim_placeholders = claim
        self.assertTrue(self.restore.route(self.app))
        self.controller.command.assert_not_called()
        self.assertTrue(self.launch["error"])
        self.assertFalse(self.launch["done"])
        self.assertEqual(self.launch["xwindow"], self.app.window)

        self.restore.maintain()
        self.assertEqual(claims, [[self.slot.ipc_data]] * 2)
        self.controller.command.assert_called_once_with("[id=100] swap container with con_id 20")
        self.assertEqual(self.launch["window"], moved.id)
        self.assertTrue(self.launch["done"])
        self.assertNotIn("error", self.launch)

    def test_placement_retry_keeps_its_window_and_ends_at_release(self):
        self.launch.update(window=self.app.id, xwindow=self.app.window)
        rules = [{"class": "^Navigator$"}]
        self.launch["match"] = rules
        other = "i3-group-" + "c" * 32
        self.controller.state["launches"][other] = dict(done=False, before=[], match=rules)
        restore = Restore(self.controller)
        restore.property = Mock(return_value=None)
        restore.x11_client_pid = Mock(return_value=None)
        for window, token in ((self.app.window, self.token), (101, other)):
            con = SimpleNamespace(window=window, window_class="Navigator", window_instance=None, pid=None)
            self.assertEqual(restore.window_token(con), token)
        self.controller.tree.return_value = self.tree(self.app)
        restore.release(self.operation)
        self.assertTrue(self.launch["done"])
        self.assertFalse(self.controller.state["launches"][other]["done"])

    def test_failed_swap_retires_the_temporary_window_and_reports_the_error(self):
        _, dummy = self.temporary_display([self.reparent()])
        self.controller.tree.side_effect = [self.tree(self.slot, self.app), self.tree(self.temporary, self.app)]

        def reject_swap(_command):
            dummy.destroy.assert_not_called()
            raise GroupError("swap was rejected")

        self.controller.command.side_effect = reject_swap
        self.assertTrue(self.restore.route(self.app))
        self.assertEqual(self.launch["error"], "swap was rejected")
        self.assertTrue(self.launch["done"])
        dummy.destroy.assert_called_once_with()
        self.restore.display.create_resource_object.assert_not_called()

    def test_cleanup_claims_only_live_placeholders_in_its_operation(self):
        unrelated = self.container(21, 201, 4, [f"_group_{'c' * 32}_4_0"],
                                   self.slot.ipc_data["swallows"])
        self.controller.tree.return_value = self.tree(self.slot, self.app, unrelated)
        handled = []

        @contextmanager
        def claim(placeholders):
            handled.extend(placeholders)
            yield self.tree(self.temporary), {self.slot.id: self.temporary}

        self.restore.claim_placeholders = claim
        self.restore.cleanup_placeholders(self.operation)
        self.assertEqual(handled, [self.slot.ipc_data])
        self.controller.command.assert_not_called()

    def test_a_kill_reports_placeholders_it_could_not_retire_as_left_open(self):
        @contextmanager
        def claim(placeholders):
            yield self.tree(self.temporary), {self.slot.id: self.temporary}

        self.restore.claim_placeholders = claim
        other = self.container(21, 201, 4, swallows=[{"instance": "^unclaimable$"}])
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            self.restore.retire_placeholders([self.slot.ipc_data, other.ipc_data])
        self.assertEqual(stderr.getvalue(), "Kill: left 1 layout placeholder(s) open\n")
        self.controller.command.assert_not_called()

    def test_timed_out_cleanup_retries_after_release_and_controller_restart(self):
        claims = []
        self.controller.state["launches"].clear()
        self.controller.tree.return_value = self.tree(self.slot)

        @contextmanager
        def claim(placeholders):
            claims.append(placeholders)
            if len(claims) == 1:
                yield None, {}
            else:
                yield self.tree(self.temporary), {self.slot.id: self.temporary}
                self.controller.tree.return_value = self.tree()

        self.restore.claim_placeholders = claim
        with patch("builtins.print"):
            self.restore.release(self.operation, cancelled=True)
        self.assertFalse(self.restore.reserved("A"))
        self.assertEqual(self.controller.state["placeholder_cleanup"][self.operation], {"200": 20})

        self.controller.state = json.loads(json.dumps(self.controller.state))
        restarted = Restore(self.controller)
        restarted.claim_placeholders = claim
        restarted.maintain()
        self.assertEqual(claims, [[self.slot.ipc_data]] * 2)
        self.assertFalse(self.controller.state.get("placeholder_cleanup"))

    def test_session_end_reports_deferred_and_failed_cleanup(self):
        token = "c" * 32
        self.lease["session"] = token
        self.controller.state["session_restore"] = dict(token=token, owner=self.lease["owner"], groups=["A"])
        malformed = self.container(21, 201, 4, [f"_group_{self.operation}_4_1"],
                                   [{"instance": "^malformed$"}])
        self.controller.tree.return_value = self.tree(self.slot, malformed)

        @contextmanager
        def claim(_placeholders):
            yield None, {}

        self.restore.claim_placeholders = claim
        with patch("builtins.print"):
            result = self.restore.dispatch("session-end", token=token, details=True)
        self.assertEqual(result, {"cleanup_pending": 1, "cleanup_failed": 1})
        self.assertNotIn("session_restore", self.controller.state)
        self.assertFalse(self.restore.reserved("A"))
        self.assertEqual(self.controller.state["placeholder_cleanup"][self.operation], {"200": 20})


if __name__ == "__main__":
    unittest.main()
