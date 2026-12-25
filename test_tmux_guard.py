"""Run with: /usr/bin/python3 -m unittest -v   (touches no real state, tmux, mail or agents)"""
import contextlib
import io
import json
import shutil
import tempfile
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

import tmux_guard as g


def pane(kind="shell", sid=None, window=0, index=0, **kw):
    p = dict(session="s", window=window, window_name="w", auto_name=True, layout="", window_active=True,
             pane=index, pane_active=True, cwd="/tmp", title="", kind=kind)
    if kind in ("claude", "codex"):
        p.update(flags=[], started=100, cmd=kind)
    if sid:
        p.update(session_id=sid, name=sid)
    p.update(kw)
    return p


def snapshot(key="A", boot="b1", panes=(), lost=(), t=None):
    return {"key": key, "boot": boot, "time": t or time.time(), "panes": list(panes), "lost": list(lost)}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.dir))
        self.mails, self.boot, self.now = [], "b1", None
        for name, value in dict(
                STATE=self.dir, SNAPS=self.dir / "snapshots", CONFIG=self.dir / "config.json",
                SOCKET="guard-unittest", boot_id=lambda: self.boot, boot_time=lambda: 0,
                take_snapshot=self.fake_snapshot, send_mail=lambda subject, body: self.mails.append((subject, body)),
                live_claude=lambda procs: {}, processes=lambda: []).items():
            p = mock.patch.object(g, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fake_snapshot(self):
        if isinstance(self.now, Exception):
            raise self.now
        return self.now

    def tick(self, now):
        self.now = now
        with contextlib.redirect_stderr(io.StringIO()):
            g.tick()
        return json.loads((self.dir / "state.json").read_text())


class Monitor(Base):
    def test_reboot_mails_once(self):
        self.tick(snapshot(panes=[pane("claude", "c1")]))
        self.boot = "b2"
        self.tick(None)
        self.tick(None)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("rebooted", self.mails[0][0])
        self.assertIn("recover --snapshot A", self.mails[0][1])

    def test_reboot_noticed_when_state_file_is_lost(self):
        for content in (None, ""):
            self.boot, self.mails = "b1", []
            (self.dir / "state.json").unlink() if (self.dir / "state.json").exists() else None
            shutil.rmtree(str(self.dir / "snapshots"), ignore_errors=True)
            self.tick(snapshot(panes=[pane("claude", "c1")]))
            (self.dir / "state.json").unlink()
            if content is not None:
                (self.dir / "state.json").write_text(content)
            self.boot = "b2"
            self.tick(None)
            self.assertEqual(len(self.mails), 1)

    def test_tmux_loss_needs_two_misses(self):
        a = snapshot(panes=[pane("claude", "c1")])
        self.tick(a)
        self.tick(None)
        self.assertEqual(self.mails, [])
        self.tick(a)
        self.tick(None)
        self.assertEqual(self.mails, [])
        self.tick(None)
        self.tick(None)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("is gone", self.mails[0][0])

    def test_failing_check_keeps_snapshot_and_reports_once(self):
        self.tick(snapshot(panes=[pane("claude", "c1")]))
        for _ in range(8):
            self.tick(RuntimeError("tmux broke"))
        self.assertEqual([m[0].split("]")[1][:8] for m in self.mails], [" monitor"])
        self.assertEqual(len(g.agents(g.snapshots()[0])), 1)

    def test_rejected_mail_does_not_block_others(self):
        def send(subject, body):
            if subject == "bad":
                raise OSError("rejected")
            self.mails.append(subject)
        state = {"pending": [{"subject": "bad", "body": ""}, {"subject": "good", "body": ""}]}
        with mock.patch.object(g, "send_mail", send):
            g.flush_mail(state)
        self.assertEqual(self.mails, ["good"])
        self.assertEqual([m["subject"] for m in state["pending"]], ["bad"])

    def test_auto_recovery_runs_after_reboot_only_and_once(self):
        (self.dir / "recover_key").write_text("")
        calls = []

        def ssh(cmd, **kw):
            calls.append(cmd)
            return Namespace(returncode=255 if len(calls) == 1 else 0, stdout="ok  claude", stderr="")
        with mock.patch.object(g, "run", ssh):
            self.tick(snapshot(panes=[pane("claude", "c1")]))
            self.boot = "b2"
            self.assertIn("auto", self.tick(None))      # ssh not up yet
            self.assertNotIn("auto", self.tick(None))   # done
            self.tick(None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.mails), 2)
        self.assertIn("finished", self.mails[1][0])


