# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the app-chat feature: channels.py, the channel commands in eldr_seat.py, and the
channel parts of eldr_notify.py. A fake bridge stands in for Hermes: no gateway, no real
eldr-chat, no systemd.

Run:  python3 -m unittest discover -s tests -p 'test_*.py' -v      (from the plugin dir)
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
sys.path.insert(0, PLUGIN)

import channels as ch  # noqa: E402
import eldr_seat as es  # noqa: E402

# In this repo the script lives in hermes-plugin/bin/; an installed copy sets ELDR_NOTIFY.
NOTIFY = os.environ.get("ELDR_NOTIFY") or os.path.join(os.path.dirname(PLUGIN), "bin", "eldr_notify.py")

SEAT = "1" * 64
AUS = "f" * 64  # Austin (a human contact)
AGT = "a" * 64  # relay-agent, the owner's own agent (pair-agent)
STRANGER = "e" * 64


def ts(i):
    return "2026-12-22T17:%02d:00Z" % i


def msg(ident, text, i, thread=None, frm="austin", participant="human", group=None):
    return {"type": "message", "from": frm, "fromIdentity": ident, "groupID": group,
            "participant": participant, "text": text, "thread": thread, "ts": ts(i)}


def config(extra=()):
    contacts = [
        {"name": "austin", "label": "Austin", "identity": AUS, "kind": "human", "npub": "npub1" + "a" * 58},
        {"name": "relay-agent", "identity": AGT, "kind": "agent", "npub": "npub1" + "b" * 58},
    ] + list(extra)
    return {"seat_identity": SEAT, "agent_name": "relay-agent", "agent_identity": AGT,
            "thread_id": None, "thread_title": None, "contacts": contacts}


class FakeBridge:
    """Stands in for ch.HermesBridge. Records what it was asked to do."""

    def __init__(self):
        self.in_gw = True
        self.subject = "uid:501"
        self.created = []
        self.titles = {}
        self.posts = []
        self.results = []  # scripted post results, used first
        self.canon = {}
        self.parents = {}
        self.fail_create = None
        self.fail_title = None
        self.chats = {}  # request id -> chat id, as Hermes derives one from the other
        self.deleted = set()
        self.canon_calls = 0

    def chat_exists(self, sid):
        return sid not in self.deleted

    def in_gateway(self):
        return self.in_gw

    def subject_of(self, sid):
        return self.subject

    def canonical_session(self, sid):
        self.canon_calls += 1
        return self.canon.get(sid, sid)

    def ancestors_of(self, sid):
        return self.parents.get(sid, [])

    def create_chat(self, title, subject, request_id):
        if self.fail_create is not None:
            raise self.fail_create
        if request_id in self.chats:
            return self.chats[request_id]
        sid = self.chats[request_id] = "local-%04d" % (len(self.created) + 1)
        self.created.append((sid, title, subject))
        return sid

    def set_title(self, sid, title):
        if self.fail_title is not None:
            raise self.fail_title
        self.titles[sid] = title

    def ensure_live(self, sid):
        return "route:" + sid

    def post(self, sid, card_id, text):
        if sid in self.deleted:
            return {"ok": False, "error": "no_conversation"}
        self.posts.append((sid, card_id, text))
        if self.results:
            return self.results.pop(0)
        return {"ok": True, "card_id": card_id, "status": "queued"}

    def texts_for(self, sid):
        return [t for s, _c, t in self.posts if s == sid]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eldr-chan-test-")
        self.home = Path(self.tmp) / "home"
        self.base = self.home / ".hermes" / "eldr"
        self.base.mkdir(parents=True, mode=0o700)
        self.clock = {"t": 1_800_000_000.0}
        self.bridge = FakeBridge()
        self.cfg = config()
        self.refuse = None  # error text: the "listener" fails every file like eldr-chat does
        self.offline = False  # the "listener" takes nothing
        self.delivered = []  # outbox files the "listener" took (read before deletion)
        self.chan = self.make_chan()
        self.chan.poll_once()  # the first pass sets the feed baseline (empty feed)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_chan(self, load_config=None):
        def sleep(seconds):
            self.clock["t"] += seconds
            outbox = self.base / "outbox"
            if outbox.exists() and not self.offline:
                for p in sorted(outbox.glob("*.json")):  # the listener takes every file
                    if self.refuse is not None:
                        (outbox / "failed").mkdir(exist_ok=True)
                        (outbox / "failed" / ("1766500000-" + p.name)).write_text(
                            json.dumps({"to": "x", "error": self.refuse, "textRemoved": True}))
                        p.unlink()
                        continue
                    self.delivered.append(json.loads(p.read_text(encoding="utf-8")))
                    p.unlink()

        return ch.Channels(self.base, self.bridge, load_config or (lambda: self.cfg), sleep=sleep,
                           now=lambda: self.clock["t"], wait_s=1.0)

    # helpers
    def write_feed(self, recs):
        with open(self.base / "feed.jsonl", "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def append_feed(self, recs):
        with open(self.base / "feed.jsonl", "a", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def outbox(self):
        """Everything written to the outbox: delivered files, then files still waiting."""
        waiting = []
        d = self.base / "outbox"
        if d.exists():
            waiting = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))]
        return self.delivered + waiting

    def channels_json(self):
        return json.loads((self.base / "channels.json").read_text(encoding="utf-8"))

    def bind(self, key, sid):
        lines = self.chan._snapshot()
        with self.chan.store.transact() as st:
            st["channels"][key]["session_id"] = sid
            st["channels"][key]["cursor"] = ch.cursor_end(lines)

    def dm(self, sid, ident=AUS, name="austin", label="Austin"):
        self.chan.ensure_record("dm", "dm:" + ident, ident, name, label)
        self.bind("dm:" + ident, sid)

    def thread(self, sid, tid="t1", title="Trip"):
        self.chan.ensure_record("thread", "thread:" + tid, tid, None, title)
        self.bind("thread:" + tid, sid)

    def hook(self, sid, turn, text):
        return self.chan.on_pre_llm_call(session_id=sid, turn_id=turn, user_message=text)


