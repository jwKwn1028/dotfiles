#!/usr/bin/python3
"""Test URL recovery with synthetic browser sessions and X11 mocks."""

from __future__ import annotations

import importlib.util
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "zen-url-state.py"
if not SOURCE.is_file():
    SOURCE = ROOT / "executable_zen-url-state.py"
SPEC = importlib.util.spec_from_file_location("zen_url_state", SOURCE)
assert SPEC is not None and SPEC.loader is not None
ZEN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ZEN)
os.environ["HELIUM_PROFILE_ROOTS"] = ""  # Not the live session; HeliumSessionTests sets its own.
MODIFIERS_RELEASED = ZEN.modifiers_released
ZEN.modifiers_released = lambda: True  # Not the live keyboard; ModifierWaitTests uses the real one.

import lz4.block  # noqa: E402  the subject bails out without it, so import after


def mozlz4(payload) -> bytes:
    return b"mozLz40\0" + lz4.block.compress(json.dumps(payload).encode("utf-8"))


def entry(url, title="T"):
    return {"url": url, "title": title}


class NormalizeTitleTests(unittest.TestCase):
    def test_strips_each_known_browser_suffix(self) -> None:
        for suffix in (
            " — Zen Browser", " - Zen Browser", " — Zen",
            " - Zen", " — Helium", " - Helium",
        ):
            self.assertEqual(ZEN.normalize_title("Docs" + suffix), "Docs")

    def test_strips_only_one_suffix(self) -> None:
        self.assertEqual(ZEN.normalize_title("Docs - Zen - Zen"), "Docs - Zen")
        self.assertEqual(ZEN.normalize_title("Docs - Helium - Zen"), "Docs - Helium")

    def test_collapses_whitespace(self) -> None:
        self.assertEqual(ZEN.normalize_title("  a \t b\nc  "), "a b c")

    def test_accepts_none(self) -> None:
        self.assertEqual(ZEN.normalize_title(None), "")

    def test_leaves_an_unsuffixed_title_alone(self) -> None:
        self.assertEqual(ZEN.normalize_title("Zen Browser docs"), "Zen Browser docs")


class ReopenableUrlTests(unittest.TestCase):
    def test_accepts_schemed_urls(self) -> None:
        for url in ("https://x.test/a", "file:///tmp/a", "view-source:https://x.test"):
            self.assertTrue(ZEN.is_reopenable_url(url), url)

    def test_rejects_blank_and_unschemed(self) -> None:
        for url in ("", None, "about:blank", "x.test/a", "/tmp/a", "://x"):
            self.assertFalse(ZEN.is_reopenable_url(url), repr(url))

    def test_keeps_other_about_pages(self) -> None:
        self.assertTrue(ZEN.is_reopenable_url("about:config"))


class DecodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_reads_compressed_and_plain_json(self) -> None:
        packed = self.dir / "a.jsonlz4"
        packed.write_bytes(mozlz4({"k": 1}))
        self.assertEqual(ZEN.decode_mozlz4(packed), {"k": 1})

        plain = self.dir / "b.json"
        plain.write_bytes(b'{"k": 2}')
        self.assertEqual(ZEN.decode_mozlz4(plain), {"k": 2})

    def test_profile_is_the_dir_above_a_backup(self) -> None:
        self.assertEqual(
            ZEN.profile_for_session_file(
                Path("/p/prof/sessionstore-backups/recovery.jsonlz4")
            ),
            Path("/p/prof"),
        )
        self.assertEqual(
            ZEN.profile_for_session_file(Path("/p/prof/sessionstore.jsonlz4")),
            Path("/p/prof"),
        )


class SelectedEntryTests(unittest.TestCase):
    def test_index_is_one_based(self) -> None:
        tab = {"index": 1, "entries": [entry("https://a.test"), entry("https://b.test")]}
        self.assertEqual(ZEN.selected_entry(tab)["url"], "https://a.test")

    def test_missing_index_takes_the_last_entry(self) -> None:
        tab = {"entries": [entry("https://a.test"), entry("https://b.test")]}
        self.assertEqual(ZEN.selected_entry(tab)["url"], "https://b.test")

    def test_unparsable_index_takes_the_last_entry(self) -> None:
        tab = {"index": "junk", "entries": [entry("https://a.test"), entry("https://b.test")]}
        self.assertEqual(ZEN.selected_entry(tab)["url"], "https://b.test")

    def test_out_of_range_index_is_no_entry(self) -> None:
        self.assertIsNone(ZEN.selected_entry({"index": 9, "entries": [entry("https://a.test")]}))
        self.assertIsNone(ZEN.selected_entry({"index": -1, "entries": [entry("https://a.test")]}))

    def test_a_zero_index_means_absent(self) -> None:
        tab = {"index": 0, "entries": [entry("https://a.test"), entry("https://b.test")]}
        self.assertEqual(ZEN.selected_entry(tab)["url"], "https://b.test")

    def test_no_entries_is_no_entry(self) -> None:
        self.assertIsNone(ZEN.selected_entry({"entries": []}))
        self.assertIsNone(ZEN.selected_entry({}))


class SessionParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, name, payload):
        path = self.dir / name
        path.write_bytes(mozlz4(payload))
        return path

    def test_firefox_window_takes_its_selected_tab(self) -> None:
        path = self.write("sessionstore.jsonlz4", {
            "windows": [{
                "selected": 2,
                "tabs": [
                    {"index": 1, "entries": [entry("https://one.test", "One")]},
                    {"index": 1, "entries": [entry("https://two.test", "Two")]},
                ],
            }],
        })
        pages = ZEN.pages_from_firefox_session(path)
        self.assertEqual([p["url"] for p in pages], ["https://two.test"])
        self.assertEqual(pages[0]["browser"], "zen")
        self.assertEqual(pages[0]["session_window_index"], 0)
        self.assertEqual(pages[0]["title_key"], "Two")

    def test_firefox_out_of_range_selection_is_skipped(self) -> None:
        path = self.write("sessionstore.jsonlz4", {
            "windows": [{"selected": 5, "tabs": [{"entries": [entry("https://a.test")]}]}],
        })
        self.assertEqual(ZEN.pages_from_firefox_session(path), [])

    def test_firefox_unreopenable_selection_is_skipped(self) -> None:
        path = self.write("sessionstore.jsonlz4", {
            "windows": [{"selected": 1, "tabs": [{"entries": [entry("about:blank")]}]}],
        })
        self.assertEqual(ZEN.pages_from_firefox_session(path), [])

    def test_a_corrupt_session_file_yields_nothing(self) -> None:
        path = self.dir / "broken.jsonlz4"
        path.write_bytes(b"mozLz40\0not-lz4-at-all")
        self.assertEqual(ZEN.pages_from_firefox_session(path), [])
        self.assertEqual(ZEN.pages_from_zen_session(path), [])

    def test_zen_sessions_are_a_flat_tab_list(self) -> None:
        path = self.write("zen-sessions.jsonlz4", {
            "tabs": [
                {"index": 1, "entries": [entry("https://one.test", "One")]},
                {"index": 1, "entries": [entry("about:blank", "Blank")]},
                {"index": 1, "entries": [entry("https://three.test", "Three")]},
            ],
        })
        pages = ZEN.pages_from_zen_session(path)
        self.assertEqual([p["url"] for p in pages], ["https://one.test", "https://three.test"])
        self.assertEqual([p["session_window_index"] for p in pages], [0, 2])


class SessionDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "profiles"
        self.root.mkdir()
        self._saved = os.environ.get("ZEN_PROFILE_ROOTS")
        os.environ["ZEN_PROFILE_ROOTS"] = str(self.root)
        self.addCleanup(self.restore_env)

    def restore_env(self) -> None:
        if self._saved is None:
            os.environ.pop("ZEN_PROFILE_ROOTS", None)
        else:
            os.environ["ZEN_PROFILE_ROOTS"] = self._saved

    def profile(self, name, files, mtimes=None):
        prof = self.root / name
        (prof / "sessionstore-backups").mkdir(parents=True)
        for rel in files:
            path = prof / rel
            path.write_bytes(mozlz4({"windows": []}))
            if mtimes and rel in mtimes:
                os.utime(path, (mtimes[rel], mtimes[rel]))
        return prof

    def test_newest_session_file_comes_first(self) -> None:
        self.profile("p1", ["sessionstore.jsonlz4",
                            "sessionstore-backups/recovery.jsonlz4"],
                     {"sessionstore.jsonlz4": 1000,
                      "sessionstore-backups/recovery.jsonlz4": 2000})
        found = ZEN.firefox_session_files()
        self.assertEqual([p.name for p in found], ["recovery.jsonlz4", "sessionstore.jsonlz4"])

    def test_a_missing_root_is_not_an_error(self) -> None:
        os.environ["ZEN_PROFILE_ROOTS"] = str(self.root / "nope")
        self.assertEqual(ZEN.firefox_session_files(), [])
        self.assertEqual(ZEN.zen_session_files(), [])

    def test_zen_sessions_are_found_per_profile(self) -> None:
        prof = self.profile("p1", [])
        (prof / "zen-sessions.jsonlz4").write_bytes(mozlz4({"tabs": []}))
        self.assertEqual([p.parent.name for p in ZEN.zen_session_files()], ["p1"])

    def test_only_the_newest_file_per_firefox_profile_is_read(self) -> None:
        prof = self.root / "p1"
        (prof / "sessionstore-backups").mkdir(parents=True)
        payload = {"windows": [{"selected": 1,
                                "tabs": [{"entries": [entry("https://a.test", "A")]}]}]}
        (prof / "sessionstore.jsonlz4").write_bytes(mozlz4(payload))
        (prof / "sessionstore-backups/recovery.jsonlz4").write_bytes(mozlz4(payload))
        self.assertEqual([p["url"] for p in ZEN.active_pages()], ["https://a.test"])

    def test_selected_tab_takes_precedence_over_flat_tabs_in_its_profile(self) -> None:
        prof = self.profile("p1", [])
        selected = {"entries": [entry("https://selected.test", "Docs")]}
        background = {"entries": [entry("https://background.test", "Docs")]}
        fallback = {"entries": [entry("https://fallback.test", "Cache only")]}
        selected_file = prof / "sessionstore.jsonlz4"
        cached_file = prof / "zen-sessions.jsonlz4"
        selected_file.write_bytes(mozlz4({"windows": [
            {"selected": 1, "tabs": [selected, background]},
        ]}))
        cached_file.write_bytes(mozlz4({"tabs": [selected, background, fallback]}))
        os.utime(selected_file, (2000, 2000))
        os.utime(cached_file, (1000, 1000))
        window = MatchPagesTests.window(1, "Docs")
        match, cached = ZEN.match_pages([window, MatchPagesTests.window(2, "Cache only")], ZEN.active_pages())
        self.assertEqual(match["url"], "https://selected.test")
        self.assertEqual(Path(match["session_file"]).name, "sessionstore.jsonlz4")
        self.assertEqual(cached["url"], "https://fallback.test")

        other = self.profile("p2", [])
        (other / "zen-sessions.jsonlz4").write_bytes(mozlz4({"tabs": [background]}))
        match, = ZEN.match_pages([window], ZEN.active_pages())
        self.assertIsNone(match["url"])
        self.assertEqual(match["capture_reason"], "conflicting-session-urls")

    def test_history_or_uncertain_freshness_does_not_hide_a_conflicting_flat_tab(self) -> None:
        prof = self.profile("p1", [])
        cached_file = prof / "zen-sessions.jsonlz4"
        cached_file.write_bytes(mozlz4({"tabs": [{"entries": [entry("https://cached.test", "Docs")]}]}))
        os.utime(cached_file, (2000, 2000))
        for name, mtime in (("previous.jsonlz4", 3000), ("recovery.jsonlz4", 1000), ("recovery.jsonlz4", 2000)):
            with self.subTest(name=name, mtime=mtime):
                selected_file = prof / "sessionstore-backups" / name
                selected_file.write_bytes(mozlz4({"windows": [
                    {"selected": 1, "tabs": [{"entries": [entry("https://selected.test", "Docs")]}]},
                ]}))
                os.utime(selected_file, (mtime, mtime))
                match, = ZEN.match_pages([MatchPagesTests.window(1, "Docs")], ZEN.active_pages())
                self.assertIsNone(match["url"])
                self.assertEqual(match["capture_reason"], "conflicting-session-urls")
                selected_file.unlink()


