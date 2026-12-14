#!/usr/bin/python3

import configparser
import fcntl
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time

from _theme import DEFAULT_THEME, DirWatch, is_peeking, peek_owner_path, read_theme, theme_path


os.environ["LC_ALL"] = "C"
EVENT = re.compile(rb"Event '[^']+' on (?:sink|server) #[0-9]+$")
NORMAL = 65536
STEP = round(NORMAL / 100)


def pactl(*arguments):
    return subprocess.check_output(["pactl", *arguments], text=True,
                                   stderr=subprocess.DEVNULL, timeout=2).strip()


def sink_state():
    name = pactl("get-default-sink")
    sinks = json.loads(pactl("--format=json", "list", "sinks"))
    sink = next(sink for sink in sinks if sink["name"] == name)
    volumes = [channel["value"] for channel in sink["volume"].values()]
    if not volumes or any(type(value) is not int or value < 0 for value in volumes):
        raise ValueError("Invalid sink volume")
    return name, volumes, sink["mute"]


def config_fallback():
    config = configparser.ConfigParser(interpolation=None)
    config.read(Path(__file__).resolve().parent.parent / "config.ini")
    fallback = dict(DEFAULT_THEME)
    for key in ("foreground", "disabled", "selection"):
        if config.has_option("colors", key):
            fallback[key] = config.get("colors", key)
    return fallback


def label(theme):
    disabled = theme["disabled"]
    fg = theme["foreground"]
    try:
        _, volumes, muted = sink_state()
    except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError):
        return f"%{{F{disabled}}}%{{T2}}󰝟 %{{T-}}unavailable%{{F-}}"
    if muted:
        return f"%{{F{disabled}}}%{{T2}}󰝟 %{{T-}}muted%{{F-}}"
    percent = (max(volumes) * 100 + NORMAL // 2) // NORMAL
    return f"%{{F{fg}}}%{{T2}}󰕾 %{{T-}}{percent}%%{{F-}}"


def format_pair(text, theme, peek=False):
    normal = f"%{{B{theme['backdrop']}}} {text} %{{B-}}" if peek else f" {text} "
    sel_bg = theme["peek_selection"] if peek else theme["selection"]
    return normal, f"%{{B{sel_bg}}} {text} %{{B-}}"


def runtime_dir():
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    runtime.mkdir(parents=True, exist_ok=True)
    return runtime


def adjust(direction):
    # Serialize scroll updates to avoid lost steps.
    with (runtime_dir() / "polybar-volume-adjust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        name, volumes, _ = sink_state()
        current = max(volumes)
        if direction > 0 and current >= NORMAL:
            return
        target = max(0, current + direction * STEP)
        if direction > 0:
            target = min(NORMAL, target)
        values = [value * target // current if current else target for value in volumes]
        pactl("set-sink-volume", name, *map(str, values))


def watch(fallback):
    with (runtime_dir() / "polybar-volume.lock").open("a+") as lock:
        deadline = time.monotonic() + 3
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.05)

        def stop(*_):
            raise SystemExit(0)

        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, stop)

        tpath = theme_path()
        watch_targets = [peek_owner_path()]
        if tpath is not None:
            watch_targets.append(tpath)
        twatch = DirWatch(watch_targets)
        previous = None

        def publish(text=None):
            nonlocal previous
            theme = read_theme(tpath, fallback)
            if text is None:
                text = label(theme)
            pair = format_pair(text, theme, peek=is_peeking())
            if pair == previous:
                return
            for module, output in (("pulseaudio", pair[0]), ("pulseaudio-sel", pair[1])):
                try:
                    subprocess.run(["polybar-msg", "action", module, "send", output],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=2, check=False)
                except (OSError, subprocess.SubprocessError):
                    pass
            previous = pair

        extra = [twatch.fd] if twatch.fd >= 0 else []
        try:
            while True:
                process = None
                try:
                    process = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL)
                    stream = process.stdout
                    if stream is None:
                        raise OSError("pactl stdout unavailable")
                    publish()
                    pending = b""
                    ended = False
                    while not ended:
                        readable, _, _ = select.select([stream.fileno(), *extra], [], [])
                        if twatch is not None and twatch.fd in readable and twatch.changed():
                            publish()
                        if stream.fileno() not in readable:
                            continue
                        chunks = []
                        for _ in range(16):
                            chunk = os.read(stream.fileno(), 65536)
                            if not chunk:
                                ended = True
                                break
                            chunks.append(chunk)
                            if not select.select([stream.fileno()], [], [], 0)[0]:
                                break
                        lines = (pending + b"".join(chunks)).split(b"\n")
                        pending = lines.pop()
                        if any(EVENT.fullmatch(line) for line in lines):
                            publish()
                except (OSError, subprocess.SubprocessError):
                    pass
                finally:
                    if process is not None:
                        if process.poll() is None:
                            process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        if process.stdout is not None:
                            process.stdout.close()
                theme = read_theme(tpath, fallback)
                publish(f"%{{F{theme['disabled']}}}%{{T2}}󰝟 %{{T-}}unavailable%{{F-}}")
                time.sleep(1)
        finally:
            if twatch is not None:
                twatch.close()


def main():
    action = sys.argv[1] if len(sys.argv) == 2 else "print" if len(sys.argv) == 1 else ""
    if action not in ("print", "print-sel", "watch", "up", "down"):
        print("usage: volume.py [print|print-sel|watch|up|down]", file=sys.stderr)
        return 2
    fallback = config_fallback()
    if action == "watch":
        watch(fallback)
    elif action in ("print", "print-sel"):
        theme = read_theme(theme_path(), fallback)
        normal, selected = format_pair(label(theme), theme, peek=is_peeking())
        print(selected if action == "print-sel" else normal)
    else:
        try:
            adjust(1 if action == "up" else -1)
        except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