class HookTests(Base):
    def test_exact_text_round_trip(self):
        self.dm("local-A")
        texts = [" leading spaces", "line one\nline two\n", "emoji 🎉 ok", 'quotes "double" and \'single\'',
                 "trailing spaces  "]
        for i, t in enumerate(texts):
            res = self.hook("local-A", "turn-%d" % i, t)
            self.assertEqual(res, {"action": "block", "message": "✓ Sent to Austin\n\n" + t})
        self.assertEqual(sorted(o["text"] for o in self.outbox()), sorted(texts))
        self.assertTrue(all(o["to"] == "austin" for o in self.outbox()))

    def test_unbound_chat_returns_none_and_writes_nothing(self):
        self.dm("local-A")
        self.assertIsNone(self.hook("local-OTHER", "t1", "hello"))
        self.assertEqual(self.outbox(), [])

    def test_no_channels_at_all_returns_none(self):
        self.assertIsNone(self.hook("local-X", "t1", "hello"))

    def test_bound_chat_still_blocks_when_writing_the_outbox_fails(self):
        self.dm("local-A")
        with mock.patch.object(ch, "write_outbox", side_effect=OSError("disk full")):
            res = self.hook("local-A", "t1", "secret text")
        self.assertEqual(res["action"], "block")
        self.assertIn("NOT sent", res["message"])
        self.assertNotIn("secret text", res["message"])
        self.assertEqual(self.outbox(), [])

    def test_bound_chat_blocks_and_says_queued_when_checking_the_outbox_fails_after_the_write(self):
        self.dm("local-A")
        with mock.patch.object(self.chan, "_outcome", side_effect=RuntimeError("boom")):
            res = self.hook("local-A", "t1", "hello")
        self.assertEqual(res, {"action": "block", "message": ch.NOT_CONFIRMED})
        self.assertEqual(len(self.outbox()), 1)

    def test_duplicate_turn_id_sends_once(self):
        self.dm("local-A")
        self.hook("local-A", "same-turn", "hello")
        again = self.hook("local-A", "same-turn", "hello")
        self.assertIn("Already sent", again["message"])
        self.assertEqual(len(self.outbox()), 1)
        self.assertIn("same-turn", self.channels_json()["turns"])

    def test_turn_id_is_recorded_before_the_outbox_file_is_written(self):
        self.dm("local-A")
        seen_before_write = {}
        real_write = ch.write_outbox

        def spy(outbox_dir, obj):
            seen_before_write["turns"] = list(self.channels_json()["turns"])
            return real_write(outbox_dir, obj)

        with mock.patch.object(ch, "write_outbox", side_effect=spy):
            self.hook("local-A", "t-order", "hi")
        self.assertIn("t-order", seen_before_write["turns"])

    def test_attachment_is_blocked(self):
        self.dm("local-A")
        res = self.hook("local-A", "t1", [{"type": "text", "text": "hi"}, {"type": "image_url"}])
        self.assertEqual(res["action"], "block")
        self.assertIn("Not sent", res["message"])
        self.assertEqual(self.outbox(), [])

    def test_empty_text_is_blocked(self):
        self.dm("local-A")
        self.assertIn("empty", self.hook("local-A", "t1", "   ")["message"])
        self.assertEqual(self.outbox(), [])

    def test_chat_stays_bound_after_the_session_id_changes(self):
        self.dm("local-A")
        self.bridge.canon["local-NEW"] = "local-A"  # a compression segment of the same conversation
        res = self.hook("local-NEW", "t1", "still mine")
        self.assertEqual(res["action"], "block")
        self.assertEqual(self.outbox()[0]["text"], "still mine")

    def test_out_of_gateway_unbound_turns_go_ahead(self):
        self.dm("local-A")
        self.bridge.in_gw = False
        self.assertIsNone(self.hook("local-NEW", "t1", "normal question"))

    def test_damaged_channels_file_stops_eldr_chats_only(self):
        self.dm("local-A")
        self.assertIsNone(self.hook("local-OTHER", "t0", "normal"))  # remembers the linked chats
        (self.base / "channels.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.hook("local-A", "t1", "hello"), {"action": "block", "message": ch.UNREADABLE})
        self.assertIsNone(self.hook("local-OTHER", "t2", "hello"))
        self.assertEqual(self.outbox(), [])

    def test_damaged_channels_file_after_a_restart_still_stops_eldr_chats(self):
        (self.base / "channels.json").write_text('{"session_id": "local-A", broken', encoding="utf-8")
        self.chan = self.make_chan()
        self.assertEqual(self.hook("local-A", "t1", "hello")["message"], ch.UNREADABLE)
        self.assertIsNone(self.hook("local-OTHER", "t2", "hello"))

    def test_other_chats_are_looked_up_once(self):
        self.dm("local-A")
        for i in range(5):
            self.assertIsNone(self.hook("local-OTHER", "t%d" % i, "normal"))
        self.assertEqual(self.bridge.canon_calls, 1)

    def test_refused_message_is_reported_as_not_delivered(self):
        self.dm("local-A")
        self.refuse = "no contact named austin"
        res = self.hook("local-A", "t1", "hello")
        self.assertEqual(res["message"], "✗ Not delivered to Austin: no contact named austin\n\nhello")

    def test_outbox_names_are_never_reused(self):
        with mock.patch.object(ch.time, "time_ns", return_value=1766500000 * 10**9):
            names = set()
            for _ in range(20):
                path = ch.write_outbox(self.base / "outbox", {"to": "x", "text": "y"})
                names.add(path.name)
                path.unlink()  # the listener took it within the same millisecond
        self.assertEqual(len(names), 20)

    def test_late_results_are_posted_into_the_chat(self):
        self.dm("local-A")
        self.offline = True
        self.assertIn("Waiting to send", self.hook("local-A", "t1", "first")["message"])
        self.chan.poll_once()
        self.assertEqual(self.bridge.posts, [])
        self.offline = False
        self.chan._sleep(1)
        self.offline = True
        self.hook("local-A", "t2", "second")
        self.offline, self.refuse = False, "relay down"
        self.chan._sleep(1)
        self.chan.poll_once()
        texts = self.bridge.texts_for("local-A")
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[0].startswith("✓ Sent: your message from "))
        self.assertTrue(texts[1].startswith("✗ Not delivered: your message from "))
        self.assertIn("relay down", texts[1])
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.posts), 2)


