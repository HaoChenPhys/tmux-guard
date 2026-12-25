#!/usr/bin/python3
"""tmux-guard: email after a reboot/tmux loss, and bring back the Claude/Codex sessions in tmux.

  tmux-guard recover [--dry-run] [--yes]   rebuild the windows that held sessions, resume them
  tmux-guard status | list | snapshot | test-mail
  tmux-guard install | uninstall           cron entry (runs `tick` every minute)
  tmux-guard enable-auto                   recover by itself after a reboot, through local ssh

Automatic recovery goes through ssh because macOS denies cron jobs access to ~/Desktop.
Config: ~/.config/tmux-guard/config.json with "to", "smtp_host" and optionally "from",
"smtp_port", "smtp_user", "smtp_password_file", "auto_recover": false.
Standard library only; runs on the system Python 3.9.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import pwd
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
from email.utils import formatdate, make_msgid
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("TMUX_GUARD_STATE", HOME / ".local/state/tmux-guard"))
CONFIG = Path(os.environ.get("TMUX_GUARD_CONFIG", HOME / ".config/tmux-guard/config.json"))
SOCKET = os.environ.get("TMUX_GUARD_SOCKET")  # tests use a private tmux server
INSTALLED = HOME / ".local/bin/tmux-guard"
SNAPS = STATE / "snapshots"
CRON_MARK = "# tmux-guard"
KEEP_SNAPSHOTS = 30
SEP = "<|guard|>"
KEY_MARK = "tmux-guard-recover"
LOST_GRACE = 600      # agents that vanished this many seconds before the end count as lost, not closed
AUTO_TRIES = 30       # one per minute, while ssh is not reachable yet
SHELLS = ("zsh", "bash", "sh", "fish", "ksh", "dash", "tcsh", "login")

# Cron has a bare environment; without a UTF-8 locale tmux mangles titles.
ENV = dict(os.environ, LC_ALL="en_US.UTF-8")
ENV["PATH"] = ":".join(
    [str(HOME / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", ENV.get("PATH", ""),
     "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
# What restored panes inherit: the caller's own environment, not our locale override.
PANE_ENV = dict(os.environ, PATH=ENV["PATH"])
if not (PANE_ENV.get("LC_ALL") or PANE_ENV.get("LANG")):
    PANE_ENV["LANG"] = "en_US.UTF-8"

# Flags worth carrying over to a resumed session: name -> takes a value.
KEEP_FLAGS = {
    "claude": {"--dangerously-skip-permissions": False, "--permission-mode": True, "--model": True},
    "codex": {"--dangerously-bypass-approvals-and-sandbox": False, "--yolo": False, "--model": True,
              "-m": True, "--profile": True, "-p": True, "--sandbox": True, "-s": True,
              "--ask-for-approval": True, "-a": True},
}


CODEX_VALUE_FLAGS = {"-c", "--config", "-m", "--model", "-p", "--profile", "-s", "--sandbox", "-a",
                     "--ask-for-approval", "-C", "--cd", "-i", "--image", "--add-dir", "--enable",
                     "--disable", "--remote", "--remote-auth-token-env"}
CLAUDE_SUBCOMMANDS = {"mcp", "remote-control", "update", "upgrade", "doctor", "install", "plugin", "plugins",
                      "setup-token", "auth", "agents", "ultrareview", "daemon"}


def run(cmd, **kw):
    env = kw.pop("base_env", None) or dict(ENV, **kw.pop("env", {}))
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace", env=env, timeout=kw.pop("timeout", 30), **kw)


def tmux(*args, check=False, **kw):
    r = run(["tmux", "-u"] + (["-L", SOCKET] if SOCKET else []) + list(args), **kw)
    if check and r.returncode:
        raise RuntimeError("tmux %s: %s" % (args[0], r.stderr.strip()))
    return r


def load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save(path, data):
    """Atomic and fsynced, so a crash mid-write cannot destroy the last good copy."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        os.chmod(tmp, 0o600)
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.flush()
        try:
            fcntl.fcntl(f.fileno(), fcntl.F_FULLFSYNC)  # plain fsync may stay in the drive cache
        except (AttributeError, OSError):
            os.fsync(f.fileno())
    os.replace(tmp, path)


