#!/usr/bin/python3
"""Read active browser URLs from session files or the address bar."""

from collections import Counter
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import time
import uuid

try:
    import lz4.block
except ImportError:
    lz4 = None


URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


BROWSER_CLASSES = {"zen": "zen", "helium": "helium"}


def normalize_title(title):
    title = title or ""
    for suffix in (
        " \u2014 Zen Browser",
        " - Zen Browser",
        " \u2014 Zen",
        " - Zen",
        " \u2014 Helium",
        " - Helium",
    ):
        if title.endswith(suffix):
            title = title[: -len(suffix)]
            break
    return " ".join(title.split())


def is_reopenable_url(url):
    return bool(url and URL_RE.match(url) and url != "about:blank")


def decode_mozlz4(path):
    raw = path.read_bytes()
    if raw.startswith(b"mozLz40\0"):
        raw = raw[8:]
        if lz4 is None:
            raise ValueError("python3-lz4 is required for compressed session files")
        raw = lz4.block.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def profile_for_session_file(path):
    if path.parent.name == "sessionstore-backups":
        return path.parent.parent
    return path.parent


def firefox_session_files():
    home = pathlib.Path.home()
    roots = os.environ.get(
        "ZEN_PROFILE_ROOTS",
        os.pathsep.join(
            [
                str(home / ".var/app/app.zen_browser.zen/.zen"),
                str(home / ".zen"),
            ]
        ),
    )
    relpaths = (
        "sessionstore-backups/recovery.jsonlz4",
        "sessionstore.jsonlz4",
        "sessionstore-backups/previous.jsonlz4",
    )
    found = []
    for root_name in roots.split(os.pathsep):
        if not root_name:
            continue
        root = pathlib.Path(root_name).expanduser()
        if not root.is_dir():
            continue
        for profile in root.iterdir():
            if not profile.is_dir():
                continue
            for relpath in relpaths:
                path = profile / relpath
                if path.is_file():
                    try:
                        found.append((path.stat().st_mtime_ns, path))
                    except OSError:
                        pass
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in found]


def zen_session_files():
    home = pathlib.Path.home()
    roots = os.environ.get(
        "ZEN_PROFILE_ROOTS",
        os.pathsep.join(
            [
                str(home / ".var/app/app.zen_browser.zen/.zen"),
                str(home / ".zen"),
            ]
        ),
    )
    found = []
    for root_name in roots.split(os.pathsep):
        if not root_name:
            continue
        root = pathlib.Path(root_name).expanduser()
        if not root.is_dir():
            continue
        for profile in root.iterdir():
            path = profile / "zen-sessions.jsonlz4"
            if path.is_file():
                try:
                    found.append((path.stat().st_mtime_ns, path))
                except OSError:
                    pass
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in found]


def helium_session_files():
    """Each Helium profile's newest session file, newest first."""
    roots = os.environ.get("HELIUM_PROFILE_ROOTS", str(pathlib.Path.home() / ".config/net.imput.helium"))
    found = []
    for root_name in roots.split(os.pathsep):
        root = pathlib.Path(root_name).expanduser() if root_name else None
        if not root or not root.is_dir():
            continue
        for profile in root.iterdir():
            try:
                sessions = list((profile / "Sessions").glob("Session_*"))
                if sessions:
                    newest = max(sessions, key=lambda path: path.stat().st_mtime)
                    found.append((newest.stat().st_mtime, newest))
            except OSError:
                continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in found]


def snss_commands(data):
    """(id, payload) per record: uint16 size, id byte, payload."""
    if data[:4] != b"SNSS":
        return
    at = 8
    while at + 2 <= len(data):
        size = struct.unpack_from("<H", data, at)[0]
        at += 2
        if size == 0 or at + size > len(data):
            return  # Helium may be mid-write.
        yield data[at], data[at + 1:at + size]
        at += size


def snss_navigation(payload):
    """Tab, index, URL and title of an UpdateTabNavigation pickle."""
    tab, index, length = struct.unpack_from("<iii", payload, 4)
    at = 16
    url = payload[at:at + length].decode(errors="replace")
    at += (length + 3) & ~3
    count = struct.unpack_from("<i", payload, at)[0]
    title = payload[at + 4:at + 4 + 2 * count].decode("utf-16-le", errors="replace")
    return tab, index, url, title