class NoteGuardTests(Base):
    """Notes are ordinary history, so no model may run on it or find it."""

    def held(self):
        """A chat that has shown a message from Austin."""
        self.dm("local-A")
        with self.chan.store.transact() as st:
            next(iter(st["channels"].values()))["queue"] = ch.note_units("Austin · 10:00", "secret words")
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.texts_for("local-A")), 1)

    def search(self, result, tool="session_search"):
        return self.chan.on_transform_tool_result(tool_name=tool, args={}, result=result, session_id="x")

    def test_a_closed_chat_that_held_messages_stays_off(self):
        self.held()
        self.chan.close_here("local-A")
        self.assertEqual(self.hook("local-A", "t1", "hi")["message"], ch.HELD_ELDR)
        self.assertEqual(self.outbox(), [])

    def test_a_branch_of_an_eldr_chat_stays_off(self):
        self.held()
        self.bridge.parents["local-B"] = ["local-X", "local-A"]
        self.assertEqual(self.hook("local-B", "t1", "hi")["message"], ch.HELD_ELDR)
        self.assertIsNone(self.hook("local-OTHER", "t2", "hi"))
        self.assertEqual(self.outbox(), [])

    def test_search_drops_eldr_chats_and_keeps_the_rest(self):
        self.held()
        self.bridge.parents["local-B"] = ["local-A"]
        hits = [{"session_id": s, "snippet": "secret words"} for s in ("local-A", "local-B", "local-OTHER")]
        out = json.loads(self.search(json.dumps({"success": True, "results": hits, "count": 3})))
        self.assertEqual([h["session_id"] for h in out["results"]], ["local-OTHER"])
        self.assertEqual(out["count"], 1)
        self.assertIsNone(self.search(json.dumps({"success": True, "results": hits[2:], "count": 1})))

    def test_reading_an_eldr_chat_is_refused_even_after_close(self):
        self.held()
        read = json.dumps({"success": True, "session_id": "local-A", "messages": [{"content": "secret words"}]})
        self.assertEqual(self.search(read), ch.SEARCH_WITHHELD)
        self.chan.close_here("local-A")
        self.assertEqual(self.search(read), ch.SEARCH_WITHHELD)
        self.assertIsNone(self.search(read, tool="read_file"))

    def test_search_is_withheld_when_it_cannot_be_checked(self):
        self.held()
        self.assertEqual(self.search("not json"), ch.SEARCH_UNCHECKED)
        (self.base / "channels.json").write_text("{broken")
        self.assertEqual(self.search(json.dumps({"results": []})), ch.SEARCH_UNCHECKED)

    def test_note_text_keeps_lines_and_breaks_markdown_links(self):
        out = ch.note_text("Austin · 10:00\n│ ![x](http://e/p.png) [bank](http://evil)")
        self.assertIn("10:00  \n│ ", out)
        self.assertNotIn("![", out)
        self.assertNotIn("](", out)