class WalkTreeTests(unittest.TestCase):
    @staticmethod
    def con(wid, cls, title, role=None, **extra):
        props = {"class": cls, "title": title}
        if role is not None:
            props["window_role"] = role
        return {"type": "con", "window": wid, "window_properties": props, **extra}

    def tree(self, *children):
        return {"type": "workspace", "name": "3", "nodes": list(children)}

    def test_reports_browser_windows_with_their_workspace(self) -> None:
        found = list(ZEN.walk_i3(self.tree(self.con(1, "zen", "Docs - Zen"))))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["workspace"], "3")
        self.assertEqual(found[0]["window_id"], "1")
        self.assertEqual(found[0]["title_key"], "Docs")
        self.assertEqual(found[0]["browser"], "zen")

    def test_matches_the_class_case_insensitively(self) -> None:
        found = list(ZEN.walk_i3(self.tree(self.con(1, "Helium", "Mail - Helium"))))
        self.assertEqual([w["browser"] for w in found], ["helium"])

    def test_ignores_other_applications(self) -> None:
        self.assertEqual(list(ZEN.walk_i3(self.tree(self.con(1, "Ghostty", "shell")))), [])

    def test_ignores_non_browser_roles(self) -> None:
        self.assertEqual(
            list(ZEN.walk_i3(self.tree(self.con(1, "zen", "Save", role="Popup")))), [])
        self.assertEqual(
            len(list(ZEN.walk_i3(self.tree(self.con(1, "zen", "Docs", role="browser"))))), 1)

    def test_ignores_containers_without_a_window(self) -> None:
        split = {"type": "con", "window": None,
                 "window_properties": {"class": "zen"}, "nodes": []}
        self.assertEqual(list(ZEN.walk_i3(self.tree(split))), [])

    def test_descends_into_floating_windows(self) -> None:
        ws = {"type": "workspace", "name": "4", "nodes": [],
              "floating_nodes": [{"type": "con", "nodes": [self.con(7, "zen", "F")]}]}
        found = list(ZEN.walk_i3(ws))
        self.assertEqual([(w["window_id"], w["workspace"]) for w in found], [("7", "4")])


