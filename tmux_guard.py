#!/usr/bin/python3
"""tmux-guard: email after a reboot/tmux loss, and rebuild tmux with its agent sessions.

  tmux-guard recover [--dry-run] [--yes]   rebuild windows, resume Claude/Codex
  tmux-guard status | list | snapshot | test-mail
  tmux-guard install | uninstall           cron entry (runs `tick` every minute)

Standard library only; runs on the system Python 3.9.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import shutil
import smtplib
import socket
import sqlite3
import subprocess
import sys
import time
from email.message import EmailMessage
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("TMUX_GUARD_STATE", HOME / ".local/state/tmux-guard"))
CONFIG = Path(os.environ.get("TMUX_GUARD_CONFIG", HOME / ".config/tmux-guard/config.json"))
SOCKET = os.environ.get("TMUX_GUARD_SOCKET")  # tests use a private tmux server
INSTALLED = HOME / ".local/bin/tmux-guard"
SNAPS = STATE / "snapshots"
CRON_MARK = "# tmux-guard"
KEEP_SNAPSHOTS = 30
SEP = "<|>"

# Cron has a bare environment; without a UTF-8 locale tmux mangles titles.
ENV = dict(os.environ, LC_ALL="en_US.UTF-8")
ENV["PATH"] = ":".join(
    [str(HOME / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", ENV.get("PATH", ""),
     "/usr/bin", "/bin", "/usr/sbin", "/sbin"])

# Flags worth carrying over to a resumed session: name -> takes a value.
KEEP_FLAGS = {
    "claude": {"--dangerously-skip-permissions": False, "--permission-mode": True, "--model": True},
    "codex": {"--dangerously-bypass-approvals-and-sandbox": False, "--yolo": False, "--model": True,
              "-m": True, "--profile": True, "-p": True, "--sandbox": True, "-s": True,
              "--ask-for-approval": True, "-a": True},
}


def run(cmd, **kw):
    env = dict(ENV, **kw.pop("env", {}))
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, env=env, timeout=kw.pop("timeout", 30), **kw)


def tmux(*args, check=False):
    r = run(["tmux", "-u"] + (["-L", SOCKET] if SOCKET else []) + list(args))
    if check and r.returncode:
        raise RuntimeError("tmux %s: %s" % (args[0], r.stderr.strip()))
    return r


def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def save(path, data):
    """Atomic and fsynced, so a crash mid-write cannot destroy the last good copy."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        os.chmod(tmp, 0o600)
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def config():
    return load(CONFIG, {})


def when(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "unknown"


def boot_id():
    return run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]).stdout.strip()


def boot_time():
    m = re.search(r"sec = (\d+)", run(["/usr/sbin/sysctl", "-n", "kern.boottime"]).stdout)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- snapshot

def processes():
    out = run(["/bin/ps", "-axo", "pid=,uid=,tty=,stat=,lstart=,command="],
              env={"LC_ALL": "C", "TZ": "UTC"}).stdout
    procs = []
    for line in out.splitlines():
        p = line.split(None, 9)
        if len(p) == 10 and int(p[1]) == os.getuid():
            procs.append({"pid": int(p[0]), "tty": p[2], "fg": "+" in p[3],
                          "start": " ".join(p[4:9]), "cmd": p[9]})
    return procs


def agent_kind(cmd):
    words = cmd.split()
    name = os.path.basename(words[0]) if words else ""
    if name == "claude":
        return None if {"-p", "--print"} & set(words) else "claude"
    if name == "codex":
        sub = next((w for w in words[1:] if not w.startswith("-")), "")
        return None if sub in ("exec", "e", "app-server", "mcp", "exec-server") else "codex"
    return None


def kept_flags(kind, cmd):
    words, keep, out = cmd.split()[1:], KEEP_FLAGS[kind], []
    for i, w in enumerate(words):
        if w.split("=")[0] in keep and "=" in w:
            out.append(w)
        elif w in keep:
            out.append(w)
            if keep[w] and i + 1 < len(words):
                out.append(words[i + 1])
    return out