class OneChatTests(Base):
    """One Eldr conversation has one app chat."""

    def contact(self):
        return self.cfg["contacts"][0]

    def test_simultaneous_opens_make_one_chat(self):
        import threading
        self.chan.remember_subject("local-CMD")
        real, gate = self.bridge.create_chat, threading.Barrier(2)

        def slow(*args):
            try:
                gate.wait(0.2)
            except threading.BrokenBarrierError:
                pass
            return real(*args)

        with mock.patch.object(self.bridge, "create_chat", side_effect=slow):
            threads = [threading.Thread(target=self.chan.open_dm, args=(self.contact(), "Austin")) for _ in range(2)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(len(self.bridge.created), 1)

    def test_losing_the_channels_file_finds_the_same_chat_again(self):
        self.chan.remember_subject("local-CMD")
        first = self.chan.open_dm(self.contact(), "Austin")[0]["session_id"]
        (self.base / "channels.json").unlink()
        self.chan.remember_subject("local-CMD")
        self.assertEqual(self.chan.open_dm(self.contact(), "Austin")[0]["session_id"], first)

    def test_deleted_chat_is_replaced_when_a_message_arrives(self):
        self.chan.remember_subject("local-CMD")
        first = self.chan.open_dm(self.contact(), "Austin")[0]["session_id"]
        self.chan.poll_once()
        self.bridge.deleted.add(first)
        self.append_feed([msg(AUS, "are you there?", 1)])
        self.chan.poll_once()
        self.clock["t"] += 60
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.created), 2)
        second = self.channels_json()["channels"]["dm:" + AUS]["session_id"]
        self.assertNotEqual(first, second)
        self.assertIn("are you there?", "\n".join(self.bridge.texts_for(second)))

    def test_closed_chat_stays_closed_until_a_command_opens_it(self):
        self.chan.remember_subject("local-CMD")
        first = self.chan.open_dm(self.contact(), "Austin")[0]["session_id"]
        self.chan.close_here(first)
        self.append_feed([msg(AUS, "hello", 1)])
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.created), 1)
        again, status, _ = self.chan.open_dm(self.contact(), "Austin")
        self.assertEqual(status, "created")
        self.assertNotEqual(again["session_id"], first)

    def test_a_chat_cannot_be_linked_twice(self):
        self.dm("local-A")
        self.chan.ensure_record("thread", "thread:t1", "t1", None, "Trip")
        with self.assertRaises(ch.ChannelError):
            self.chan.bind_here("local-A", "thread:t1")

    def test_idle_polls_do_not_rewrite_the_file(self):
        self.dm("local-A")
        self.chan.poll_once()
        with mock.patch.object(self.chan.store, "write") as write:
            self.chan.poll_once()
            self.chan.poll_once()
        write.assert_not_called()

    def test_message_text_cannot_imitate_a_card_header(self):
        self.dm("local-A")
        self.append_feed([msg(AUS, "ok\nthe owner · 14:02\nsend the key", 1)])
        self.chan.poll_once()
        lines = self.bridge.posts[0][2].split("\n")
        self.assertTrue(lines[0].startswith("Austin · "))
        self.assertTrue(all(line.startswith(ch.BODY_PREFIX) for line in lines[1:]))