def read_chromium_session(path):
    """Tabs, each window's selected tab index, and closed tab and window ids."""
    tabs, windows, closed = {}, {}, set()
    try:
        data = path.read_bytes()
    except OSError:
        return tabs, windows, closed
    for command, payload in snss_commands(data):
        try:
            if command == 0:  # SetTabWindow: window, tab
                window, tab = struct.unpack_from("<ii", payload)
                tabs.setdefault(tab, {})["window"] = window
            elif command == 2:  # SetTabIndexInWindow
                tab, index = struct.unpack_from("<ii", payload)
                tabs.setdefault(tab, {})["index"] = index
            elif command == 6:  # UpdateTabNavigation
                tab, index, url, title = snss_navigation(payload)
                tabs.setdefault(tab, {}).setdefault("navigations", {})[index] = (url, title)
            elif command == 7:  # SetSelectedNavigationIndex
                tab, index = struct.unpack_from("<ii", payload)
                tabs.setdefault(tab, {})["selected"] = index
            elif command == 8:  # SetSelectedTabInIndex
                window, index = struct.unpack_from("<ii", payload)
                windows[window] = index
            elif command in (16, 17):  # TabClosed, WindowClosed
                closed.add((command, struct.unpack_from("<i", payload)[0]))
        except (struct.error, UnicodeError):
            continue
    return tabs, windows, closed


def chromium_window_count(path):
    """Open windows, blank ones included."""
    tabs, windows, closed = read_chromium_session(path)
    ids = set(windows) | {tab["window"] for number, tab in tabs.items() if "window" in tab and (16, number) not in closed}
    return len({window for window in ids if (17, window) not in closed})


def pages_from_chromium_session(path, browser="helium"):
    """Each open window's selected page."""
    tabs, windows, closed = read_chromium_session(path)
    pages = []
    for window_index, (window, selected) in enumerate(windows.items()):
        if (17, window) in closed:
            continue
        own = sorted((tab for number, tab in tabs.items()
                      if tab.get("window") == window and tab.get("navigations") and (16, number) not in closed),
                     key=lambda tab: tab.get("index", 0))
        if not own:
            continue
        tab = next((tab for tab in own if tab.get("index") == selected), own[0])
        navigations = tab["navigations"]
        url, title = navigations.get(tab.get("selected"), navigations[max(navigations)])
        page = page_from_entry(dict(url=url, title=title), path.parent.parent, path, window_index, browser)
        if page:
            pages.append(page)
    return pages


def selected_entry(tab):
    entries = tab.get("entries") or []
    tab_index = tab.get("index") or len(entries)
    try:
        entry_index = int(tab_index) - 1
    except (TypeError, ValueError):
        entry_index = len(entries) - 1
    if entry_index < 0 or entry_index >= len(entries):
        return None
    return entries[entry_index]


def page_from_entry(entry, profile, path, window_index, browser="zen"):
    url = entry.get("url") or ""
    title = entry.get("title") or ""
    if not is_reopenable_url(url):
        return None
    return {
        "title": title,
        "title_key": normalize_title(title),
        "url": url,
        "profile": str(profile),
        "session_file": str(path),
        "session_window_index": window_index,
        "browser": browser,
    }


def pages_from_firefox_session(path):
    profile = profile_for_session_file(path)
    try:
        data = decode_mozlz4(path)
    except Exception:
        return []

    pages = []
    for window_index, window in enumerate(data.get("windows", [])):
        tabs = window.get("tabs") or []
        selected = window.get("selected") or 1
        try:
            selected_index = int(selected) - 1
        except (TypeError, ValueError):
            selected_index = 0
        if selected_index < 0 or selected_index >= len(tabs):
            continue

        entry = selected_entry(tabs[selected_index])
        if not entry:
            continue

        page = page_from_entry(entry, profile, path, window_index)
        if page:
            pages.append(page)
    return pages


def pages_from_zen_session(path):
    profile = path.parent
    try:
        data = decode_mozlz4(path)
    except Exception:
        return []

    pages = []
    for tab_index, tab in enumerate(data.get("tabs") or []):
        entry = selected_entry(tab)
        if not entry:
            continue
        page = page_from_entry(entry, profile, path, tab_index)
        if page:
            pages.append(page)
    return pages


def session_pages_and_mtime(path, reader):
    def stamp():
        try:
            info = path.stat()
        except OSError:
            return None
        return info.st_mtime_ns, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns

    previous = stamp()
    pages = reader(path)
    return pages, previous[0] if previous is not None and previous == stamp() else None


def active_pages():
    pages = []
    loaded_firefox_profiles = set()
    selected_titles = {}

    for path in firefox_session_files():
        profile = profile_for_session_file(path)
        if profile in loaded_firefox_profiles:
            continue
        loaded_firefox_profiles.add(profile)
        selected, mtime = session_pages_and_mtime(path, pages_from_firefox_session)
        pages.extend(selected)
        if mtime is not None and path.name != "previous.jsonlz4":
            for page in selected:
                selected_titles[page["profile"], page["title_key"]] = mtime

    for path in zen_session_files():
        cached, mtime = session_pages_and_mtime(path, pages_from_zen_session)
        for page in cached:
            selected_mtime = selected_titles.get((page["profile"], page["title_key"]))
            # Prefer newer selected tabs over cached tabs with the same title.
            if mtime is None or selected_mtime is None or selected_mtime <= mtime:
                pages.append(page)

    for path in helium_session_files():
        pages.extend(pages_from_chromium_session(path))
    return pages