def config():
    return load(CONFIG, {})


def when(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "unknown"


def boot_id():
    value = run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]).stdout.strip()
    if not value:
        raise RuntimeError("cannot read the boot id")
    return value


def boot_time():
    m = re.search(r"sec = (\d+)", run(["/usr/sbin/sysctl", "-n", "kern.boottime"]).stdout)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- snapshot

def processes():
    out = run(["/bin/ps", "-axo", "pid=,uid=,tty=,stat=,lstart=,command="],
              env={"LC_ALL": "", "LC_CTYPE": "en_US.UTF-8", "LC_TIME": "C", "TZ": "UTC"}).stdout
    procs = []
    for line in out.splitlines():
        p = line.split(None, 9)
        if len(p) == 10 and int(p[1]) == os.getuid():
            procs.append({"pid": int(p[0]), "tty": p[2], "fg": "+" in p[3],
                          "start": " ".join(p[4:9]), "cmd": p[9]})
    return procs


def agent_kind(cmd):
    """'claude' or 'codex' for an interactive session, else None."""
    words = cmd.split()
    name = os.path.basename(words[0]) if words else ""
    if name == "claude":
        batch = {"-p", "--print"} & set(words) or words[1:2] and words[1] in CLAUDE_SUBCOMMANDS
        return None if batch else "claude"
    if name == "codex":
        sub, skip = "", False
        for w in words[1:]:
            if skip:
                skip = False
            elif w.startswith("-"):
                skip = w in CODEX_VALUE_FLAGS
            else:
                sub = w
                break
        return None if sub in ("exec", "e", "review", "app-server", "mcp", "exec-server", "remote-control",
                               "login", "update", "doctor", "app", "sandbox") else "codex"
    return None


def epoch(lstart):
    try:
        t = dt.datetime.strptime(lstart, "%a %b %d %H:%M:%S %Y")
        return t.replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return float("inf")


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
        if s.get("pid") in starts and s.get("sessionId") \
                and " ".join(s.get("procStart", "").split()) == starts[s["pid"]]:
            found[s["pid"]] = s
    return found


def codex_threads():
    """Interactive threads, most recent first; None if the database cannot be read."""
    dbs = sorted((HOME / ".codex").glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime)
    if not dbs:
        return []
    # A WAL database that nobody has open has no -wal file, and then a plain read-only open fails.
    idle = not Path(str(dbs[-1]) + "-wal").exists()
    try:
        con = sqlite3.connect("file:%s?mode=ro%s" % (dbs[-1], "&immutable=1" if idle else ""),
                              uri=True, timeout=5)
        try:
            rows = con.execute(
                "select id, coalesce(name,''), cwd, recency_at from threads where archived=0 and preview<>'' "
                "and source in ('cli','vscode') and attached_thread_parent_id is null "
                "order by recency_at desc").fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        print("%s codex thread lookup failed: %s" % (when(time.time()), e), file=sys.stderr)
        return None
    return [{"id": r[0], "name": r[1], "cwd": r[2], "used": r[3]} for r in rows]