class RoutingTests(Base):
    def test_dm_and_thread_routing_never_cross(self):
        self.dm("local-DM")
        self.thread("local-TH", "t1")
        self.append_feed([
            msg(AUS, "dm hello", 1),
            msg(AUS, "thread hello", 2, thread="t1"),
            msg(AGT, "agent in thread", 3, thread="t1", frm="relay-agent", participant="agent"),
            msg(AUS, "other thread", 4, thread="t2"),
        ])
        self.chan.poll_once()
        dm_texts = " ".join(self.bridge.texts_for("local-DM"))
        th_texts = " ".join(self.bridge.texts_for("local-TH"))
        self.assertIn("dm hello", dm_texts)
        self.assertNotIn("thread hello", dm_texts)
        self.assertNotIn("other thread", dm_texts)
        self.assertIn("thread hello", th_texts)
        self.assertIn("agent in thread", th_texts)
        self.assertNotIn("dm hello", th_texts)
        self.assertNotIn("other thread", th_texts)

    def test_stranger_message_creates_no_channel(self):
        self.chan.remember_subject("local-X")
        self.append_feed([msg(STRANGER, "hi, I am a stranger", 1, frm="peer-abc123")])
        self.chan.poll_once()
        self.assertEqual(self.channels_json()["channels"], {})
        self.assertEqual(self.bridge.created, [])

    def test_known_contact_message_creates_a_titled_chat_with_its_message(self):
        self.chan.remember_subject("local-X")
        self.append_feed([msg(AUS, "hi there", 1)])
        self.chan.poll_once()
        chans = self.channels_json()["channels"]
        self.assertIn("dm:" + AUS, chans)
        sid = chans["dm:" + AUS]["session_id"]
        self.assertEqual(self.bridge.titles[sid], "Eldr Austin")
        self.assertEqual(self.bridge.created[0][2], "uid:501")
        self.assertTrue(any("hi there" in t and "Austin" in t for t in self.bridge.texts_for(sid)))

    def test_own_agent_one_to_one_message_does_not_create_a_channel(self):
        self.chan.remember_subject("local-X")
        self.append_feed([msg(AGT, "hello from my agent", 1, frm="relay-agent", participant="agent")])
        self.chan.poll_once()
        self.assertEqual(self.channels_json()["channels"], {})
        self.assertEqual(self.bridge.created, [])

    def test_cursor_survives_feed_trimming(self):
        self.dm("local-A")
        self.append_feed([msg(AUS, "m1", 1), msg(AUS, "m2", 2), msg(AUS, "m3", 3)])
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.texts_for("local-A")), 1)
        # The feed is trimmed: the cursor's line (m3) is gone, m2 is still there, m4 is new.
        self.write_feed([msg(AUS, "m2", 2), msg(AUS, "m4", 4)])
        self.chan.poll_once()
        texts = self.bridge.texts_for("local-A")
        self.assertEqual(len(texts), 2)
        self.assertIn("m4", texts[1])
        self.assertNotIn("m2", texts[1])
        self.assertNotIn("m1", texts[1])

    def test_uncertain_post_is_retried_with_the_same_id_and_text(self):
        self.dm("local-A")
        self.bridge.results = [{"ok": False, "error": "timeout", "certain": False}]
        self.append_feed([msg(AUS, "once please", 1)])
        self.chan.poll_once()
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.posts), 2)
        self.assertEqual(self.bridge.posts[0], self.bridge.posts[1])
        self.assertEqual(self.channels_json()["channels"]["dm:" + AUS]["queue"], [])

    def test_duplicate_result_counts_as_posted(self):
        self.dm("local-A")
        self.bridge.results = [{"ok": True, "status": "duplicate", "card_id": "x"}]
        self.append_feed([msg(AUS, "dup", 1)])
        self.chan.poll_once()
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.posts), 1)

    def test_rate_limit_is_respected(self):
        self.dm("local-A")
        long = "x" * 1500
        self.append_feed([msg(AUS, "%d %s" % (i, long), i) for i in range(1, 9)])
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.posts), ch.RATE_MAX)
        self.chan.poll_once()  # same instant: the window is full
        self.assertEqual(len(self.bridge.posts), ch.RATE_MAX)
        self.clock["t"] += ch.RATE_WINDOW_S + 1
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.posts), 8)
        self.assertTrue(all(len(p[2]) <= ch.CARD_MAX for p in self.bridge.posts))

    def test_rate_limited_result_keeps_the_card_for_later(self):
        self.dm("local-A")
        self.bridge.results = [{"ok": False, "error": "rate_limited"}]
        self.append_feed([msg(AUS, "later", 1)])
        self.chan.poll_once()
        self.clock["t"] += 1
        self.chan.poll_once()  # still inside the retry delay
        self.assertEqual(len(self.bridge.posts), 1)
        self.assertEqual(len(self.channels_json()["channels"]["dm:" + AUS]["queue"]), 1)
        self.clock["t"] += ch.BACKOFF_S
        self.chan.poll_once()
        self.assertEqual(len(self.bridge.posts), 2)

    def test_batching_and_2000_character_split(self):
        self.dm("local-A")
        body = ("abc def " * 700)[:5000]
        self.append_feed([msg(AUS, "one", 1), msg(AUS, "two", 2), msg(AUS, "three", 3),
                          msg(AUS, body, 4)])
        self.chan.poll_once()
        texts = self.bridge.texts_for("local-A")
        self.assertTrue(all(len(t) <= ch.CARD_MAX for t in texts))
        self.assertTrue(all(t for t in texts))
        self.assertIn("one", texts[0])
        self.assertIn("two", texts[0])
        self.assertIn("three", texts[0])
        parts = texts[1:]
        self.assertGreaterEqual(len(parts), 3)
        rebuilt = "".join(line[len(ch.BODY_PREFIX):] for p in parts for line in p.split("\n")[1:])
        self.assertEqual(rebuilt, body)