def live_claude(procs):
    """pid -> session record, ignoring stale files whose pid was reused."""
    starts = {p["pid"]: p["start"] for p in procs}
    found = {}
    for f in (HOME / ".claude/sessions").glob("*.json"):
        s = load(f, {})
        if s.get("pid") in starts and " ".join(s.get("procStart", "").split()) == starts[s["pid"]]:
            found[s["pid"]] = s
    return found


def codex_threads():
    """Interactive threads, most recent first."""
    dbs = sorted((HOME / ".codex").glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime)
    if not dbs:
        return []
    try:
        con = sqlite3.connect("file:%s?mode=ro" % dbs[-1], uri=True, timeout=5)
        try:
            rows = con.execute(
                "select id, coalesce(name,''), cwd from threads where archived=0 and preview<>'' "
                "and source in ('cli','vscode') and attached_thread_parent_id is null "
                "order by recency_at desc").fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        print("codex thread lookup failed: %s" % e, file=sys.stderr)
        return []
    return [{"id": r[0], "name": r[1], "cwd": r[2]} for r in rows]


def match_codex(panes):
    """Assign a thread to each Codex pane: by title, then resume argument, then recency in cwd."""
    todo = [p for p in panes if p["kind"] == "codex"]
    if not todo:
        return
    threads, used = codex_threads(), set()

    def assign(pane, thread, how):
        pane.update(session_id=thread["id"], name=thread["name"], matched_by=how)
        used.add(thread["id"])

    def by_title(p, t):
        # Codex titles a pane "<thread name> | <project>".
        return t["name"] and t["cwd"] == p["cwd"] and t["name"] in p["title"].split(" | ")[0]

    def by_arg(p, t):
        return t["id"] in p["cmd"]

    def by_cwd(p, t):
        return t["cwd"] == p["cwd"]

    for how, test in (("title", by_title), ("argument", by_arg), ("recency", by_cwd)):
        for p in todo:
            if not p.get("session_id"):
                hit = next((t for t in threads if t["id"] not in used and test(p, t)), None)
                if hit:
                    assign(p, hit, how)


def take_snapshot():
    """Describe the running tmux server, or None if there is none."""
    fields = ["pid", "start_time", "session_name", "window_index", "window_name", "automatic-rename",
              "window_layout", "window_active", "pane_index", "pane_active", "pane_tty",
              "pane_current_path", "pane_start_command", "pane_title"]
    r = tmux("list-panes", "-a", "-F", SEP.join("#{%s}" % f for f in fields))
    if r.returncode or not r.stdout.strip():
        return None
    procs = processes()
    claude = live_claude(procs)
    panes = []
    for line in r.stdout.splitlines():
        v = dict(zip(fields, line.split(SEP, len(fields) - 1)))
        if len(v) != len(fields):
            continue
        pane = {"session": v["session_name"], "window": int(v["window_index"]),
                "window_name": v["window_name"], "auto_name": v["automatic-rename"] == "1",
                "layout": v["window_layout"], "window_active": v["window_active"] == "1",
                "pane": int(v["pane_index"]), "pane_active": v["pane_active"] == "1",
                "cwd": v["pane_current_path"], "title": v["pane_title"], "kind": "shell", "cmd": ""}
        fg = [p for p in procs if p["tty"] == v["pane_tty"].replace("/dev/", "") and p["fg"]]
        agent = next((p for p in fg if agent_kind(p["cmd"])), None)
        if agent:
            kind = agent_kind(agent["cmd"])
            pane.update(kind=kind, cmd=agent["cmd"], flags=kept_flags(kind, agent["cmd"]))
            s = claude.get(agent["pid"])
            if kind == "claude" and s:
                pane.update(session_id=s["sessionId"], name=s.get("name", ""), cwd=s["cwd"])
        elif v["pane_start_command"]:
            try:
                words = shlex.split(v["pane_start_command"])
            except ValueError:
                words = [v["pane_start_command"]]
            pane.update(kind="command", cmd=words[0] if len(words) == 1 else " ".join(map(shlex.quote, words)))
        else:
            busy = [p for p in fg if not re.match(r"-?(\S*/)?(zsh|bash|sh|fish)\b", p["cmd"])]
            if busy:
                pane.update(kind="command", cmd=busy[0]["cmd"])
        panes.append(pane)
    match_codex(panes)
    first = r.stdout.splitlines()[0].split(SEP)
    return {"key": "%s-%s" % (first[1], first[0]), "boot": boot_id(), "time": time.time(), "panes": panes}