def match_codex(panes, previous):
    """Assign a thread to each Codex pane, best evidence first. No match is better than a wrong one."""
    todo = [p for p in panes if p["kind"] == "codex"]
    if not todo:
        return
    threads = codex_threads()
    if threads is None:
        # Keep what the last snapshot knew rather than overwriting it with nothing.
        same = ("session", "window", "pane", "kind", "started")
        for p in todo:
            old = next((o for o in previous if all(o.get(k) == p[k] for k in same)), {})
            p.update({k: old[k] for k in ("session_id", "name", "matched_by") if k in old})
        return

    pairs = []
    for i, p in enumerate(todo):
        # Codex titles a pane "<thread name> | <project>", sometimes with a status mark in front.
        title = p["title"].split(" | ")[0].strip()
        for t in threads:
            here = t["cwd"] == p["cwd"]
            if here and t["name"] and title == t["name"]:
                rank, how = (0, 0), "title"
            elif here and t["name"] and title.endswith(" " + t["name"]):
                rank, how = (1, -len(t["name"])), "title"
            elif t["id"] in p["cmd"]:
                rank, how = (2, 0), "argument"
            elif here and t["used"] >= p["started"]:
                rank, how = (3, 0), "recency"
            else:
                continue
            pairs.append((rank, -t["used"], i, t["id"], t, how))
    used = set()
    for _, _, i, tid, t, how in sorted(pairs, key=lambda x: x[:4]):
        if tid not in used and not todo[i].get("session_id"):
            todo[i].update(session_id=tid, name=t["name"], matched_by=how)
            used.add(tid)


def take_snapshot():
    """Describe the running tmux server, or None if there is none."""
    fields = ["pid", "start_time", "window_id", "session_name", "window_index", "window_name", "automatic-rename",
              "window_layout", "window_active", "pane_index", "pane_active", "pane_tty",
              "pane_current_path", "pane_start_command", "pane_title"]
    r = tmux("list-panes", "-a", "-F", SEP.join("#{%s}" % f for f in fields))
    if r.returncode:
        if re.search(r"no server running|error connecting|no such file", r.stderr, re.I):
            return None
        raise RuntimeError("tmux list-panes: " + r.stderr.strip())
    if not r.stdout.strip():
        return None
    procs = processes()
    claude = live_claude(procs)
    panes, owner = [], {}
    for line in r.stdout.splitlines():
        v = dict(zip(fields, line.split(SEP, len(fields) - 1)))
        # Grouped sessions list a shared window once per session; keep it once.
        if len(v) != len(fields) or owner.setdefault(v["window_id"], v["session_name"]) != v["session_name"]:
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
            pane.update(kind=kind, cmd=agent["cmd"], flags=kept_flags(kind, agent["cmd"]),
                        started=epoch(agent["start"]))
            s = claude.get(agent["pid"])
            if kind == "claude" and s:
                pane.update(session_id=s["sessionId"], name=s.get("name", ""), cwd=s.get("cwd") or pane["cwd"])
        else:
            busy = [os.path.basename(p["cmd"].split()[0]) for p in fg]
            busy = [b for b in busy if b.lstrip("-") not in SHELLS]
            if busy:
                pane.update(kind="other", program=busy[0])  # the name only: arguments may hold secrets
        panes.append(pane)
    first = r.stdout.splitlines()[0].split(SEP)
    key = "%s-%s" % (first[1], first[0])
    old = load(SNAPS / (key + ".json"), {})
    match_codex(panes, old.get("panes", []))
    for p in panes:
        p.pop("cmd", None)  # may contain a prompt; no longer needed
    now = time.time()
    return {"key": key, "boot": boot_id(), "time": now, "panes": panes, "lost": just_lost(old, panes, now)}


def just_lost(old, panes, now):
    """Agents that vanished recently: in a crash they can die minutes before tmux does."""
    present = {p.get("session_id") for p in panes}
    gone = [dict(p, lost_at=old["time"]) for p in agents(old)] + old.get("lost", [])
    out = {}
    for p in gone:
        sid = p.get("session_id")
        if sid and sid not in present and now - p["lost_at"] < LOST_GRACE:
            out.setdefault(sid, p)
    return list(out.values())