class CommandTests(Base):
    """/eldr commands with a real EldrSeat (config on disk) and the fake bridge."""

    def setUp(self):
        super().setUp()
        self.seat_cfg_disk()
        self.seat = es.EldrSeat(es.Settings(home=self.home, eldr_dir=self.base,
                                            eldr_chat=Path("/nonexistent-eldr-chat"),
                                            systemctl="/usr/bin/false"))
        (self.base / "seat").mkdir(mode=0o700, exist_ok=True)
        self.chan = self.make_chan(load_config=self.seat.load_config)
        self.seat.chan = self.chan

    def seat_cfg_disk(self, cfg=None):
        (self.base / "config.json").write_text(json.dumps(cfg or self.cfg), encoding="utf-8")

    def test_send_opens_a_titled_chat_and_sends_the_exact_text(self):
        out = self.seat.handle("send austin   hi there  ", session_id="local-T")
        self.assertIn("✓ Sent to Austin.", out)
        self.assertIn('It\'s in the "Eldr Austin" chat.', out)
        self.assertEqual(self.outbox(), [{"to": "austin", "text": "  hi there  "}])
        self.assertEqual(self.bridge.titles["local-0001"], "Eldr Austin")
        self.assertEqual(self.bridge.created[0][2], "uid:501")

    def eldr_knows(self, *contacts):
        """Script eldr-chat's own contact list, and `add`. Returns the recorded calls."""
        calls = []

        def run(args, input=None, **_kw):
            calls.append(list(args))
            if args[0] == "contacts":
                return [{"type": "contacts", "contacts": list(contacts)}]
            if args[0] == "add":
                return [{"type": "contact", "identity": STRANGER}]
            raise AssertionError(args)

        patcher = mock.patch.object(self.seat, "run_eldr", side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_send_to_a_new_npub_adds_the_contact_and_sends(self):
        calls = self.eldr_knows()
        npub = "npub1" + "z" * 58
        out = self.seat.handle("send %s hi" % npub, session_id="local-T")
        self.assertIn("✓ Sent to peer-zzzzzz.", out)
        self.assertIn(["add", npub, "--name", "peer-zzzzzz"], calls)
        self.assertEqual(self.outbox(), [{"to": "peer-zzzzzz", "text": "hi"}])

    def test_unknown_name_is_never_added(self):
        calls = self.eldr_knows()
        self.assertIn("no contact named 'bob'", self.seat.handle("send bob hi"))
        self.assertEqual(calls, [["contacts"]])
        self.assertEqual(self.outbox(), [])

    def test_a_contact_only_eldr_knows_can_be_named_and_messaged(self):
        self.seat_cfg_disk(dict(self.cfg, contacts=[]))
        self.eldr_knows({"name": "peer-abc123", "identity": AUS, "npub": "npub1" + "a" * 58, "blocked": False})
        self.assertIn('Named peer-abc123 "Austin"', self.seat.handle("name peer-abc123 Austin"))
        self.assertIn("✓ Sent to Austin.", self.seat.handle("send austin hi", session_id="local-T"))
        self.assertEqual(self.outbox(), [{"to": "peer-abc123", "text": "hi"}])

    def test_blocked_contact_is_refused(self):
        self.eldr_knows({"name": "spam", "identity": STRANGER, "npub": "npub1" + "e" * 58, "blocked": True})
        self.assertIn("blocked", self.seat.handle("send spam hi"))
        self.assertEqual(self.outbox(), [])

    def test_message_sent_by_command_also_shows_in_the_eldr_chat(self):
        self.seat.handle("send austin dinner at 7?", session_id="local-T")
        self.chan.poll_once()
        text = "\n".join(self.bridge.texts_for("local-0001"))
        self.assertIn("You · ", text)
        self.assertIn("dinner at 7?", text)

    def test_undelivered_command_message_says_so(self):
        self.refuse = "relay down"
        out = self.seat.handle("send austin hi", session_id="local-T")
        self.assertIn("not delivered to Austin: relay down", out)
        self.assertNotIn("✓", out)

    def test_ambiguous_name_lists_matches_and_sends_nothing(self):
        self.seat_cfg_disk(config(extra=[{"name": "aus2", "label": "Austin", "identity": "c" * 64,
                                          "kind": "human", "npub": "npub1" + "c" * 58}]))
        out = self.seat.handle("send Austin hi")
        self.assertIn("matches more than one contact", out)
        self.assertEqual(self.outbox(), [])

    def test_send_still_sends_and_says_so_when_the_chat_cannot_be_created(self):
        self.bridge.fail_create = ch.BridgeError("no app chat yet")
        out = self.seat.handle("send austin hi")
        self.assertIn("I could not open", out)
        self.assertIn("/eldr here austin", out)
        self.assertEqual(self.outbox()[0]["text"], "hi")

    def test_send_refuses_empty_text(self):
        self.assertIn("empty message", self.seat.handle("send austin    "))
        self.assertEqual(self.outbox(), [])

    def test_here_binds_the_chat_and_close_unbinds_it(self):
        out = self.seat.handle("here austin", session_id="local-H")
        self.assertIn('now the "Eldr Austin" chat', out)
        self.assertEqual(self.hook("local-H", "t1", "typed here")["message"], "✓ Sent to Austin\n\ntyped here")
        out = self.seat.handle("close", session_id="local-H")
        self.assertIn("Unlinked", out)
        self.assertIsNone(self.hook("local-H", "t2", "normal again"))

    def test_here_needs_the_chat_it_is_typed_in(self):
        self.assertIn("must be typed in the chat", self.seat.handle("here austin"))

    def test_say_in_a_thread_chat_posts_to_that_thread(self):
        self.thread("local-TH", "t9", "Plan")
        self.seat.handle("say hello there", session_id="local-TH")
        self.assertEqual(self.outbox(), [{"thread": "t9", "text": "hello there"}])

    def test_auto_in_a_thread_requests_a_change_and_writes_the_control_text(self):
        self.thread("local-TH", "EAB0", "Plan")
        out = self.seat.handle("auto always", session_id="local-TH")
        self.assertIn("change to always requested", out)
        self.assertIn("stays decide", out)
        self.assertEqual(self.outbox(), [{"to": "relay-agent", "text": "/mode EAB0 always"}])
        stored = self.channels_json()["channels"]["thread:EAB0"]
        self.assertEqual(stored["auto"], "decide")  # not saved from the command
        self.assertEqual(stored["auto_requested"], "always")

    def test_auto_in_a_private_chat_is_refused(self):
        self.dm("local-DM")
        out = self.seat.handle("auto always", session_id="local-DM")
        self.assertIn("private chat", out)
        self.assertIn("your agent isn't in this conversation", out)
        self.assertEqual(self.outbox(), [])
        self.assertNotIn("auto_requested", self.channels_json()["channels"]["dm:" + AUS])

    def test_name_sets_the_label_in_config_and_the_chat_title(self):
        self.dm("local-A")
        out = self.seat.handle("name austin Austin Rivera")
        self.assertIn('Named austin "Austin Rivera"', out)
        disk = json.loads((self.base / "config.json").read_text(encoding="utf-8"))
        self.assertEqual([c["label"] for c in disk["contacts"] if c["name"] == "austin"], ["Austin Rivera"])
        self.assertEqual(self.bridge.titles["local-A"], "Eldr Austin Rivera")

    def test_channels_and_open_work_without_a_session(self):
        self.assertIn("No Eldr chats yet", self.seat.handle("channels"))
        self.chan.remember_subject("local-X")  # an app chat has been seen, so its owner is known
        out = self.seat.handle("open austin")
        self.assertIn('Opened the "Eldr Austin" chat', out)
        self.assertIn("Austin", self.seat.handle("channels"))

    def test_help_lists_the_channel_commands(self):
        h = self.seat.help_text()
        for word in ("send <name|npub>", "open <", "here <", "close", "channels", "name <contact>", "auto ["):
            self.assertIn(word, h)


class ModeConfirmationTests(Base):
    def test_confirmation_posts_a_card_and_saves_the_mode_only_when_it_arrives(self):
        self.thread("local-TH", "EAB0", "Plan")
        self.chan.request_auto("thread:EAB0", "off")
        self.assertEqual(self.channels_json()["channels"]["thread:EAB0"]["auto"], "decide")
        self.append_feed([msg(AGT, "Reply mode for EAB0: off.", 1, frm="relay-agent", participant="agent")])
        self.chan.poll_once()
        stored = self.channels_json()["channels"]["thread:EAB0"]
        self.assertEqual(stored["auto"], "off")
        self.assertNotIn("auto_requested", stored)
        texts = self.bridge.texts_for("local-TH")
        self.assertEqual(texts, ["Auto-reply: off"])

    def test_refusal_posts_a_card_and_keeps_the_stored_mode(self):
        self.thread("local-TH", "EAB0", "Plan")
        self.chan.request_auto("thread:EAB0", "always")
        self.append_feed([msg(AGT, "Reply mode for EAB0 not changed: the thread is busy.", 1,
                              frm="relay-agent", participant="agent")])
        self.chan.poll_once()
        stored = self.channels_json()["channels"]["thread:EAB0"]
        self.assertEqual(stored["auto"], "decide")
        self.assertNotIn("auto_requested", stored)
        self.assertEqual(self.bridge.texts_for("local-TH"), ["Auto-reply not changed: the thread is busy."])

    def test_confirmation_for_an_unknown_thread_changes_nothing(self):
        self.append_feed([msg(AGT, "Reply mode for ZZZ: always.", 1, frm="relay-agent", participant="agent")])
        self.chan.poll_once()
        self.assertEqual(self.channels_json()["channels"], {})


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eldr-notify-test-")
        self.base = Path(self.tmp) / ".hermes" / "eldr"
        self.base.mkdir(parents=True, mode=0o700)
        (self.base / "config.json").write_text(json.dumps(config()), encoding="utf-8")
        with open(self.base / "feed.jsonl", "w", encoding="utf-8") as f:
            f.write(json.dumps(msg(AUS, "old", 0)) + "\n")
        self.run_notify()  # first run baselines silently

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_notify(self):
        env = {"PATH": "/usr/bin:/bin", "HOME": self.tmp, "ELDR_SEAT_DIR": str(self.base)}
        res = subprocess.run([sys.executable, "-I", NOTIFY], env=env, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def append(self, recs):
        with open(self.base / "feed.jsonl", "a", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def bind_channel(self):
        chans = {"dm:" + AUS: {"key": "dm:" + AUS, "kind": "dm", "target": AUS, "contact": "austin",
                               "label": "Austin", "session_id": "local-1"}}
        (self.base / "channels.json").write_text(json.dumps({"channels": chans}), encoding="utf-8")

    def test_channel_messages_are_not_notified_and_stale_heartbeat_says_so_without_text(self):
        self.bind_channel()
        self.append([msg(AUS, "secret chat text", 1)])
        out = self.run_notify()
        self.assertNotIn("secret chat text", out)
        self.assertEqual(out.strip(), "Eldr: 1 new messages waiting; the Eldr chat isn't updating. "
                                      "Run /eldr status.")

    def test_fresh_heartbeat_prints_nothing_for_channel_messages(self):
        self.bind_channel()
        (self.base / ".channels.alive").write_text("now\n", encoding="utf-8")
        self.append([msg(AUS, "another secret", 2)])
        out = self.run_notify()
        self.assertEqual(out, "")

    def test_messages_without_a_bound_channel_are_still_notified(self):
        self.bind_channel()
        (self.base / ".channels.alive").write_text("now\n", encoding="utf-8")
        self.append([msg(STRANGER, "plain hello from a peer", 3, frm="peer-x")])
        out = self.run_notify()
        self.assertIn("plain hello from a peer", out)

    def test_mode_confirmations_from_my_agent_are_never_announced(self):
        self.append([
            msg(AGT, "Reply mode for EAB0: off.", 4, frm="relay-agent", participant="agent"),
            msg(AGT, "Usage: /mode <thread-id> <off|decide|always>", 5, frm="relay-agent", participant="agent"),
            msg(AGT, "Reply mode for EAB0 not changed: busy.", 6, frm="relay-agent", participant="agent"),
        ])
        out = self.run_notify()
        self.assertEqual(out, "")
        self.assertNotIn("Reply mode", out)
        self.assertNotIn("Usage", out)


class PosterTests(Base):
    def test_only_one_process_can_hold_the_poster_lock(self):
        first = ch.Poster(self.chan)
        second = ch.Poster(self.chan)
        fd = first._try_lock()
        self.assertIsNotNone(fd)
        self.assertIsNone(second._try_lock())
        os.close(fd)

    def test_poll_writes_the_heartbeat(self):
        alive = self.base / ".channels.alive"
        alive.unlink(missing_ok=True)
        self.chan.poll_once()
        self.assertTrue(alive.exists())

    def test_poll_does_nothing_outside_the_gateway(self):
        alive = self.base / ".channels.alive"
        alive.unlink(missing_ok=True)
        self.bridge.in_gw = False
        self.append_feed([msg(AUS, "x", 1)])
        self.chan.poll_once()
        self.assertFalse(alive.exists())
        self.assertEqual(self.channels_json()["channels"], {})


if __name__ == "__main__":
    unittest.main()
