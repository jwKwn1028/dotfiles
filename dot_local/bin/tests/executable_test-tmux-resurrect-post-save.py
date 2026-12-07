#!/usr/bin/env python3
"""tmux-resurrect-post-save rebuilds saved pane lines from a live tmux server."""

import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import json
import tempfile
import time
import uuid
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent.parent
SCRIPT = BIN_DIR / "executable_tmux-resurrect-post-save"
if not SCRIPT.exists():
    SCRIPT = BIN_DIR / "tmux-resurrect-post-save"
PROCESSES = 'btop "fastfetch->ff" hx hpc hpcz micro fancy-cat fancy-cat-open hxp-resume sysmon claude codex agy "yazi->y" "~^ssh [-A-Za-z0-9_.@:=/ ]+$"'
CHAT, THREAD, AGY_CHAT, AGY_SUB = (str(uuid.uuid4()) for _ in range(4))
LIVE, EXEC, OTHER = (str(uuid.uuid4()) for _ in range(3))

if not shutil.which("tmux") or not shutil.which("zsh"):
    print("SKIP: tmux and zsh are required")
    sys.exit(0)

with tempfile.TemporaryDirectory(prefix="resurrect-post-save-") as directory:
    root = Path(directory)
    docs = Path(os.path.realpath(root / "docs"))
    docs.mkdir()
    (docs / "doc.pdf").write_text("")
    socket_path = root / "tmux.sock"
    env = {key: value for key, value in os.environ.items() if key != "TMUX_PANE"}
    env["TMUX"] = f"{socket_path},0,0"
    claude, codex, agy = root / "claude", root / "codex", root / "agy"
    env.update(CLAUDE_CONFIG_DIR=str(claude), CODEX_HOME=str(codex), ANTIGRAVITY_CLI_DIR=str(agy))
    # hxp-sessions comes from the hxp repository; this stand-in lists sessions.tsv.
    (root / "bin").mkdir()
    (root / "bin/hxp-sessions").write_text(f"#!/bin/sh\ncat {shlex.quote(str(root / 'sessions.tsv'))}\n")
    (root / "bin/hxp-sessions").chmod(0o755)
    env["PATH"] = f"{root / 'bin'}:{env['PATH']}"
    source = docs / "it's.typ"
    (claude / "sessions").mkdir(parents=True)
    (claude / "projects/p").mkdir(parents=True)
    (claude / f"projects/p/{CHAT}.jsonl").write_text("")
    (codex / "sessions/2026/01/01").mkdir(parents=True)
    (codex / f"sessions/2026/01/01/rollout-2026-01-01T00-00-00-{THREAD}.jsonl").write_text("")
    # Shared 29-character ID prefixes are ambiguous.
    SHARED = str(uuid.uuid4())[:29]
    for tail in ("aaaaaaa", "bbbbbbb"):
        (codex / f"sessions/2026/01/01/rollout-2026-01-01T00-00-00-{SHARED}{tail}.jsonl").write_text("")
    # Default titles resolve through the state database.
    named, NAMED = Path(os.path.realpath(root / "named")), str(uuid.uuid4())
    named.mkdir()
    with sqlite3.connect(codex / "state_5.sqlite") as db:
        db.execute("create table threads (id text, name text, cwd text, archived int, source text)")
        db.executemany("insert into threads values (?, ?, ?, 0, 'cli')",
                       [(NAMED, "Unique chat", str(named)), (str(uuid.uuid4()), "Twin chat", str(named)),
                        (str(uuid.uuid4()), "Twin chat", str(named))])
    logs = {}
    for thread, kind in ((LIVE, "cli"), (EXEC, "exec"), (OTHER, "cli")):
        logs[thread] = codex / f"sessions/2026/01/01/rollout-2026-01-01T00-00-00-{thread}.jsonl"
        logs[thread].write_text(json.dumps(dict(type="session_meta", payload=dict(id=thread, source=kind))) + "\n")
    (agy / "conversations").mkdir(parents=True)
    for cid, src in ((AGY_CHAT, "USER_EXPLICIT"), (AGY_SUB, "SYSTEM")):
        (agy / f"conversations/{cid}.db").write_text("")
        tdir = agy / "brain" / cid / ".system_generated/logs"
        tdir.mkdir(parents=True)
        (tdir / "transcript.jsonl").write_text(json.dumps(dict(step_index=0, source=src)) + "\n")
    codex_js = root / "bin/codex.js"
    codex_js.write_text("import subprocess, sys, time\np = subprocess.Popen(['python3', '-c', 'import sys,time; f=open(sys.argv[1]); time.sleep(300)', sys.argv[1]])\ntime.sleep(300)\n")

    def tmux(*args):
        return subprocess.run(["tmux", "-S", str(socket_path), *args], env=env,
                              capture_output=True, text=True, check=True).stdout

    def record(window, session):
        shell = tmux("display", "-p", "-t", f"t:{window}", "#{pane_pid}").strip()
        for child in Path(f"/proc/{shell}/task/{shell}/children").read_text().split():
            started = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[19]
            (claude / f"sessions/{child}.json").write_text(json.dumps(
                dict(pid=int(child), sessionId=session, kind="interactive", procStart=started)))

    keys = {
        # A PDF opened from Yazi, with the title Yazi leaves empty.
        "0": f"cd {docs} && ARGV0=yazi zsh -fc 'ARGV0=fancy-cat tail -f doc.pdf; :'",
        "1": "sleep 300",
        # Listed programs under an unlisted one are its own business.
        "2": "ARGV0=node zsh -fc 'tail -f /dev/null; :'",
        "3": "ARGV0=ssh python3 -c 'import time; time.sleep(300)' host 'tmux attach-session -t =work'",
        # Agents resume their chat, whatever their tools run; unknown ones restore nothing.
        "4": "ARGV0=claude zsh -fc 'tail -f /dev/null; :'",
        "5": "ARGV0=claude sleep 301",
        "6": "ARGV0=claude sleep 302",
        "7": "ARGV0=codex sleep 303",
        "8": "ARGV0=codex sleep 304",
        # Viewer awaiting a client.
        "11": f"cd {docs} && sh {root}/fancy-cat-open --wait-for-client doc.pdf",
        # Codex: open session log, then pane title.
        "13": "ARGV0=codex python3 -c 'import sys,time; f=open(sys.argv[1]); time.sleep(300)' " + shlex.quote(str(logs[LIVE])),
        "14": "ARGV0=codex python3 -c 'import sys,time; f=open(sys.argv[1]); time.sleep(300)' " + shlex.quote(str(logs[EXEC])),
        "15": "ARGV0=codex python3 -c 'import sys,time; fs=[open(p) for p in sys.argv[1:]]; time.sleep(300)' " +
              shlex.join([str(logs[LIVE]), str(logs[OTHER])]),
        "16": "ARGV0=codex python3 -c 'import sys,time; f=open(sys.argv[1]); time.sleep(300)' " + shlex.quote(str(logs[LIVE])),
        "17": "ARGV0=codex sleep 305",
        "18": "ARGV0=codex sleep 306",
        "19": f"cd {named} && ARGV0=codex sleep 307",
        "20": f"cd {named} && ARGV0=codex sleep 308",
        # fastfetch overwrites its argv, so it saves as plain fastfetch.
        "21": "ARGV0=fastfetch sleep 309",
        "22": f"ARGV0=node python3 {shlex.quote(str(codex_js))} {shlex.quote(str(logs[LIVE]))}",
        "23": "ARGV0=agy python3 -c 'import sys,time; fs=[open(p) for p in sys.argv[1:]]; time.sleep(300)' " +
              shlex.join([str(agy / f"conversations/{AGY_CHAT}.db"), str(agy / f"conversations/{AGY_SUB}.db")]),
        "24": "ARGV0=agy python3 -c 'import time; time.sleep(300)' -p 'one shot'",
        "25": "ARGV0=agy sleep 311",
    }
    expected = {
        "0": f"fancy-cat-open --wait-for-client -f {docs}/doc.pdf",
        "1": r"printf 'a\nb'",
        "2": "node -fc 'tail -f /dev/null; :'",
        "3": "hpc work",
        "4": f"claude --resume {CHAT}",
        "5": "claude",
        "6": "",
        "7": f"codex resume {THREAD}",
        "8": "",
        "9": "",
        "9/1": "hxp-resume 0 helix " + shlex.quote(str(source)),
        "10": "",
        "10/1": "",
        "11": f"fancy-cat-open --wait-for-client {docs}/doc.pdf",
        "13": f"codex resume {LIVE}",
        "14": "",
        "15": "",
        "16": f"codex resume {LIVE}",
        "17": f"codex resume {THREAD}",
        "18": "",
        "19": f"codex resume {NAMED}",
        "20": "",
        "21": "fastfetch",
        "22": f"codex resume {LIVE}",
        "23": f"agy --resume {AGY_CHAT}",
        "24": "",
        "25": "agy",
        # Editor index changed while hxp-resume waited.
        "12": "",
        "12/1": "",
        "12/2": "hxp-resume 1 helix " + shlex.quote(str(source)),
    }
    try:
        tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "120", "-y", "30", "--", "zsh", "-f")
        tmux("set", "-g", "@resurrect-processes", PROCESSES)
        (root / "fancy-cat-open").write_text("sleep 300\n")
        for window in [*"12345678", "11", "13", "14", "15", "16", "17", "18", "19", "20", "21", "22", "23", "24", "25"]:
            tmux("new-window", "-d", "-t", f"t:{window}", "--", "zsh", "-f")
        for window, command in keys.items():
            tmux("send-keys", "-t", f"t:{window}", command, "Enter")
        tmux("select-pane", "-t", "t:0", "-T", "")
        tmux("select-pane", "-t", "t:7", "-T", THREAD)
        tmux("select-pane", "-t", "t:8", "-T", "")
        tmux("select-pane", "-t", "t:13", "-T", "")
        for window in ("14", "15", "16"):
            tmux("select-pane", "-t", f"t:{window}", "-T", THREAD)
        tmux("select-pane", "-t", "t:17", "-T", f"{THREAD[:29]}... | Chat title")
        tmux("select-pane", "-t", "t:18", "-T", f"{SHARED}... | Chat title")
        tmux("select-pane", "-t", "t:19", "-T", "Unique chat | named")
        tmux("select-pane", "-t", "t:20", "-T", "Twin chat | named")
        tmux("set", "-p", "-t", "t:1", "@resurrect-command", r"printf 'a\nb'")
        # A live hxp session here (9), and one hxp-sessions reports for another server (10).
        sessions = []
        for window, server in (("9", socket_path), ("10", root / "other.sock")):
            tmux("new-window", "-d", "-t", f"t:{window}", "--", "zsh", "-f")
            listen = root / f"viewer-{window}.sock"
            tmux("split-window", "-h", "-d", "-t", f"t:{window}.0", "--", "python3", "-c",
                 "import time; time.sleep(300)", "--listen", str(listen))
            pane = tmux("display", "-p", "-t", f"t:{window}.0", "#{pane_id}").strip()
            sessions.append("\t".join(map(str, (server, pane, "helix", "fancy-cat", listen, source))))
        (root / "sessions.tsv").write_text("\n".join(sessions) + "\n")
        tmux("new-window", "-d", "-t", "t:12", "--", "zsh", "-f")
        editor = tmux("display", "-p", "-t", "t:12.0", "#{pane_id}").strip()
        tmux("split-window", "-h", "-d", "-t", editor, "--", "sleep", "300")
        tmux("set", "-p", "-t", "t:12.1", "@hxp-resume", f"{editor} helix {source}")
        tmux("split-window", "-b", "-d", "-t", editor, "--", "zsh", "-f")

        others = ["window\tt\t0\tzsh\t1\t:*\tlayout\t:\n", "state\tt\t\n"]
        saved = root / "save.txt"
        deadline = time.monotonic() + 10
        while True:
            record("4", CHAT)
            record("5", str(uuid.uuid4()))
            # As resurrect writes them for an empty title: shifted, wrong command.
            panes = [f"pane\tt\t{w}\t{int(w == '0')}\t:\t{p}\t:/x\t1\tzsh\t123\t:npm exec x\n"
                     for w, p in [*((w, "0") for w in keys), ("9", "0"), ("9", "1"), ("10", "0"), ("10", "1"),
                                ("12", "0"), ("12", "1"), ("12", "2")]]
            saved.write_text("".join(panes + others))
            subprocess.run(["python3", str(SCRIPT), str(saved)], env=env, check=True)
            lines = saved.read_text().splitlines(keepends=True)
            fields = {tuple(line.split("\t")[i] for i in (2, 5)): line.rstrip("\n").split("\t")
                      for line in lines if line.startswith("pane\t")}
            got = {"/".join(key).removesuffix("/0"): line[10][1:] for key, line in fields.items()}
            if got == expected or time.monotonic() > deadline:
                break
            time.sleep(0.2)

        assert got == expected, got
        assert lines[-2:] == others, lines[-2:]
        for window, line in fields.items():
            assert len(line) == 11 and all(line), line
        assert fields["0", "0"][6] and fields["0", "0"][7] == f":{docs}", fields["0", "0"]
    finally:
        subprocess.run(["tmux", "-S", str(socket_path), "kill-server"], env=env, capture_output=True)

print("PASS: pane lines rebuilt from live tmux; agents resume their chats; live hxp windows reopen")