def recoverable(snap):
    """Panes of every window that held an agent, with recently lost agents put back."""
    slots = {(p["session"], p["window"], p["pane"]): p for p in snap["panes"]}
    for p in snap.get("lost", []):
        at = (p["session"], p["window"], p["pane"])
        if slots.get(at, {}).get("kind") not in ("claude", "codex"):  # else reused for a newer session
            slots[at] = p
    keep = {at[:2] for at, p in slots.items() if p["kind"] in ("claude", "codex")}
    return [slots[at] for at in sorted(slots) if at[:2] in keep]


def store(snap):
    save(SNAPS / (snap["key"] + ".json"), snap)
    for old in snapshots()[KEEP_SNAPSHOTS:]:
        (SNAPS / (old["key"] + ".json")).unlink()


def snapshots():
    found = [load(f, None) for f in SNAPS.glob("*.json")] if SNAPS.is_dir() else []
    return sorted((s for s in found if s), key=lambda s: -s["time"])


def agents(snap):
    return [p for p in (snap or {}).get("panes", []) if p["kind"] in ("claude", "codex")]


def where(p):
    return "%s:%d.%d" % (p["session"], p["window"], p["pane"])


def describe(snap, ids=True):
    lines = []
    panes = recoverable(snap)
    for p in panes:
        if p["kind"] in ("claude", "codex"):
            text = "  %s '%s'  (%s, window %s)" % (p["kind"], p.get("name") or "unnamed", p["cwd"], where(p))
            if not p.get("session_id"):
                text += "  [session not identified: opens the picker]"
            elif p.get("matched_by") == "recency":
                text += "  [guess: latest thread in this folder]"
            lines.append(text + ("\n      " + p["session_id"] if ids and p.get("session_id") else ""))
    kept = {where(p) for p in panes}
    rest = ["%s '%s' %s" % (where(p), p["window_name"], p.get("program", "shell"))
            for p in snap["panes"] if where(p) not in kept]
    if rest:
        lines.append("  Not restored (no session in them): " + "; ".join(rest))
    return "\n".join(lines) or "  (no panes)"


# ---------------------------------------------------------------- monitor

def send_mail(subject, body):
    c = config()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, c.get("from") or c["to"], c["to"]
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain=socket.gethostname())
    msg.set_content(body, cte="quoted-printable")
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


def event_mail(kind, last_seen, snap, auto=False):
    host = socket.gethostname()
    if kind == "reboot":
        subject = "[tmux-guard] %s rebooted and is back" % host
        head = ("%s restarted.\n\nLast sign of life: %s\nBooted again:      %s\n\n"
                "This is sent for every restart: telling a crash or power cut from a planned\n"
                "reboot or macOS update needs admin rights.\n" % (host, when(last_seen), when(boot_time())))
    else:
        subject = "[tmux-guard] tmux server on %s is gone" % host
        head = ("The tmux server disappeared without a reboot (crashed, killed or closed).\n\n"
                "Last seen: %s\n" % when(snap["time"]))
    if not snap:
        return {"subject": subject, "body": head + "\ntmux was not running.\n"}
    head += "\nWhat was open (%s):\n%s\n" % (when(snap["time"]), describe(snap, ids=False))
    if recoverable(snap):
        command = "    ~/.local/bin/tmux-guard recover --snapshot %s\n" % snap["key"]
        head += ("\nRecovery starts by itself; a second mail reports the result. If none comes, ssh in and run\n\n"
                 if auto else "\nTo restore, ssh in and run\n\n") + command
    return {"subject": subject, "body": head}


def auto_enabled():
    return config().get("auto_recover", True) and (CONFIG.parent / "recover_key").exists()