def walk_i3(node, workspace=None):
    if node.get("type") == "workspace":
        workspace = node.get("name") or workspace

    props = node.get("window_properties") or {}
    window_class = (props.get("class") or "").lower()
    window_role = (props.get("window_role") or "").lower()
    browser = BROWSER_CLASSES.get(window_class)
    if node.get("window") is not None and browser:
        if not window_role or window_role == "browser":
            title = props.get("title") or node.get("name") or ""
            yield {
                "workspace": workspace,
                "window_id": str(node.get("window")),
                "title": title,
                "title_key": normalize_title(title),
                "browser": browser,
            }

    for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
        yield from walk_i3(child, workspace)


def match_pages(windows, pages, live_matches=(), inferable=()):
    """Pair windows with pages by title; `inferable` browsers' lone window takes their lone page."""
    def key(row):
        return row.get("browser", "zen"), row["title_key"]

    live = {row["window_id"]: row for row in live_matches if is_reopenable_url(row.get("url"))}
    window_counts = Counter(key(window) for window in windows)
    by_title = {}
    for page in pages:
        if page["title_key"] and is_reopenable_url(page.get("url")):
            by_title.setdefault(key(page), {}).setdefault(page["url"], page)

    def take(match, page, reason, status="captured"):
        match.update(page_title=page["title"], url=page["url"], profile=page["profile"],
                     session_file=page["session_file"], session_window_index=page["session_window_index"],
                     capture_status=status, capture_reason=reason)

    matches = []
    for window in windows:
        match = dict(window, url=None)
        window_key = key(window)
        candidates = by_title.get(window_key, {})
        if window["window_id"] in live:
            match.update(live[window["window_id"]], capture_status="captured", capture_reason="live-address-bar")
        elif window_counts[window_key] > 1:
            match.update(capture_status="ambiguous", capture_reason="duplicate-window-title")
        elif len(candidates) > 1:
            match.update(capture_status="ambiguous", capture_reason="conflicting-session-urls")
        elif candidates:
            take(match, next(iter(candidates.values())), "session-file")
        else:
            match.update(capture_status="missing", capture_reason="no-matching-session-page")
        matches.append(match)

    # Session titles lag in-page navigation (YouTube).
    for browser in inferable:
        own = [match for match in matches if match.get("browser", "zen") == browser]
        urls = {page["url"]: page for page in pages
                if page.get("browser", "zen") == browser and is_reopenable_url(page.get("url"))}
        if len(own) == 1 and own[0]["capture_reason"] == "no-matching-session-page" and len(urls) == 1:
            # Inferred, so it never replaces a complete capture in browser-recovery.json.
            take(own[0], next(iter(urls.values())), "only-window", status="inferred")
    return matches


def inferable_browsers(windows):
    """Browsers whose one desktop window is the one open window across their session files."""
    if not any(window.get("browser") == "helium" for window in windows):
        return set()  # Only Chromium session files list every window, blank ones included.
    try:
        desktop = [window for window in walk_i3(json.loads(run_command(["i3-msg", "-t", "get_tree"], timeout=2.0)))
                   if window["browser"] == "helium"]
    except (AttributeError, TypeError, ValueError):
        return set()
    session = sum(chromium_window_count(path) for path in helium_session_files())
    return {"helium"} if len(desktop) == 1 and session == 1 else set()


def command_available(name):
    return shutil.which(name) is not None