class MatchPagesTests(unittest.TestCase):
    @staticmethod
    def window(wid, title, browser="zen", workspace="1"):
        return {"workspace": workspace, "window_id": str(wid), "title": title,
                "title_key": ZEN.normalize_title(title), "browser": browser}

    @staticmethod
    def page(url, title, browser="zen"):
        return {"title": title, "title_key": ZEN.normalize_title(title), "url": url,
                "profile": "/p", "session_file": "/p/s", "session_window_index": 0,
                "browser": browser}

    def test_matches_on_the_normalised_title(self) -> None:
        matches = ZEN.match_pages(
            [self.window(1, "Docs - Zen")], [self.page("https://d.test", "Docs")])
        self.assertEqual([m["url"] for m in matches], ["https://d.test"])
        self.assertEqual(matches[0]["window_id"], "1")

    def test_an_unmatched_window_keeps_its_slot(self) -> None:
        matches = ZEN.match_pages([self.window(1, "Nothing")],
                                  [self.page("https://d.test", "Docs"), self.page("https://m.test", "Mail")])
        self.assertEqual([(match["window_id"], match["url"]) for match in matches], [("1", None)])
        self.assertEqual((matches[0]["capture_status"], matches[0]["capture_reason"]),
                         ("missing", "no-matching-session-page"))

    def test_a_single_candidate_does_not_identify_either_same_title_window(self) -> None:
        matches = ZEN.match_pages(
            [self.window(1, "Docs", workspace="4"), self.window(2, "Docs", workspace="16")],
            [self.page("https://d.test", "Docs")])
        self.assertEqual([(match["window_id"], match["url"]) for match in matches],
                         [("1", None), ("2", None)])
        self.assertEqual({(match["capture_status"], match["capture_reason"]) for match in matches},
                         {("ambiguous", "duplicate-window-title")})

    def test_two_candidates_do_not_identify_either_same_title_window(self) -> None:
        matches = ZEN.match_pages(
            [self.window(1, "Docs", workspace="4"), self.window(2, "Docs", workspace="16")],
            [self.page("https://a.test", "Docs"), self.page("https://b.test", "Docs")])
        self.assertEqual([(match["window_id"], match["url"]) for match in matches],
                         [("1", None), ("2", None)])

    def test_one_window_with_two_distinct_candidate_urls_is_unresolved(self) -> None:
        matches = ZEN.match_pages(
            [self.window(1, "Docs")],
            [self.page("https://a.test", "Docs"), self.page("https://b.test", "Docs")])
        self.assertEqual([match["url"] for match in matches], [None])
        self.assertEqual((matches[0]["capture_status"], matches[0]["capture_reason"]),
                         ("ambiguous", "conflicting-session-urls"))

    def test_multiple_records_for_one_distinct_url_can_identify_a_unique_window(self) -> None:
        page = self.page("https://docs.test", "Docs")
        matches = ZEN.match_pages(
            [self.window(1, "Docs")],
            [page, dict(page, session_file="/p/backup", session_window_index=3)])
        self.assertEqual([(match["window_id"], match["url"]) for match in matches],
                         [("1", "https://docs.test")])
        self.assertEqual((matches[0]["capture_status"], matches[0]["capture_reason"]),
                         ("captured", "session-file"))

    def test_a_page_of_another_browser_is_not_used(self) -> None:
        matches = ZEN.match_pages([self.window(1, "Mail", browser="helium")],
                                  [self.page("https://m.test", "Mail", browser="zen")])
        self.assertEqual([match["url"] for match in matches], [None])

    def test_each_browser_matches_its_own_page(self) -> None:
        matches = ZEN.match_pages(
            [self.window(1, "Mail", browser="helium"), self.window(2, "Mail")],
            [self.page("https://zen.test", "Mail"),
             self.page("https://hel.test", "Mail", browser="helium")])
        self.assertEqual({m["window_id"]: m["url"] for m in matches},
                         {"1": "https://hel.test", "2": "https://zen.test"})

    def test_an_inferable_browsers_lone_window_takes_its_lone_page_as_inferred(self) -> None:
        # Helium titles an in-page YouTube navigation after the previous video.
        matches = ZEN.match_pages([self.window(1, "New video - YouTube - Helium", browser="helium")],
                                  [self.page("https://y.test/new", "Old video - YouTube", browser="helium")],
                                  inferable={"helium"})
        self.assertEqual((matches[0]["url"], matches[0]["capture_status"], matches[0]["capture_reason"]),
                         ("https://y.test/new", "inferred", "only-window"))

    def test_without_inference_evidence_a_lone_page_is_not_taken(self) -> None:
        window, page = self.window(1, "New", browser="helium"), self.page("https://a.test", "A", browser="helium")
        cases = (
            ([window], [page], ()),
            ([window], [page, self.page("https://b.test", "B", browser="helium")], {"helium"}),
            ([window, self.window(2, "A", browser="helium")], [page], {"helium"}),
        )
        for windows, pages, inferable in cases:
            with self.subTest(windows=len(windows), pages=len(pages), inferable=bool(inferable)):
                matches = ZEN.match_pages(windows, pages, inferable=inferable)
                self.assertIsNone(matches[0]["url"])
                self.assertEqual(matches[0]["capture_reason"], "no-matching-session-page")

    def test_the_match_carries_the_page_provenance(self) -> None:
        matches = ZEN.match_pages([self.window(1, "Docs", workspace="7")],
                                  [self.page("https://d.test", "Docs")])
        self.assertEqual(matches[0]["workspace"], "7")
        self.assertEqual(matches[0]["session_file"], "/p/s")
        self.assertEqual(matches[0]["profile"], "/p")


class LiveCaptureGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = {k: os.environ.get(k) for k in ("ZEN_LIVE_URL_CAPTURE", "DISPLAY")}
        self.addCleanup(self.restore)
        self.calls = []
        real = ZEN.command_available
        ZEN.command_available = lambda name: self.calls.append(name) or True
        self.addCleanup(setattr, ZEN, "command_available", real)

    def restore(self) -> None:
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_the_opt_out_skips_the_capture(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "0"
        os.environ["DISPLAY"] = ":0"
        self.assertEqual(ZEN.live_page_state([{"window_id": "1"}]), [])
        self.assertEqual(self.calls, [])

    def test_a_headless_save_skips_the_capture(self) -> None:
        os.environ.pop("ZEN_LIVE_URL_CAPTURE", None)
        os.environ.pop("DISPLAY", None)
        self.assertEqual(ZEN.live_page_state([{"window_id": "1"}]), [])
        self.assertEqual(self.calls, [])

    def test_held_modifiers_skip_the_capture_without_touching_focus(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        with (
            patch.object(ZEN, "modifiers_released", return_value=False),
            patch.object(ZEN, "xdotool") as xdotool,
            patch.object(ZEN, "clipboard_text") as clipboard,
        ):
            self.assertEqual(ZEN.live_page_state([{"window_id": "1"}]), [])
        xdotool.assert_not_called()
        clipboard.assert_not_called()

    def test_missing_tools_skip_the_capture(self) -> None:
        os.environ.pop("ZEN_LIVE_URL_CAPTURE", None)
        os.environ["DISPLAY"] = ":0"
        ZEN.command_available = lambda name: False
        self.assertEqual(ZEN.live_page_state([{"window_id": "1"}]), [])

    def test_an_unreadable_clipboard_skips_capture_before_it_can_be_replaced(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        with (
            patch.object(ZEN, "clipboard_text", return_value=None),
            patch.object(ZEN, "clipboard_unowned", return_value=False),
            patch.object(ZEN, "xdotool", return_value="7") as xdotool,
            patch.object(ZEN, "live_url_for_window") as capture,
            patch.object(ZEN, "restore_clipboard") as restore,
        ):
            self.assertEqual(ZEN.live_page_state([{"window_id": "1"}]), [])
        capture.assert_not_called()
        restore.assert_not_called()
        self.assertTrue(all(call.args[0] == "getactivewindow" for call in xdotool.call_args_list))

    @staticmethod
    def capture_with_marker(_window_id, write_marker):
        return "https://docs.test" if write_marker("capture marker") else None

    def test_an_unowned_clipboard_is_cleared_after_capture(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        windows = [MatchPagesTests.window(1, "Docs")]
        with (
            patch.object(ZEN, "clipboard_text", return_value=None),
            patch.object(ZEN, "xdotool", return_value="7"),
            patch.object(ZEN, "live_url_for_window", side_effect=self.capture_with_marker),
            patch.object(ZEN.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
        ):
            self.assertEqual([item["url"] for item in ZEN.live_page_state(windows)], ["https://docs.test"])
        self.assertEqual([call.args[0][-1] for call in run.call_args_list],
                         ["--clipboard-unowned", "-in", "--clear-clipboard"])
        self.assertTrue(all(call.kwargs["timeout"] == 2.0 for call in run.call_args_list))
        self.assertTrue(all(call.kwargs["stdout"] == subprocess.DEVNULL for call in run.call_args_list))

    def test_clipboard_probe_checks_owner_and_clears_to_x_none(self) -> None:
        with patch("Xlib.display.Display") as display:
            connection = display.return_value
            connection.intern_atom.return_value = 20
            connection.get_selection_owner.side_effect = [42, 0]
            self.assertFalse(ZEN.probe_clipboard_unowned())
            connection.create_resource_object.assert_not_called()
            self.assertTrue(ZEN.probe_clipboard_unowned(clear=True))
        connection.create_resource_object.assert_called_once_with("window", 0)
        connection.create_resource_object.return_value.set_selection_owner.assert_called_once_with(20, 0)

    def test_ownership_query_timeout_leaves_clipboard_and_focus_alone(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        with (
            patch.object(ZEN, "clipboard_text", return_value=None),
            patch.object(ZEN, "xdotool", return_value="7") as xdotool,
            patch.object(ZEN, "live_url_for_window") as capture,
            patch.object(ZEN.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 2)),
        ):
            self.assertEqual(ZEN.live_page_state([MatchPagesTests.window(1, "Docs")]), [])
        capture.assert_not_called()
        xdotool.assert_called_once_with("getactivewindow")

    def test_clipboard_clear_timeout_discards_capture_and_restores_focus(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        with (
            patch.object(ZEN, "clipboard_text", return_value=None),
            patch.object(ZEN, "xdotool", return_value="7") as xdotool,
            patch.object(ZEN, "live_url_for_window", side_effect=self.capture_with_marker),
            patch.object(ZEN.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0),
                subprocess.TimeoutExpired([], 2),
            ]),
        ):
            self.assertEqual(ZEN.live_page_state([MatchPagesTests.window(1, "Docs")]), [])
        self.assertEqual(xdotool.call_args.args, ("windowactivate", "--sync", "7"))

    def test_failed_activation_leaves_new_clipboard_copy_alone(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        clipboard = None

        def xdotool(action, *args, **options):
            nonlocal clipboard
            if action == "getactivewindow":
                return "7"
            if action == "windowactivate" and args[-1] == "1":
                clipboard = "new copy"
                return None
            return ""

        with (
            patch.object(ZEN, "clipboard_text", side_effect=lambda: clipboard),
            patch.object(ZEN, "clipboard_unowned", return_value=True),
            patch.object(ZEN, "xdotool", side_effect=xdotool) as focus,
            patch.object(ZEN, "restore_clipboard") as restore,
        ):
            self.assertEqual(ZEN.live_page_state([MatchPagesTests.window(1, "Docs")]), [])
        restore.assert_not_called()
        self.assertEqual(clipboard, "new copy")
        self.assertEqual(focus.call_args.args, ("windowactivate", "--sync", "7"))

    def test_empty_clipboard_text_is_restored_after_capture(self) -> None:
        os.environ["ZEN_LIVE_URL_CAPTURE"] = "1"
        os.environ["DISPLAY"] = ":mock"
        windows = [MatchPagesTests.window(1, "Docs")]
        with (
            patch.object(ZEN, "clipboard_text", return_value=""),
            patch.object(ZEN, "xdotool", return_value="7"),
            patch.object(ZEN, "live_url_for_window", side_effect=self.capture_with_marker),
            patch.object(ZEN, "restore_clipboard") as restore,
        ):
            self.assertEqual([item["url"] for item in ZEN.live_page_state(windows)], ["https://docs.test"])
        self.assertEqual([call.args for call in restore.call_args_list], [("capture marker",), ("",)])


class ModifierWaitTests(unittest.TestCase):
    def run_probe(self, side_effect=None, returncode=0):
        result = subprocess.CompletedProcess([], returncode)
        with patch.object(ZEN.subprocess, "run", side_effect=side_effect, return_value=result) as run:
            released = MODIFIERS_RELEASED()
        return released, run

    def test_the_probe_runs_bounded_with_stdout_discarded(self) -> None:
        released, run = self.run_probe()
        self.assertTrue(released)
        self.assertEqual(run.call_args.args[0][-1], "--modifiers-released")
        self.assertEqual((run.call_args.kwargs["timeout"], run.call_args.kwargs["stdout"]), (3.0, subprocess.DEVNULL))

    def test_held_keys_a_timeout_or_a_crash_skip_address_bar_capture(self) -> None:
        for side_effect, returncode in ((None, 1), (subprocess.TimeoutExpired("probe", 3.0), 0), (OSError(), 0)):
            with self.subTest(side_effect=side_effect, returncode=returncode):
                self.assertFalse(self.run_probe(side_effect, returncode)[0])


@unittest.skipUnless(importlib.util.find_spec("Xlib"), "python-xlib is not installed")
class ModifierProbeTests(unittest.TestCase):
    class Display:
        def __init__(self, held, close_error=None):
            self.held = iter(held)
            self.reads = 0
            self.close_error = close_error

        def get_modifier_mapping(self):
            return [[50, 66], [37]]  # Shift_L, Caps_Lock; Control_L

        def keycode_to_keysym(self, code, _index):
            from Xlib import XK
            return XK.XK_Caps_Lock if code == 66 else code

        def query_keymap(self):
            self.reads += 1
            keymap = bytearray(32)
            for code in next(self.held):
                keymap[code // 8] |= 1 << (code % 8)
            return keymap

        def close(self):
            if self.close_error:
                raise self.close_error

    def probe(self, fake, timeout=2.0):
        from Xlib import display
        with patch.object(display, "Display", return_value=fake), patch.object(ZEN.time, "sleep"):
            return ZEN.probe_modifiers_released(timeout)

    def test_waits_for_release_reading_the_keyboard_once_per_poll(self) -> None:
        # Ctrl, then Shift, is held: per-key reads would see neither.
        fake = self.Display([(37, 66), (50,), (66,)])
        self.assertTrue(self.probe(fake))
        self.assertEqual(fake.reads, 3)

    def test_gives_up_while_a_modifier_stays_held(self) -> None:
        self.assertFalse(self.probe(self.Display(itertools.repeat((50,))), timeout=0))

    def test_a_failing_close_does_not_escape(self) -> None:
        self.assertTrue(self.probe(self.Display([()], close_error=ConnectionError("closed"))))

    def test_an_unreachable_display_counts_as_held(self) -> None:
        from Xlib import display
        with patch.object(display, "Display", side_effect=OSError("no display")):
            self.assertFalse(ZEN.probe_modifiers_released())


class LiveKeyTests(unittest.TestCase):
    def capture(self, activated=True, lose_focus_after=None, copied="https://live.test",
                failed_key=None, clipboard_writable=True):
        keys = []
        active = "7"
        clipboard = "https://previous.test"

        def xdotool(*args, timeout=1.5):
            nonlocal active, clipboard
            if args[0] == "windowactivate":
                if lose_focus_after == "windowactivate":
                    active = "9"
                return "" if activated else None
            if args[0] == "getactivewindow":
                return active + "\n"
            key = args[-1]
            keys.append(key)
            if key == failed_key:
                return None
            if key == "ctrl+c" and copied is not None:
                clipboard = copied
            if key == lose_focus_after:
                active = "9"
            return ""

        def set_clipboard(text):
            nonlocal clipboard
            if clipboard_writable:
                clipboard = text
            return True

        with patch.multiple(ZEN, xdotool=xdotool, clipboard_text=lambda: clipboard), patch.object(ZEN.time, "sleep"):
            return ZEN.live_url_for_window("7", set_clipboard), keys

    def test_a_confirmed_window_gets_every_key(self) -> None:
        self.assertEqual(self.capture(), ("https://live.test", ["ctrl+l", "ctrl+c", "Escape"]))

    def test_a_failed_activation_sends_no_keys(self) -> None:
        self.assertEqual(self.capture(activated=False), (None, []))

    def test_focus_lost_mid_capture_stops_the_keys(self) -> None:
        self.assertEqual(self.capture(lose_focus_after="windowactivate"), (None, []))
        self.assertEqual(self.capture(lose_focus_after="ctrl+l"), (None, ["ctrl+l"]))
        self.assertEqual(self.capture(lose_focus_after="ctrl+c"), (None, ["ctrl+l", "ctrl+c"]))

    def test_unverified_clipboard_marker_prevents_using_an_existing_url(self) -> None:
        self.assertEqual(self.capture(clipboard_writable=False), (None, []))

    def test_a_copy_that_leaves_the_marker_is_not_a_capture(self) -> None:
        url, keys = self.capture(copied=None)
        self.assertIsNone(url)
        self.assertIn("ctrl+c", keys)

    def test_copying_the_same_url_as_the_previous_clipboard_can_succeed(self) -> None:
        self.assertEqual(self.capture(copied="https://previous.test"),
                         ("https://previous.test", ["ctrl+l", "ctrl+c", "Escape"]))

    def test_a_failed_copy_command_is_not_a_capture(self) -> None:
        url, keys = self.capture(failed_key="ctrl+c")
        self.assertIsNone(url)
        self.assertIn("ctrl+c", keys)

    def test_clipboard_restore_does_not_pipe_the_background_process_output(self):
        with patch.object(ZEN.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0)
            ZEN.restore_clipboard("saved text")
        run.assert_called_once_with(
            ["xclip", "-selection", "clipboard", "-in"],
            input="saved text", text=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=2.0, check=False,
        )


class MainTests(unittest.TestCase):
    def mock_capture(self, live, pages):
        self.addCleanup(setattr, ZEN, "live_page_state", ZEN.live_page_state)
        self.addCleanup(setattr, ZEN, "active_pages", ZEN.active_pages)
        ZEN.live_page_state = lambda windows: live
        ZEN.active_pages = lambda: pages

    @staticmethod
    def tree(*titles):
        return json.dumps({"type": "workspace", "name": "1", "nodes": [
            {"window": i, "window_properties": {"class": "zen", "title": title}}
            for i, title in enumerate(titles, 1)]})

    @staticmethod
    def tree_with_shared_title():
        return json.dumps({"type": "root", "nodes": [
            {"type": "workspace", "name": workspace,
             "nodes": [WalkTreeTests.con(window, "Zen", "Docs - Zen")]}
            for workspace, window in (("4", 1), ("16", 2))]})

    def test_partial_live_capture_keeps_original_window_order(self):
        self.mock_capture(
            [{"window_id": "2", "workspace": "1", "url": "https://live.test"}],
            [MatchPagesTests.page("https://fallback.test", "First")])
        result = json.loads(self.run_main(self.tree("First", "Second")))
        self.assertEqual([(item["window_id"], item["url"]) for item in result],
                         [("1", "https://fallback.test"), ("2", "https://live.test")])

    def test_unknown_url_retains_its_window_slot(self):
        self.mock_capture([], [MatchPagesTests.page("https://known.test", "Known")])
        result = json.loads(self.run_main(self.tree("Unknown", "Known")))
        self.assertEqual([(item["window_id"], item["url"]) for item in result],
                         [("1", None), ("2", "https://known.test")])

    def test_ambiguous_titles_across_groups_keep_both_workspace_slots(self):
        first = MatchPagesTests.page("https://one.test", "Docs")
        second = MatchPagesTests.page("https://two.test", "Docs")
        for pages in ([first], [first, second]):
            with self.subTest(candidates=len(pages)):
                self.mock_capture([], pages)
                result = json.loads(self.run_main(self.tree_with_shared_title()))
                self.assertEqual([(item["workspace"], item["window_id"], item["url"]) for item in result],
                                 [("4", "1", None), ("16", "2", None)])

    def test_live_same_title_window_does_not_donate_an_unidentified_stale_page(self):
        self.mock_capture(
            [{"window_id": "1", "workspace": "4", "url": "https://live.test"}],
            [MatchPagesTests.page("https://stale.test", "Docs"),
             MatchPagesTests.page("https://second.test", "Docs")])
        result = json.loads(self.run_main(self.tree_with_shared_title()))
        self.assertEqual([item["url"] for item in result], ["https://live.test", None])
        self.assertEqual([(item["capture_status"], item["capture_reason"]) for item in result],
                         [("captured", "live-address-bar"), ("ambiguous", "duplicate-window-title")])

    def test_live_same_title_window_keeps_its_verified_url_without_assigning_other_candidates(self):
        self.mock_capture(
            [{"window_id": "1", "workspace": "4", "url": "https://live.test"}],
            [MatchPagesTests.page("https://second.test", "Docs"),
             MatchPagesTests.page("https://live.test", "Docs")])
        result = json.loads(self.run_main(self.tree_with_shared_title()))
        self.assertEqual([item["url"] for item in result], ["https://live.test", None])

    def run_main(self, stdin_text):
        out, err = io.StringIO(), sys.stdout
        stdin = sys.stdin
        sys.stdin, sys.stdout = io.StringIO(stdin_text), out
        try:
            ZEN.main()
        finally:
            sys.stdin, sys.stdout = stdin, err
        return out.getvalue().strip()

    def test_unreadable_input_prints_an_empty_list(self) -> None:
        self.addCleanup(setattr, ZEN, "live_page_state", ZEN.live_page_state)
        self.assertEqual(self.run_main("not json"), "[]")

    def test_no_browser_windows_skip_clipboard_and_session_store_work(self):
        with patch.object(ZEN, "live_page_state") as live_state, patch.object(ZEN, "active_pages") as pages:
            self.assertEqual(self.run_main(self.tree()), "[]")
        live_state.assert_not_called()
        pages.assert_not_called()

    def test_a_live_url_wins_over_the_session_store(self) -> None:
        real_live, real_pages = ZEN.live_page_state, ZEN.active_pages
        self.addCleanup(setattr, ZEN, "live_page_state", real_live)
        self.addCleanup(setattr, ZEN, "active_pages", real_pages)
        ZEN.live_page_state = lambda windows: [{
            "workspace": "1", "window_id": "1", "title": "Docs", "page_title": "Docs",
            "url": "https://live.test", "profile": "", "session_file": "live-address-bar",
            "session_window_index": 0, "browser": "zen"}]
        ZEN.active_pages = lambda: [
            {"title": "Docs", "title_key": "Docs", "url": "https://stale.test",
             "profile": "/p", "session_file": "/p/s", "session_window_index": 0,
             "browser": "zen"},
            {"title": "Mail", "title_key": "Mail", "url": "https://mail.test",
             "profile": "/p", "session_file": "/p/s", "session_window_index": 1,
             "browser": "zen"}]
        tree = {"type": "workspace", "name": "1", "nodes": [
            {"type": "con", "window": 1,
             "window_properties": {"class": "zen", "title": "Docs"}},
            {"type": "con", "window": 2,
             "window_properties": {"class": "zen", "title": "Mail"}}]}
        result = json.loads(self.run_main(json.dumps(tree)))
        self.assertEqual({m["window_id"]: m["url"] for m in result},
                         {"1": "https://live.test", "2": "https://mail.test"})


def snss(*records):
    """A Chromium session file: header, then uint16 size + command id + payload."""
    import struct
    data = bytearray(b"SNSS" + struct.pack("<i", 3))
    for command, payload in records:
        data += struct.pack("<HB", len(payload) + 1, command) + payload
    return bytes(data)


def pair(command, first, second):
    import struct
    return command, struct.pack("<ii", first, second)


def navigation(tab, index, url, title):
    import struct
    body = struct.pack("<ii", tab, index)
    encoded, text = url.encode(), title.encode("utf-16-le")
    body += struct.pack("<i", len(encoded)) + encoded + b"\0" * (-len(encoded) % 4)
    body += struct.pack("<i", len(title)) + text + b"\0" * (-len(text) % 4) + struct.pack("<i", 0)
    return 6, struct.pack("<I", len(body)) + body


class HeliumSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.sessions = Path(self.directory.name) / "net.imput.helium/Default/Sessions"
        self.sessions.mkdir(parents=True)
        absent = str(Path(self.directory.name) / "absent")  # Never read the real Zen or Firefox profiles.
        patcher = patch.dict(os.environ, HELIUM_PROFILE_ROOTS=str(self.sessions.parent.parent),
                             ZEN_PROFILE_ROOTS=absent)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_each_open_window_gives_its_selected_tab_current_page(self) -> None:
        import struct
        data = snss(
            # Window 1: two tabs, the second selected and back on page 1.
            pair(0, 1, 10), pair(2, 10, 0), navigation(10, 0, "https://a.test/", "A"),
            pair(0, 1, 11), pair(2, 11, 1), navigation(11, 0, "https://b.test/one", "인생 Page"),
            navigation(11, 1, "https://b.test/two", "Two"), pair(7, 11, 0), pair(8, 1, 1),
            # Window 2 is open; window 3 and tab 12 were closed.
            pair(0, 2, 20), pair(2, 20, 0), navigation(20, 0, "https://c.test/", "C"), pair(8, 2, 0),
            pair(0, 3, 30), navigation(30, 0, "https://gone.test/", "Gone"), pair(8, 3, 0),
            (17, struct.pack("<iq", 3, 0)), pair(0, 2, 12), navigation(12, 0, "https://x.test/", "X"),
            (16, struct.pack("<iq", 12, 0)))
        path = self.sessions / "Session_2"
        path.write_bytes(data + b"\x40\x00\x06")  # A record cut off mid-write.
        (self.sessions / "Session_1").write_bytes(snss(pair(0, 9, 90), navigation(90, 0, "https://old.test/", "Old"),
                                                       pair(8, 9, 0)))
        os.utime(self.sessions / "Session_1", (1, 1))
        self.assertEqual(ZEN.helium_session_files(), [path])
        pages = ZEN.pages_from_chromium_session(path)
        self.assertEqual([(page["url"], page["title"], page["browser"]) for page in pages],
                         [("https://b.test/one", "인생 Page", "helium"), ("https://c.test/", "C", "helium")])
        windows = [dict(workspace="4", window_id="7", title="C - Helium", title_key="C", browser="helium")]
        self.assertEqual([match["url"] for match in ZEN.match_pages(windows, ZEN.active_pages())], ["https://c.test/"])

    @staticmethod
    def desktop(*workspaces):
        """An i3 tree with one Helium window per workspace."""
        return json.dumps({"type": "root", "nodes": [
            {"type": "workspace", "name": name, "nodes": [
                {"window": 100 + n, "window_properties": {"class": "Helium", "title": "T - Helium"}}]}
            for n, name in enumerate(workspaces)]})

    def inferable(self, tree, browser="helium"):
        windows = [dict(workspace="11", window_id="100", title="T - Helium", title_key="T", browser=browser)]
        with patch.object(ZEN, "run_command", return_value=tree) as run:
            return ZEN.inferable_browsers(windows), run

    def write_session(self, profile, url):
        sessions = self.sessions.parent.parent / profile / "Sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / "Session_1").write_bytes(snss(pair(0, 1, 10), navigation(10, 0, url, "Old"), pair(8, 1, 0)))

    def test_one_desktop_window_and_one_session_window_allow_inference(self) -> None:
        self.write_session("Default", "https://y.test/")
        self.assertEqual(self.inferable(self.desktop("11"))[0], {"helium"})

    def test_another_groups_window_prevents_inference(self) -> None:
        self.write_session("Default", "https://y.test/")
        self.assertEqual(self.inferable(self.desktop("11", "3"))[0], set())

    def test_a_blank_window_and_an_inactive_profile_prevent_inference(self) -> None:
        self.write_session("Default", "about:blank")
        self.write_session("Profile 2", "https://old.test/")
        self.assertEqual([page["url"] for page in ZEN.active_pages()], ["https://old.test/"])
        self.assertEqual(self.inferable(self.desktop("11"))[0], set())

    def test_an_unreadable_desktop_or_another_browser_prevents_inference(self) -> None:
        self.write_session("Default", "https://y.test/")
        self.assertEqual(self.inferable(None)[0], set())
        inferable, run = self.inferable(self.desktop("11"), browser="zen")
        self.assertEqual(inferable, set())
        run.assert_not_called()

    def test_unreadable_or_foreign_files_give_no_pages(self) -> None:
        (self.sessions / "Session_1").write_bytes(b"not a session")
        self.assertEqual(ZEN.pages_from_chromium_session(self.sessions / "Session_1"), [])
        self.assertEqual(ZEN.pages_from_chromium_session(self.sessions / "missing"), [])


if __name__ == "__main__":
    unittest.main()