def try_auto(state):
    """Run the restricted ssh command. Returns a mail once there is a final result."""
    auto, conf = state["auto"], CONFIG.parent
    auto["tries"] += 1
    try:
        r = run(["/usr/bin/ssh", "-T", "-F", "/dev/null", "-i", str(conf / "recover_key"), "-o", "IdentitiesOnly=yes",
                 "-o", "IdentityAgent=none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                 "-o", "UserKnownHostsFile=%s" % (conf / "known_hosts"), "-o", "ConnectTimeout=15",
                 "%s@127.0.0.1" % pwd.getpwuid(os.getuid()).pw_name], timeout=480)
        code, out = r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        code, out = 1, "Recovery did not finish within 8 minutes; it may be partly done."
    if code == 255 and auto["tries"] < AUTO_TRIES:
        return None  # ssh not up yet
    key = state.pop("auto")["key"]
    word = "finished" if code == 0 else "needs attention"
    return {"subject": "[tmux-guard] recovery on %s %s" % (socket.gethostname(), word),
            "body": out + ("" if code == 0 else "\n\nTo look at it by hand, ssh in and run\n\n"
                           "    ~/.local/bin/tmux-guard recover --snapshot %s --dry-run\n" % key) + "\n"}


def flush_mail(state):
    waiting, state["pending"] = state["pending"][-20:], []
    for mail in waiting:  # one rejected mail must not block the others
        try:
            send_mail(**mail)
            state["last_mail"] = time.time()
            state.pop("mail_error", None)
        except Exception as e:
            state["mail_error"] = "%s: %s" % (when(time.time()), e)
            state["pending"].append(mail)


def check(state):
    """Compare this minute with the last one; queue mails and recovery."""
    boot, snap = boot_id(), take_snapshot()
    known = snapshots()
    if state.get("boot"):
        previous = load(SNAPS / ((state.get("server") or "none") + ".json"), None)
        old_boot = state["boot"]
    else:  # first run, or the state file did not survive
        previous = known[0] if known else None
        old_boot = previous["boot"] if previous else boot
    lost = None
    if old_boot != boot:
        lost = previous
        auto = bool(previous and recoverable(previous) and auto_enabled())
        last_seen = state.get("last_tick") or (previous or {}).get("time")
        state["pending"].append(event_mail("reboot", last_seen, previous, auto))
        if auto:
            state["auto"] = {"key": previous["key"], "tries": 0}
    elif previous and recoverable(previous) and (not snap or snap["key"] != previous["key"]):
        state["misses"] = state.get("misses", 0) + 1
        if not snap and state["misses"] < 2:
            return  # may be a hiccup, or the first seconds of a shutdown: look again
        lost = previous
        state["pending"].append(event_mail("tmux", None, previous))
    if lost and recoverable(lost):
        state["lost"] = lost["key"]
    if snap:
        store(snap)
    state.update(boot=boot, misses=0, server=snap["key"] if snap else None)


