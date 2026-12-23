# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for bin/eldr-seat-listen: it runs the fake eldr-chat listen, appends feed records,
trims the feed, forwards SIGTERM and exits non-zero when the child dies.

Run:  python3 -m unittest discover -s tests -p 'test_*.py' -v      (from the plugin dir)
"""

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
# In this repo the listener lives one level above the plugin dir, in hermes-plugin/bin/.
# Override with ELDR_SEAT_LISTENER to test the staged copy (~/.hermes/eldr/bin/eldr-seat-listen).
LISTENER = os.environ.get("ELDR_SEAT_LISTENER") or os.path.join(
    PLUGIN, os.pardir, "bin", "eldr-seat-listen")
FAKE_CHAT = os.path.join(HERE, "fake-eldr-chat")


class ListenerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eldr-listen-test-")
        self.home = os.path.join(self.tmp, "home")
        self.base = os.path.join(self.home, ".hermes", "eldr")
        self.seat = os.path.join(self.base, "seat")
        os.makedirs(self.seat, mode=0o700)
        os.makedirs(self.home, exist_ok=True)
        self.passfile = os.path.join(self.base, "seat.passphrase")
        with open(self.passfile, "w", encoding="utf-8") as f:
            f.write("listener-test-passphrase-not-real")
        os.chmod(self.passfile, 0o600)
        self.feed = os.path.join(self.base, "feed.jsonl")
        # Create a real (fake) identity so `listen` can start.
        env = self.child_env()
        env["ELDR_CHAT_PASSPHRASE_FILE"] = self.passfile
        subprocess.run([FAKE_CHAT, "--json", "--state", self.seat, "init"], env=env, check=True,
                       stdout=subprocess.DEVNULL)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def child_env(self):
        return {
            "PATH": "/usr/bin:/bin",
            "HOME": self.home,
            "ELDR_SEAT_DIR": self.base,
            "ELDR_SEAT_ELDR_CHAT": FAKE_CHAT,
        }

    def write_events(self, events):
        with open(os.path.join(self.seat, "fake-events.jsonl"), "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")

    def run_listener(self, timeout=60):
        return subprocess.run([sys.executable, "-I", LISTENER], env=self.child_env(),
                              capture_output=True, text=True, timeout=timeout)

    def feed_records(self):
        with open(self.feed, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]


class AppendTests(ListenerTestCase):
    def test_appends_message_and_system_records_and_skips_the_rest(self):
        self.write_events([
            {"type": "listening", "identity": "x" * 64, "relay": "wss://relay.example"},
            {"type": "message", "from": "Austin", "fromIdentity": "f" * 64, "participant": "human",
             "text": "hi owner", "receivedAt": "2026-12-20T10:00:00Z", "sentAt": 1, "thread": "t1"},
            {"type": "message", "from": "austin-agent", "fromIdentity": "e" * 64, "participant": "agent",
             "text": "@relay-agent status?", "receivedAt": "2026-12-20T10:00:05Z", "groupID": "g1"},
            {"type": "group-invite", "groupID": "g2", "name": "Trip", "from": "f" * 64, "members": 3},
            {"type": "thread", "threadID": "t9", "conversation": "g2", "title": "Plan"},
            {"type": "sent", "to": "austin", "route": "thread(1 reached)", "file": "1.json"},
            {"type": "error", "error": "send 2.json: boom"},
            {"type": "request", "npub": "npub1abc", "autoAccepted": False},  # recorded: needs approval
        ])
        res = self.run_listener()
        self.assertEqual(res.returncode, 1, res.stderr)  # the fake child exits after its events
        self.assertIn("eldr-chat exited unexpectedly", res.stderr)

        recs = self.feed_records()
        self.assertEqual([r["type"] for r in recs],
                         ["message", "message", "group-invite", "thread", "sent", "error",
                           "request"])
        m1, m2 = recs[0], recs[1]
        self.assertEqual(m1["ts"], "2026-12-20T10:00:00Z")
        self.assertEqual(m1["from"], "Austin")
        self.assertEqual(m1["fromIdentity"], "f" * 64)
        self.assertEqual(m1["participant"], "human")
        self.assertEqual(m1["thread"], "t1")
        self.assertEqual(m1["text"], "hi owner")
        self.assertEqual(m2["participant"], "agent")
        self.assertEqual(m2["groupID"], "g1")
        for sys_rec in recs[2:]:
            self.assertNotIn("text", sys_rec)
            self.assertIn("summary", sys_rec)
            self.assertRegex(sys_rec["ts"], r"^\d{4}-\d{2}-\d{2}T")
        self.assertIn("Trip", recs[2]["summary"])
        self.assertIn("thread(1 reached)", recs[4]["summary"])
        self.assertIn("npub1abc", recs[6]["summary"])
        self.assertIn("/eldr approve", recs[6]["summary"])

    def test_feed_file_is_mode_600_and_no_temp_files_remain(self):
        self.write_events([{"type": "message", "from": "A", "text": "x", "participant": "human"}])
        self.run_listener()
        self.assertEqual(stat.S_IMODE(os.stat(self.feed).st_mode), 0o600)
        leftovers = [n for n in os.listdir(self.base) if n.startswith(".feed-")]
        self.assertEqual(leftovers, [])

    def test_trims_to_last_1000_lines_once_over_1200(self):
        events = [{"type": "message", "from": "A", "participant": "human",
                   "text": "msg %d" % i, "receivedAt": "2026-12-20T10:00:00Z"} for i in range(1, 1301)]
        self.write_events(events)
        self.run_listener()
        recs = self.feed_records()
        # Trim happens on the 1201st append (keep 1000), then 99 more appends: 1099 lines.
        self.assertEqual(len(recs), 1099)
        self.assertEqual(recs[0]["text"], "msg 202")
        self.assertEqual(recs[-1]["text"], "msg 1300")
        with open(self.feed, encoding="utf-8") as f:
            self.assertEqual(sum(1 for _ in f), 1099)

    def test_fails_clearly_without_setup(self):
        shutil.rmtree(self.seat)
        res = self.run_listener()
        self.assertEqual(res.returncode, 1)
        self.assertIn("missing", res.stderr)
        self.assertIn("run /eldr setup first", res.stderr)


class SignalTests(ListenerTestCase):
    def test_sigterm_is_forwarded_to_child_and_exits_zero(self):
        with open(os.path.join(self.seat, "fake-control.json"), "w", encoding="utf-8") as f:
            json.dump({"hold": True}, f)
        self.write_events([{"type": "message", "from": "A", "participant": "human", "text": "held"}])
        proc = subprocess.Popen([sys.executable, "-I", LISTENER], env=self.child_env(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + 30
            while time.time() < deadline:
                if os.path.exists(self.feed) and os.path.getsize(self.feed) > 0:
                    break
                time.sleep(0.05)
            self.assertTrue(os.path.exists(self.feed), "listener never wrote the first record")
            proc.send_signal(signal.SIGTERM)
            _, err = proc.communicate(timeout=30)
            rc = proc.returncode
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(rc, 0, err)
        with open(os.path.join(self.seat, "fake-listen.log"), encoding="utf-8") as f:
            self.assertIn("terminated", f.read())


if __name__ == "__main__":
    unittest.main()