def store(snap):
    save(SNAPS / (snap["key"] + ".json"), snap)
    for old in snapshots()[KEEP_SNAPSHOTS:]:
        (SNAPS / (old["key"] + ".json")).unlink()


def snapshots():
    found = [load(f, None) for f in SNAPS.glob("*.json")] if SNAPS.is_dir() else []
    return sorted((s for s in found if s), key=lambda s: -s["time"])


def agents(snap):
    return [p for p in (snap or {}).get("panes", []) if p["kind"] in ("claude", "codex")]


def describe(snap):
    lines = []
    for p in snap["panes"]:
        what = p["kind"]
        if what in ("claude", "codex"):
            what += " '%s' %s" % (p.get("name") or "?", p.get("session_id") or "(session unknown)")
            if p.get("matched_by") == "recency":
                what += " [guess: latest thread in this folder]"
        elif what == "command":
            what += " " + p["cmd"][:110]
        lines.append("  %s:%d.%d  %s\n      %s" % (p["session"], p["window"], p["pane"], what, p["cwd"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- monitor

def send_mail(subject, body):
    c = config()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, c.get("from") or c["to"], c["to"]
    msg.set_content(body)
    with smtplib.SMTP(c["smtp_host"], int(c.get("smtp_port", 25)), timeout=20) as s:
        s.ehlo()
        if s.has_extn("starttls"):
            import ssl
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
        elif c.get("smtp_user"):
            raise RuntimeError("server offers no STARTTLS; refusing to send a password")
        if c.get("smtp_user"):
            s.login(c["smtp_user"], Path(c["smtp_password_file"]).expanduser().read_text().strip())
        s.send_message(msg)


def event_mail(kind, state, snap):
    host = socket.gethostname()
    if kind == "reboot":
        subject = "[tmux-guard] %s rebooted and is back" % host
        head = ("%s restarted.\n\nLast sign of life: %s\nBooted again:      %s\n\n"
                "This is sent for every restart: telling a crash or power cut from a planned\n"
                "reboot or macOS update needs admin rights.\n"
                % (host, when(state.get("last_tick")), when(boot_time())))
    else:
        subject = "[tmux-guard] tmux server on %s is gone" % host
        head = ("The tmux server disappeared without a reboot (crashed, killed or closed).\n\n"
                "Last seen: %s\n" % when(snap["time"] if snap else 0))
    if snap:
        head += "\nLost panes (snapshot of %s):\n%s\n" % (when(snap["time"]), describe(snap))
        head += "\nTo restore: ssh in and run\n\n    tmux-guard recover\n"
    else:
        head += "\nNo tmux snapshot was available.\n"
    return {"subject": subject, "body": head}


def tick():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        state = load(STATE / "state.json", {})
        boot, snap = boot_id(), take_snapshot()
        previous = load(SNAPS / ((state.get("server") or "none") + ".json"), None)
        pending = state.setdefault("pending", [])
        if state.get("boot") and state["boot"] != boot:
            pending.append(event_mail("reboot", state, previous))
        elif agents(previous) and (not snap or snap["key"] != previous["key"]):
            pending.append(event_mail("tmux", state, previous))
        if snap:
            store(snap)
        state.update(boot=boot, last_tick=time.time(), server=snap["key"] if snap else None)
        # Saved before sending, so mail queued while the network is down is retried.
        save(STATE / "state.json", state)
        while pending:
            try:
                send_mail(**pending[0])
            except Exception as e:
                state["mail_error"] = "%s: %s" % (when(time.time()), e)
                break
            pending.pop(0)
            state.pop("mail_error", None)
            state["last_mail"] = time.time()
            save(STATE / "state.json", state)
        save(STATE / "state.json", state)


# ---------------------------------------------------------------- recover

def resume_command(p):
    c = config()
    if p["kind"] == "claude":
        cmd = [c.get("claude_cmd", "claude")] + p.get("flags", []) + ["--resume"]
        if p.get("session_id"):
            cmd.append(p["session_id"])
        cmd.append("--remote-control")
        if p.get("name"):
            cmd.append(p["name"])
    else:
        cmd = [c.get("codex_cmd", "codex"), "resume"] + p.get("flags", [])
        if p.get("session_id"):
            cmd.append(p["session_id"])
    return " ".join(shlex.quote(w) for w in cmd)


def ensure_codex_remote():
    """Codex remote control lives in its shared daemon, not in each TUI."""
    exe = config().get("codex_cmd", "codex")
    if any(re.search(r"\bcodex\b.*\bapp-server\b.*--listen unix", p["cmd"]) for p in processes()):
        if not load(HOME / ".codex/app-server-daemon/settings.json", {}).get("remoteControlEnabled"):
            print("Codex daemon is running with remote control off. Enable it with:\n"
                  "    codex app-server daemon enable-remote-control")
        return
    r = run([exe, "remote-control", "start"], timeout=90)
    print("Codex remote control: %s" % ("started" if r.returncode == 0 else
                                        "FAILED: " + (r.stderr or r.stdout).strip()))


def recover(args):
    current = take_snapshot()
    choices = [s for s in snapshots() if not current or s["key"] != current["key"]]
    if args.snapshot:
        choices = [s for s in snapshots() if s["key"] == args.snapshot]
    if not choices:
        sys.exit("No snapshot of an earlier tmux server to restore.")
    snap = choices[0]
    state = load(STATE / "restored.json", {})
    print("Snapshot %s, taken %s:\n%s\n" % (snap["key"], when(snap["time"]), describe(snap)))
    if snap["key"] in state and not (args.force or args.dry_run):
        sys.exit("Already restored at %s. Use --force to do it again." % when(state[snap["key"]]))

    live = {s["sessionId"] for s in live_claude(processes()).values()}
    live |= {p.get("session_id") for p in agents(current)}
    names = {}
    taken = {p["session"] for p in current["panes"]} if current else set()
    for p in snap["panes"]:
        if p["session"] not in names:
            new, n = p["session"], 1
            while new in taken:
                new, n = "%s-restored%s" % (p["session"], n if n > 1 else ""), n + 1
            names[p["session"]] = new
            taken.add(new)

    if args.dry_run:
        for p in snap["panes"]:
            where = "%s:%d.%d" % (names[p["session"]], p["window"], p["pane"])
            if p["kind"] in ("claude", "codex"):
                print(where, "SKIP, already running" if p.get("session_id") in live else "run  " + resume_command(p))
            elif p["kind"] == "command":
                print(where, "type (not run)  " + p["cmd"])
            else:
                print(where, "shell")
        return
    if not args.yes and input("Restore these? [y/N] ").strip().lower() not in ("y", "yes"):
        sys.exit("Nothing changed.")

    if any(p["kind"] == "codex" for p in snap["panes"]):
        ensure_codex_remote()

    windows = {}
    for p in snap["panes"]:
        windows.setdefault((p["session"], p["window"]), []).append(p)
    made, jobs, active = set(), [], []
    for (sess, index), panes in windows.items():
        name = names[sess]
        target = None
        for p in panes:
            cwd = p["cwd"] if os.path.isdir(p["cwd"]) else str(HOME)
            fmt = ["-P", "-F", "#{window_id} #{pane_id}"]
            if target:
                r = tmux("split-window", "-d", "-t", pane_id, "-c", cwd, *fmt, check=True)
                tmux("select-layout", "-t", target, "tiled")  # keep room for further splits
            elif name in made:
                r = tmux("new-window", "-d", "-t", "=%s:%d" % (name, index), "-c", cwd, *fmt, check=True)
            else:
                r = tmux("new-session", "-d", "-s", name, "-x", "160", "-y", "45", "-c", cwd, *fmt, check=True)
                made.add(name)
                tmux("move-window", "-s", r.stdout.split()[0], "-t", "=%s:%d" % (name, index))
            target, pane_id = r.stdout.split()
            jobs.append((p, pane_id))
            if p["pane_active"]:
                active.append(("select-pane", pane_id))
        if len(panes) > 1:
            tmux("select-layout", "-t", target, panes[0]["layout"])
        if not panes[0]["auto_name"]:
            tmux("rename-window", "-t", target, panes[0]["window_name"])
        if panes[0]["window_active"]:
            active.append(("select-window", target))
    for verb, target in active:
        tmux(verb, "-t", target)

    time.sleep(2)  # let the shells reach a prompt
    for p, pane_id in jobs:
        if p["kind"] in ("claude", "codex"):
            if p.get("session_id") in live:
                print("skipped %s: already running elsewhere" % (p.get("name") or p["session_id"]))
                continue
            tmux("send-keys", "-t", pane_id, "-l", resume_command(p), check=True)
            tmux("send-keys", "-t", pane_id, "Enter", check=True)
        elif p["kind"] == "command" and "\n" not in p["cmd"]:
            tmux("send-keys", "-t", pane_id, "-l", p["cmd"], check=True)
    state[snap["key"]] = time.time()
    save(STATE / "restored.json", state)
    print("Restored tmux sessions: %s" % ", ".join(sorted(made)))
    print("Attach with: tmux attach -t %s" % shlex.quote("=" + sorted(made)[0]))
    if any(p["kind"] == "command" for p in snap["panes"]):
        print("Other commands were typed at their prompts but not started; press Enter to run them.")


# ---------------------------------------------------------------- setup

def crontab_lines():
    r = run(["/usr/bin/crontab", "-l"])
    if r.returncode and "no crontab" not in r.stderr:
        sys.exit("cannot read crontab: " + r.stderr.strip())
    return [l for l in r.stdout.splitlines() if CRON_MARK not in l]


def set_crontab(lines):
    r = run(["/usr/bin/crontab", "-"], input="\n".join(lines) + "\n")
    if r.returncode:
        sys.exit("cannot write crontab: " + r.stderr.strip())


def install():
    INSTALLED.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve()
    if source != INSTALLED:
        shutil.copyfile(source, INSTALLED)
        INSTALLED.chmod(0o755)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    set_crontab(crontab_lines() + ["* * * * * /usr/bin/python3 %s tick >>%s 2>&1 %s"
                                   % (INSTALLED, STATE / "cron.log", CRON_MARK)])
    print("Installed %s and its cron entry." % INSTALLED)


def uninstall():
    set_crontab(crontab_lines())
    print("Cron entry removed. Left in place: %s, %s, %s" % (INSTALLED, CONFIG, STATE))


def status():
    s = load(STATE / "state.json", {})
    age = time.time() - s.get("last_tick", 0)
    print("last check:   %s%s" % (when(s.get("last_tick")), "" if age < 180 else "  <-- STALE, cron is not running"))
    print("last mail:    %s" % when(s.get("last_mail")))
    print("mail queue:   %d%s" % (len(s.get("pending", [])), "  " + s["mail_error"] if s.get("mail_error") else ""))
    snap = take_snapshot()
    print("tmux now:\n" + describe(snap) if snap else "tmux now: not running")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    for name in ("tick", "status", "list", "snapshot", "test-mail", "install", "uninstall"):
        sub.add_parser(name)
    r = sub.add_parser("recover")
    r.add_argument("--dry-run", action="store_true", help="show what would be done")
    r.add_argument("--yes", action="store_true", help="do not ask")
    r.add_argument("--force", action="store_true", help="restore a snapshot a second time")
    r.add_argument("--snapshot", help="key from `tmux-guard list`")
    a = ap.parse_args()
    if a.action == "recover":
        recover(a)
    elif a.action == "list":
        for s in snapshots():
            print("%s  %s  %d panes, %d agents" % (s["key"], when(s["time"]), len(s["panes"]), len(agents(s))))
    elif a.action == "snapshot":
        snap = take_snapshot()
        if not snap:
            sys.exit("tmux is not running")
        store(snap)
        print(describe(snap))
    elif a.action == "test-mail":
        send_mail("[tmux-guard] test from %s" % socket.gethostname(), "Mail from tmux-guard works.\n")
        print("Accepted by the mail server.")
    else:
        {"tick": tick, "status": status, "install": install, "uninstall": uninstall}[a.action]()


if __name__ == "__main__":
    main()