def tick():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = STATE / "cron.log"
    if log.exists() and log.stat().st_size > 1000000:
        os.truncate(log, 0)
    with open(STATE / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        state = load(STATE / "state.json", {})
        state.setdefault("pending", [])
        try:
            check(state)
            state["failures"] = 0
        except Exception as e:
            state["failures"] = state.get("failures", 0) + 1
            print("%s check failed: %r" % (when(time.time()), e), file=sys.stderr)
            if state["failures"] == 5:
                state["pending"].append({"subject": "[tmux-guard] monitor on %s is failing" % socket.gethostname(),
                                         "body": "Five checks in a row failed, so snapshots are out of date.\n\n%r\n" % e})
        state["last_tick"] = time.time()
        save(STATE / "state.json", state)  # before mail and recovery, which can take long or fail
        flush_mail(state)
        save(STATE / "state.json", state)
        if state.get("auto"):
            result = try_auto(state)
            if result:
                state["pending"].append(result)
            save(STATE / "state.json", state)
            flush_mail(state)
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


def codex_daemons():
    return [p["cmd"] for p in processes()
            if re.search(r"\bcodex\b.*\bapp-server\b.*--listen unix", p["cmd"])]


def ensure_codex_remote():
    """Codex remote control lives in its shared daemon, not in each TUI. False: do not start Codex yet."""
    daemons = codex_daemons()
    if daemons:
        # Never touch a running daemon: enabling remote control restarts it, killing active work.
        if not any("--remote-control" in cmd for cmd in daemons):
            print("NOTE: the Codex service was already running, so it was left alone. Check that Codex\n"
                  "is reachable from your phone. If not, when no Codex work is running: quit Codex,\n"
                  "stop its `codex app-server` process, then run: codex remote-control start")
        return True
    error = ""
    for wait in (0, 10, 20):
        time.sleep(wait)
        try:
            r = run([config().get("codex_cmd", "codex"), "remote-control", "start"], timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            error = str(e)
            continue
        if r.returncode == 0:
            print("Codex remote control: on")
            return True
        error = (r.stderr.strip() or r.stdout.strip() or "?").splitlines()[-1]
        if any("--remote-control" in cmd for cmd in codex_daemons()):
            print("Codex remote control: enabled but not connected yet (%s)" % error)
            return True
    print("Codex remote control FAILED to start: %s" % error)
    return False


def pick_snapshot(key, current):
    known = snapshots()
    if key:
        found = [s for s in known if s["key"] == key]
        if not found:
            sys.exit("No snapshot %s; see `tmux-guard list`." % key)
        return found[0]
    known = [s for s in known if recoverable(s) and not (current and s["key"] == current["key"])]
    if not known:
        sys.exit("No earlier tmux server with Claude or Codex sessions to restore.")
    # Prefer the one the last mail was about over anything opened since.
    lost = load(STATE / "state.json", {}).get("lost")
    return next((s for s in known if s["key"] == lost), known[0])


def build_window(name, index, panes, made):
    """Recreate one window; returns [(pane, tmux pane id)]."""
    fmt, out, window, pane_id = ["-P", "-F", "#{window_id} #{pane_id}"], [], None, None
    for p in panes:
        cwd = p["cwd"] if os.path.isdir(p["cwd"]) else str(HOME)
        if window:
            r = tmux("split-window", "-d", "-t", pane_id, "-c", cwd, *fmt, check=True, base_env=PANE_ENV)
            tmux("select-layout", "-t", window, "tiled")  # keep room for further splits
        elif name in made:
            r = tmux("new-window", "-d", "-t", "=%s:%d" % (name, index), "-c", cwd, *fmt, check=True, base_env=PANE_ENV)
        else:
            r = tmux("new-session", "-d", "-s", name, "-x", "160", "-y", "45", "-c", cwd, *fmt,
                     check=True, base_env=PANE_ENV)
            made.append(name)
            tmux("move-window", "-s", r.stdout.split()[0], "-t", "=%s:%d" % (name, index))
        window, pane_id = r.stdout.split()
        out.append((p, pane_id))
    if len(panes) > 1:
        tmux("select-layout", "-t", window, panes[0]["layout"])
    if not panes[0]["auto_name"]:
        tmux("rename-window", "-t", window, "--", panes[0]["window_name"])
    for p, pane_id in out:
        if p["pane_active"]:
            tmux("select-pane", "-t", pane_id)
    return out


def is_running(p, pane_id):
    if p["kind"] == "claude" and p.get("session_id") and not config().get("claude_cmd"):
        return p["session_id"] in {s["sessionId"] for s in live_claude(processes()).values()}
    r = tmux("display-message", "-p", "-t", pane_id, "#{pane_current_command}")
    return r.returncode == 0 and r.stdout.strip().lstrip("-") not in SHELLS + ("",)


def recover(args):
    current = take_snapshot()
    snap = pick_snapshot(args.snapshot, current)
    panes = recoverable(snap)
    if not panes:
        sys.exit("Snapshot %s has no Claude or Codex sessions." % snap["key"])
    age = (time.time() - snap["time"]) / 3600
    print("Snapshot %s, taken %s (%s ago):\n%s\n" % (
        snap["key"], when(snap["time"]), "%.0f days" % (age / 24) if age > 48 else "%.1f hours" % age, describe(snap)))
    done = load(STATE / "restored.json", {})
    if snap["key"] in done and not (args.force or args.dry_run):
        print("Already restored at %s. Use --force to do it again." % when(done[snap["key"]]))
        return 0

    live = {s["sessionId"] for s in live_claude(processes()).values()}
    live |= {p["session_id"] for p in agents(current) if p.get("session_id")}
    # Windows whose every session is already open elsewhere need no rebuilding.
    windows = {}
    for p in panes:
        windows.setdefault((p["session"], p["window"]), []).append(p)
    for at, group in list(windows.items()):
        inside = [p for p in group if p["kind"] in ("claude", "codex")]
        if all(p.get("session_id") in live for p in inside):
            print("skipped %s: already running" % ", ".join(p.get("name") or p["session_id"] for p in inside))
            del windows[at]
    if not windows:
        print("Nothing left to restore.")
        return 0

    names, taken = {}, {p["session"] for p in current["panes"]} if current else set()
    for sess, _ in windows:
        if sess not in names:
            new, n = sess, 1
            while new in taken:
                new, n = "%s-restored%s" % (sess, n if n > 1 else ""), n + 1
            names[sess] = new
            taken.add(new)
    if args.dry_run:
        for (sess, index), group in windows.items():
            for p in group:
                print("%s:%d.%d  %s" % (names[sess], index, p["pane"], resume_command(p)
                                       if p["kind"] in ("claude", "codex") else "shell"))
        return 0
    if not args.yes:
        try:
            answer = input("Restore these? [y/N] ")
        except EOFError:
            sys.exit("\nNo terminal to answer on; run again with --yes.")
        if answer.strip().lower() not in ("y", "yes"):
            sys.exit("Nothing changed.")

    # Recorded first: if this run is cut off, a later one must not start sessions twice.
    done[snap["key"]] = time.time()
    save(STATE / "restored.json", done)
    codex_ok = not any(p["kind"] == "codex" for g in windows.values() for p in g) or ensure_codex_remote()

    made, jobs, results = [], [], []
    for (sess, index), group in windows.items():
        try:
            jobs += build_window(names[sess], index, group, made)
        except Exception as e:
            results += [(False, p, "window could not be created: %s" % e) for p in group
                        if p["kind"] in ("claude", "codex")]
    active = [(p, i) for p, i in jobs if p["window_active"]]
    for p, pane_id in active:
        tmux("select-window", "-t", pane_id)

    time.sleep(2)  # let the shells reach a prompt; early keys are kept as typeahead
    started = []
    for p, pane_id in jobs:
        if p["kind"] not in ("claude", "codex"):
            continue
        sid = p.get("session_id")
        if sid and sid in live:
            results.append((True, p, "already running elsewhere"))
            continue
        try:
            tmux("send-keys", "-t", pane_id, "-l", "--", resume_command(p), check=True)
            if not os.path.isdir(p["cwd"]):
                results.append((False, p, "folder is missing; command typed but not started"))
            elif p["kind"] == "codex" and not codex_ok:
                results.append((False, p, "remote control is off; command typed but not started"))
            else:
                tmux("send-keys", "-t", pane_id, "Enter", check=True)
                started.append((p, pane_id))
                live.add(sid)
        except Exception as e:
            results.append((False, p, str(e)))

    deadline = time.time() + 40
    waiting = list(started)
    while waiting and time.time() < deadline:
        time.sleep(2)
        waiting = [x for x in waiting if not is_running(*x)]
    time.sleep(3)  # catch sessions that start and exit at once
    for p, pane_id in started:
        ok = is_running(p, pane_id)
        note = "started" if ok else "did NOT start; look at the pane"
        if ok and not p.get("session_id"):
            ok, note = False, "waiting in the session picker"
        results.append((ok, p, note))
    for ok, p, note in results:
        print("%s %s '%s': %s" % ("ok  " if ok else "FAIL", p["kind"], p.get("name") or "unnamed", note))
    if made:
        print("Attach with: tmux attach -t %s" % shlex.quote("=" + made[0]))
    return 0 if all(ok for ok, _, _ in results) else 1


def exclusive_recover(args):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE / "recover.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("Another recovery is running.")
        return recover(args)


def auto_recover():
    """The only thing the restricted ssh key can run: restore the snapshot `tick` marked, once."""
    auto = load(STATE / "state.json", {}).get("auto")
    if not auto:
        print("No recovery is due.")
        return 0
    for _ in range(36):  # remote control needs the network
        try:
            socket.create_connection(("claude.ai", 443), timeout=5).close()
            break
        except OSError:
            time.sleep(5)
    return exclusive_recover(argparse.Namespace(snapshot=auto["key"], yes=True, dry_run=False, force=False))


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


def enable_auto():
    """Create a key that works only from this machine and can only run `auto-recover`."""
    conf, auth = CONFIG.parent, HOME / ".ssh/authorized_keys"
    conf.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = conf / "recover_key"
    if not key.exists():
        r = run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", KEY_MARK, "-f", str(key)])
        if r.returncode:
            sys.exit(r.stderr.strip())
    host = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()
    (conf / "known_hosts").write_text("127.0.0.1 %s %s\n" % (host[0], host[1]))
    lines = auth.read_text().splitlines() if auth.exists() else []
    if not any(KEY_MARK in l for l in lines):
        auth.parent.mkdir(exist_ok=True, mode=0o700)
        lines.append('from="127.0.0.1,::1",restrict,command="/usr/bin/python3 %s auto-recover" %s'
                     % (INSTALLED, key.with_suffix(".pub").read_text().strip()))
        write_private(auth, lines)
    print("Automatic recovery after a reboot is on. Turn it off with \"auto_recover\": false in %s" % CONFIG)


def write_private(path, lines):
    tmp = path.with_name(path.name + ".tmp-guard")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.chmod(0o600)
    os.replace(tmp, path)


def uninstall():
    set_crontab(crontab_lines())
    auth = HOME / ".ssh/authorized_keys"
    if auth.exists() and KEY_MARK in auth.read_text():
        write_private(auth, [l for l in auth.read_text().splitlines() if KEY_MARK not in l])
    print("Cron entry and recovery key access removed. Left in place: %s, %s, %s" % (INSTALLED, CONFIG, STATE))


def status():
    s = load(STATE / "state.json", {})
    age = time.time() - s.get("last_tick", 0)
    print("last check:   %s%s" % (when(s.get("last_tick")), "" if age < 180 else "  <-- STALE, cron is not running"))
    print("last mail:    %s" % when(s.get("last_mail")))
    print("mail queue:   %d%s" % (len(s.get("pending", [])), "  " + s["mail_error"] if s.get("mail_error") else ""))
    print("auto-recover: %s" % ("in progress" if s.get("auto") else "on" if auto_enabled() else "off"))
    if s.get("failures"):
        print("checks:       last %d failed, see %s" % (s["failures"], STATE / "cron.log"))
    snap = take_snapshot()
    print("tmux now:\n" + describe(snap) if snap else "tmux now: not running")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    for name in ("tick", "status", "list", "snapshot", "test-mail", "install", "uninstall", "enable-auto",
                 "auto-recover"):
        sub.add_parser(name)
    r = sub.add_parser("recover")
    r.add_argument("--dry-run", action="store_true", help="show what would be done")
    r.add_argument("--yes", action="store_true", help="do not ask")
    r.add_argument("--force", action="store_true", help="restore a snapshot a second time")
    r.add_argument("--snapshot", help="key from `tmux-guard list`")
    a = ap.parse_args()
    if a.action == "recover":
        sys.exit(exclusive_recover(a))
    elif a.action == "auto-recover":
        sys.exit(auto_recover())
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
        {"tick": tick, "status": status, "install": install, "uninstall": uninstall,
         "enable-auto": enable_auto}[a.action]()


if __name__ == "__main__":
    main()