class Snapshots(Base):
    def test_agents_that_die_before_tmux_are_kept(self):
        old = snapshot(panes=[pane("codex", "x1"), pane("claude", "c1", window=1)], t=time.time() - 60)
        shells = [pane(), pane(window=1)]
        snap = snapshot(panes=shells, lost=g.just_lost(old, shells, time.time()))
        self.assertEqual([p["session_id"] for p in g.recoverable(snap)], ["x1", "c1"])
        # still closed ten minutes later: that was on purpose
        self.assertEqual(g.just_lost(snap, shells, time.time() + g.LOST_GRACE + 1), [])

    def test_only_windows_with_sessions(self):
        snap = snapshot(panes=[pane(), pane("other", window=1, program="python3"),
                               pane("claude", "c1", window=2), pane(window=2, index=1)])
        self.assertEqual([(p["window"], p["pane"]) for p in g.recoverable(snap)], [(2, 0), (2, 1)])
        self.assertIn("python3", g.describe(snap))

    def match(self, titles, threads, **kw):
        panes = [pane("codex", index=i, title=t, **kw) for i, t in enumerate(titles)]
        rows = [{"id": i, "name": n, "cwd": "/tmp", "used": u} for i, n, u in threads]
        with mock.patch.object(g, "codex_threads", lambda: rows):
            g.match_codex(panes, [])
        return [p.get("session_id") for p in panes]

    def test_similar_thread_names_are_not_swapped(self):
        threads = [("1", "fix", 900), ("2", "fix tests", 500)]
        self.assertEqual(self.match(["fix tests | tmp", "fix | tmp"], threads), ["2", "1"])
        self.assertEqual(self.match(["* fix tests | tmp"], [("1", "tests", 900), ("2", "fix tests", 500)]), ["2"])

    def test_new_codex_does_not_get_an_old_thread(self):
        self.assertEqual(self.match(["tmp"], [("1", "old", 50)]), [None])
        self.assertEqual(self.match(["tmp"], [("1", "new", 150)]), ["1"])

    def test_unreadable_database_keeps_known_ids(self):
        old, new = pane("codex", "x1", matched_by="title"), pane("codex")
        with mock.patch.object(g, "codex_threads", lambda: None):
            g.match_codex([new], [old])
        self.assertEqual(new["session_id"], "x1")

    def test_agent_kind(self):
        for cmd, kind in {"claude": "claude", "claude --resume x": "claude", "claude mcp serve": None,
                          "claude -p hi": None, "codex": "codex", "codex resume x": "codex",
                          "codex -m o3 exec hi": None, "codex app-server --listen unix://": None,
                          "/x/bin/codex -s read-only": "codex", "vim codex": None}.items():
            self.assertEqual(g.agent_kind(cmd), kind, cmd)


class Recover(Base):
    def setUp(self):
        super().setUp()
        self.keys, self.count = [], 0
        for name, value in dict(tmux=self.fake_tmux, is_running=lambda p, i: True,
                                ensure_codex_remote=lambda: True).items():
            p = mock.patch.object(g, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(g.time, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def fake_tmux(self, *args, check=False, **kw):
        if args[0] == "send-keys" and "-l" in args:
            self.keys.append(args[-1])
        self.count += 1
        return Namespace(returncode=0, stdout="@%d %%%d" % (self.count, self.count), stderr="")

    def recover(self, **kw):
        args = Namespace(**dict(dict(snapshot=None, yes=True, dry_run=False, force=False), **kw))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = g.recover(args)
        return code, out.getvalue()

    def test_same_session_is_started_once_and_not_repeated(self):
        g.store(snapshot(panes=[pane("claude", "c1"), pane("claude", "c1", index=1)]))
        self.recover()
        self.assertEqual(self.keys, ["claude --resume c1 --remote-control c1"])
        self.assertIn("Already restored", self.recover()[1])
        self.assertEqual(len(self.keys), 1)

    def test_unidentified_live_agent_does_not_break_recovery(self):
        g.store(snapshot(panes=[pane("claude", "c1"), pane("codex", window=1), pane("codex", "x1", window=2)]))
        self.now = snapshot(key="B", panes=[pane("codex")])
        code, out = self.recover()
        self.assertEqual(self.keys, ["claude --resume c1 --remote-control c1", "codex resume", "codex resume x1"])
        self.assertEqual(code, 1)
        self.assertIn("session picker", out)

    def test_missing_folder_is_not_started(self):
        g.store(snapshot(panes=[pane("claude", "c1", cwd="/no/such/dir")]))
        code, out = self.recover()
        self.assertEqual(code, 1)
        self.assertIn("folder is missing", out)

    def test_prefers_the_snapshot_the_mail_was_about(self):
        g.store(snapshot(key="crashed", panes=[pane("claude", "c1")], t=1000))
        g.store(snapshot(key="shells", panes=[pane()], t=3000))
        self.assertEqual(g.pick_snapshot(None, None)["key"], "crashed")
        g.store(snapshot(key="later", panes=[pane("claude", "c2")], t=2000))
        self.assertEqual(g.pick_snapshot(None, None)["key"], "later")
        g.save(self.dir / "state.json", {"lost": "crashed"})
        self.assertEqual(g.pick_snapshot(None, None)["key"], "crashed")


if __name__ == "__main__":
    unittest.main()