def run_command(args, input_text=None, timeout=1.5, *, stdout=subprocess.PIPE):
    try:
        completed = subprocess.run(
            args,
            input=input_text,
            text=True,
            stdout=stdout,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout or ""


def clipboard_text():
    return run_command(
        ["xclip", "-selection", "clipboard", "-out", "-target", "UTF8_STRING"],
        timeout=2.0,
    )


def clipboard_unowned(*, clear=False):
    action = "--clear-clipboard" if clear else "--clipboard-unowned"
    return run_command([sys.executable, "-B", __file__, action], timeout=2.0,
                       stdout=subprocess.DEVNULL) is not None


def probe_clipboard_unowned(*, clear=False):
    try:
        from Xlib import X, display, error
    except ImportError:
        return False
    try:
        connection = display.Display()
        try:
            selection = connection.intern_atom("CLIPBOARD", only_if_exists=True)
            if selection == X.NONE:
                return True
            if clear:
                connection.create_resource_object("window", X.NONE).set_selection_owner(selection, X.CurrentTime)
            return connection.get_selection_owner(selection) == X.NONE
        finally:
            connection.close()
    except (OSError, error.DisplayError, error.ConnectionClosedError, error.XError):
        return False


def restore_clipboard(text):
    if text is None:
        return clipboard_unowned(clear=True)
    # The clipboard owner keeps stdout open.
    return run_command(
        ["xclip", "-selection", "clipboard", "-in"],
        input_text=text,
        timeout=2.0,
        stdout=subprocess.DEVNULL,
    ) is not None


def xdotool(*args, timeout=1.5):
    return run_command(["xdotool", *args], timeout=timeout)


def window_active(window_id):
    return (xdotool("getactivewindow") or "").strip() == str(window_id)


def modifiers_released():
    """Wait for keys still held from the save shortcut: held Super turns Ctrl+C into Super+Ctrl+C."""
    # A subprocess bounds X11 calls and keeps python-xlib's stdout warnings out of our JSON.
    return run_command([sys.executable, "-B", __file__, "--modifiers-released"], timeout=3.0,
                       stdout=subprocess.DEVNULL) is not None


def probe_modifiers_released(timeout=2.0):
    try:
        from Xlib import XK, display
    except ImportError:
        return True  # Unchecked, as before this probe.
    try:
        connection = display.Display()
    except Exception:
        return False
    try:
        locks = {XK.XK_Caps_Lock, XK.XK_Num_Lock, XK.XK_Shift_Lock}
        codes = {code for codes in connection.get_modifier_mapping() for code in codes
                 if code and connection.keycode_to_keysym(code, 0) not in locks}
        deadline = time.monotonic() + timeout
        while True:
            keymap = connection.query_keymap()
            if not any(keymap[code // 8] >> (code % 8) & 1 for code in codes):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    except Exception:
        return False
    finally:
        try:
            connection.close()
        except Exception:
            pass


def live_url_for_window(window_id, write_marker):
    if not window_id:
        return None

    if xdotool("windowactivate", "--sync", str(window_id), timeout=2.0) is None:
        return None
    time.sleep(0.08)

    marker = f"i3-resurrect-{uuid.uuid4().hex}"
    if not window_active(window_id) or not write_marker(marker) or clipboard_text() != marker:
        return None
    if not window_active(window_id) or xdotool("key", "--clearmodifiers", "ctrl+l") is None:
        return None
    try:
        time.sleep(0.08)
        if not window_active(window_id) or xdotool("key", "--clearmodifiers", "ctrl+c") is None:
            return None
        time.sleep(0.08)
        if not window_active(window_id):
            return None
        url = (clipboard_text() or "").strip()
        return url if url != marker and is_reopenable_url(url) and window_active(window_id) else None
    finally:
        if window_active(window_id):
            xdotool("key", "--clearmodifiers", "Escape")


def live_page_state(windows):
    if os.environ.get("ZEN_LIVE_URL_CAPTURE", "1") == "0":
        return []
    if not os.environ.get("DISPLAY"):
        return []
    if not command_available("xdotool") or not command_available("xclip"):
        return []
    if not modifiers_released():
        return []

    active_window = (xdotool("getactivewindow") or "").strip()
    saved_clipboard = clipboard_text()
    if not active_window or (saved_clipboard is None and not clipboard_unowned()):
        return []
    matches = []
    clipboard_touched = False

    def write_marker(marker):
        nonlocal clipboard_touched
        clipboard_touched = True
        return restore_clipboard(marker)

    try:
        for window in windows:
            url = live_url_for_window(window.get("window_id"), write_marker)
            if not url:
                continue
            matches.append(
                {
                    "workspace": window["workspace"],
                    "window_id": window["window_id"],
                    "title": window["title"],
                    "page_title": normalize_title(window["title"]),
                    "url": url,
                    "profile": "",
                    "session_file": "live-address-bar",
                    "session_window_index": 0,
                    "browser": window.get("browser", "zen"),
                }
            )
    finally:
        restored = not clipboard_touched or restore_clipboard(saved_clipboard)
        xdotool("windowactivate", "--sync", active_window, timeout=2.0)

    return matches if restored else []


def main():
    try:
        tree = json.load(sys.stdin)
    except Exception:
        print("[]")
        return

    windows = list(walk_i3(tree))
    if not windows:
        print("[]")
        return
    live_matches = live_page_state(windows)
    matches = match_pages(windows, active_pages(), live_matches, inferable_browsers(windows))
    print(json.dumps(matches, ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[1:] in (["--clipboard-unowned"], ["--clear-clipboard"]):
        sys.exit(0 if probe_clipboard_unowned(clear=sys.argv[1] == "--clear-clipboard") else 1)
    if sys.argv[1:] == ["--modifiers-released"]:
        sys.exit(0 if probe_modifiers_released() else 1)
    main()
