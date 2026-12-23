# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the /eldr seat. Stdlib unittest only; uses tests/fake-eldr-chat and
tests/fake-systemctl, never the real eldr-chat or systemd.

Run:  python3 -m unittest discover -s tests -p 'test_*.py' -v      (from the plugin dir)
"""

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
sys.path.insert(0, PLUGIN)

import eldr_seat as es  # noqa: E402

FAKE_CHAT = os.path.join(HERE, "fake-eldr-chat")
FAKE_SYSTEMCTL = os.path.join(HERE, "fake-systemctl")

HUMAN_LINK = "pqrc:add?npub=npub1" + "a" * 58 + "&relay=wss://relay.example"
AGENT_NPUB = "npub1" + "b" * 58
AGENT_LINK = "pqrc:add?npub=npub1" + "c" * 58 + "&relay=wss://relay.example"


class SeatTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eldr-seat-test-")
        self.home = Path(self.tmp) / "home"
        self.home.mkdir()
        self.settings = es.Settings(
            home=self.home,
            eldr_dir=self.home / ".hermes" / "eldr",
            eldr_chat=Path(FAKE_CHAT),
            systemctl=FAKE_SYSTEMCTL,
        )
        self.seat = es.EldrSeat(self.settings)
        self.sys_log = os.path.join(self.tmp, "systemctl.log")
        self.unit_state = os.path.join(self.tmp, "unit.state")
        self._env = mock.patch.dict(os.environ, {
            "FAKE_SYSTEMCTL_LOG": self.sys_log,
            "FAKE_SYSTEMCTL_STATE": self.unit_state,
        })
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    @property
    def seat_dir(self):
        return self.settings.eldr_dir / "seat"

    @property
    def passphrase(self):
        return (self.settings.eldr_dir / "seat.passphrase").read_text(encoding="utf-8")

    def cmd(self, raw):
        return self.seat.handle(raw)

    def setup_seat(self, name=None):
        out = self.cmd("setup" + (" " + name if name else ""))
        self.assertIn("Eldr seat created", out, out)
        return out

    def set_unit(self, state):
        with open(self.unit_state, "w", encoding="utf-8") as f:
            f.write(state)

    def unit_state_value(self):
        with open(self.unit_state, encoding="utf-8") as f:
            return f.read().strip()

    def systemctl_calls(self):
        if not os.path.exists(self.sys_log):
            return []
        with open(self.sys_log, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def chat_calls(self):
        """argv of every fake eldr-chat call, with the --json/--state prefix removed."""
        path = self.seat_dir / "fake-argv.log"
        if not path.exists():
            return []
        calls = []
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            calls.append((rec["ts"], rec["argv"][3:]))
        return calls

    def fake_state(self):
        return json.loads((self.seat_dir / "fake-state.json").read_text(encoding="utf-8"))

    def config(self):
        return json.loads((self.settings.eldr_dir / "config.json").read_text(encoding="utf-8"))

    def control(self, **kw):
        (self.seat_dir / "fake-control.json").write_text(json.dumps(kw), encoding="utf-8")

    def outbox_files(self):
        d = self.settings.eldr_dir / "outbox"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    def write_feed(self, records):
        path = self.settings.eldr_dir / "feed.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")


class SetupTests(SeatTestCase):
    def test_setup_creates_passphrase_mode_600_and_never_prints_it(self):
        out = self.setup_seat()
        mode = stat.S_IMODE(os.stat(self.settings.eldr_dir / "seat.passphrase").st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.settings.eldr_dir).st_mode), 0o700)
        self.assertGreaterEqual(len(self.passphrase), 40)
        self.assertNotIn(self.passphrase, out)
        self.assertIn("identity:", out)
        self.assertIn("pqrc:add?npub=", out)
        self.assertIn("/eldr pair-agent", out)
        self.assertIn("/eldr card", out)
        # setup ends with enable --now, as the spec says
        self.assertIn(["--user", "enable", "--now", "eldr-seat"], [c["argv"] for c in self.systemctl_calls()])
        cfg = self.config()
        self.assertEqual(cfg["seat_name"], "owner")
        self.assertRegex(cfg["seat_identity"], r"^[0-9a-f]{64}$")
        self.assertNotIn(self.passphrase, json.dumps(cfg))

    def test_setup_refuses_to_overwrite_an_existing_seat(self):
        self.setup_seat()
        before = self.passphrase
        out = self.cmd("setup")
        self.assertIn("already exists; not overwriting", out)
        self.assertEqual(self.passphrase, before)
        inits = [c for _, c in self.chat_calls() if c and c[0] == "init"]
        self.assertEqual(len(inits), 1, "init must run only once")
        self.assertNotIn(before, out)

    def test_setup_refuses_when_only_a_passphrase_is_left(self):
        self.settings.eldr_dir.mkdir(parents=True)
        (self.settings.eldr_dir / "seat.passphrase").write_text("left-over", encoding="utf-8")
        out = self.cmd("setup")
        self.assertIn("already exists", out)
        self.assertEqual(self.passphrase, "left-over")
        self.assertEqual(self.chat_calls(), [])

    def test_setup_reports_when_eldr_chat_init_fails(self):
        failing = Path(self.tmp) / "failing-eldr-chat"
        failing.write_text("#!/bin/sh\necho '{\"type\":\"error\",\"error\":\"boom\"}'\nexit 1\n",
                           encoding="utf-8")
        failing.chmod(0o755)
        self.settings.eldr_chat = failing
        out = self.cmd("setup")
        self.assertIn("eldr: eldr-chat init failed (exit 1): boom", out)
        self.assertIn("Setup did not finish", out)
        self.assertNotIn(self.passphrase, out)


class PauseTests(SeatTestCase):
    def test_pair_agent_sponsors_for_7_days_inside_a_paused_listener(self):
        self.setup_seat()
        self.set_unit("active")
        if os.path.exists(self.sys_log):
            os.remove(self.sys_log)  # only the calls made by pair-agent
        out = self.cmd("pair-agent " + AGENT_NPUB + " --name relay-agent")
        self.assertIn("Paired agent relay-agent", out)
        self.assertIn("sponsored until", out)

        calls = self.systemctl_calls()
        verbs = [c["argv"][1:] for c in calls]
        self.assertEqual(verbs, [["is-active", "eldr-seat"], ["stop", "eldr-seat"], ["start", "eldr-seat"]])

        # The sponsor call sits between stop and start, and asks for 7 days.
        stop_ts = calls[1]["ts"]
        start_ts = calls[2]["ts"]
        sponsor = [(ts, c) for ts, c in self.chat_calls() if c and c[0] == "sponsor"]
        self.assertEqual(len(sponsor), 1)
        ts, argv = sponsor[0]
        self.assertGreater(ts, stop_ts)
        self.assertLess(ts, start_ts)
        self.assertEqual(argv[argv.index("--days") + 1], "7")
        self.assertEqual(argv[argv.index("--label") + 1], "the owner's relay agent")
        self.assertEqual(self.systemctl_calls()[-1]["argv"][1:], ["start", "eldr-seat"])
        self.assertEqual(self.unit_state_value(), "active")

        cfg = self.config()
        self.assertEqual(cfg["agent_name"], "relay-agent")
        self.assertRegex(cfg["agent_identity"], r"^[0-9a-f]{64}$")
        self.assertIn(cfg["agent_identity"], out)

    def test_inactive_listener_is_not_stopped_or_started_by_pair_agent(self):
        self.setup_seat()
        self.set_unit("inactive")
        self.cmd("pair-agent " + AGENT_NPUB)
        verbs = [c["argv"][1:] for c in self.systemctl_calls()]
        self.assertNotIn(["stop", "eldr-seat"], verbs)
        self.assertNotIn(["start", "eldr-seat"], verbs)
        self.assertEqual(self.unit_state_value(), "inactive")

    def test_pair_agent_warns_when_listener_does_not_restart(self):
        self.setup_seat()
        self.set_unit("active")
        with mock.patch.dict(os.environ, {"FAKE_SYSTEMCTL_FAIL_ON": "start"}):
            out = self.cmd("pair-agent " + AGENT_NPUB)
        self.assertIn("Paired agent", out)
        self.assertIn("WARNING: eldr-seat did not restart", out)

class CardAndContactTests(SeatTestCase):
    def test_card_format_without_agent(self):
        self.setup_seat()
        out = self.cmd("card")
        lines = out.split("\n")
        self.assertIn("ELDR-CARD v1", lines)
        block = out[out.index("ELDR-CARD v1"):].split("\n")
        self.assertEqual(block[0], "ELDR-CARD v1")
        self.assertTrue(block[1].startswith("human: pqrc:add?npub=npub1"), block)
        self.assertEqual(len(block), 2, "no agent line before an agent is paired")
        self.assertIn("has no agent yet", out)

    def test_card_format_with_agent(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB)
        out = self.cmd("card")
        block = out[out.index("ELDR-CARD v1"):].split("\n")
        self.assertEqual(block[0], "ELDR-CARD v1")
        self.assertRegex(block[1], r"^human: pqrc:add\?npub=npub1\S+&relay=\S+$")
        self.assertEqual(block[2], "agent-npub: " + AGENT_NPUB)
        self.assertEqual(len(block), 3)

    def test_add_card_parses_into_two_contacts(self):
        self.setup_seat()
        card = "ELDR-CARD v1\nhuman: %s\nagent-npub: %s\n" % (HUMAN_LINK, AGENT_NPUB)
        out = self.cmd("add " + card + "--name austin")
        contacts = self.fake_state()["contacts"]
        self.assertIn("austin", contacts)
        self.assertIn("austin-agent", contacts)
        self.assertEqual(contacts["austin"]["npub"], HUMAN_LINK.split("npub=")[1].split("&")[0])
        self.assertEqual(contacts["austin-agent"]["npub"], AGENT_NPUB)

        cfg = self.config()
        names = {c["name"]: c["kind"] for c in cfg["contacts"]}
        self.assertEqual(names, {"austin": "human", "austin-agent": "agent"})

        self.assertIn("Safety code for austin:", out)
        self.assertIn("Safety code for austin-agent:", out)
        self.assertIn("compare this code with austin by voice or Signal", out)
        self.assertIn("compare this code with austin-agent by voice or Signal", out)
        safety = [c for _, c in self.chat_calls() if c[:2] == ["contact", "safety"]]
        self.assertEqual(safety, [["contact", "safety", "austin"], ["contact", "safety", "austin-agent"]])

    def test_add_single_link_uses_default_name_austin(self):
        self.setup_seat()
        out = self.cmd("add " + HUMAN_LINK)
        self.assertIn("Added austin", out)
        self.assertIn("austin", self.fake_state()["contacts"])

    def test_add_rejects_a_malformed_link_before_calling_eldr_chat(self):
        self.setup_seat()
        before = len(self.chat_calls())
        out = self.cmd("add not-a-link")
        self.assertIn("malformed", out)
        self.assertEqual(len(self.chat_calls()), before)


class ApproveTests(SeatTestCase):
    def test_approve_registers_contact_and_shows_safety_code(self):
        self.setup_seat()
        out = self.cmd("approve " + AGENT_NPUB + " --name dana")
        self.assertIn("Approved dana", out)
        self.assertIn("Safety code for dana:", out)
        self.assertIn("dana", self.fake_state()["contacts"])
        cfg = self.config()
        self.assertEqual([c["name"] for c in cfg["contacts"]], ["dana"])
        self.assertEqual(cfg["contacts"][0]["npub"], AGENT_NPUB)
        self.assertEqual(cfg["contacts"][0]["kind"], "human")

    def test_approve_pauses_and_restores_the_listener(self):
        self.setup_seat()
        self.set_unit("active")
        if os.path.exists(self.sys_log):
            os.remove(self.sys_log)  # only the calls made by approve
        out = self.cmd("approve " + AGENT_NPUB + " --name dana")
        self.assertIn("Approved dana", out)
        verbs = [c["argv"][1:] for c in self.systemctl_calls()]
        self.assertEqual(verbs, [["is-active", "eldr-seat"], ["stop", "eldr-seat"],
                                 ["start", "eldr-seat"]])
        self.assertEqual(self.unit_state_value(), "active")
        accept = [c for ts, c in self.chat_calls() if c and c[0] == "accept"]
        self.assertEqual(accept, [[ "accept", AGENT_NPUB, "--name", "dana"]])

    def test_approve_requires_a_name(self):
        self.setup_seat()
        before = len(self.chat_calls())
        out = self.cmd("approve " + AGENT_NPUB)
        self.assertIn("eldr:", out)
        self.assertEqual(len(self.chat_calls()), before)

    def test_approve_rejects_things_that_are_not_npubs(self):
        self.setup_seat()
        before = len(self.chat_calls())
        for bad in ["not-a-link", "--name dana"]:
            out = self.cmd("approve %s --name dana" % bad if bad != "--name dana"
                           else "approve --name dana")
            self.assertIn("eldr:", out)
        self.assertEqual(len(self.chat_calls()), before)


class ThreadTests(SeatTestCase):
    def test_thread_refuses_words_that_would_read_as_flags(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB)
        before = len(self.chat_calls())
        out = self.cmd("thread --name")
        self.assertIn("cannot start with '-'", out)
        self.assertEqual(len(self.chat_calls()), before)

    def test_thread_saves_thread_id_and_group(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB)
        out = self.cmd('thread "Trip planning"')
        cfg = self.config()
        state = self.fake_state()
        tid = list(state["threads"].keys())[0]
        gid = list(state["groups"].keys())[0]
        self.assertEqual(cfg["thread_id"], tid)
        self.assertEqual(cfg["group"], gid)
        self.assertEqual(cfg["thread_title"], "Trip planning")
        self.assertIn("thread id: " + tid, out)
        # default members: the agent, then contacts (agent is in contacts too, so no duplicates)
        self.assertEqual(state["groups"][gid]["members"], [self.config()["agent_identity"]])
        guard = [c for _, c in self.chat_calls() if c[:2] == ["thread", "guard"]]
        self.assertEqual(guard, [["thread", "guard", tid, "12"]])

    def test_thread_without_contacts_says_so(self):
        self.setup_seat()
        out = self.cmd("thread Trip")
        self.assertIn("no members", out)


class SayAndTaskTests(SeatTestCase):
    def test_say_writes_exactly_one_outbox_file_mode_600(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB)
        self.cmd('thread "Trip"')
        out = self.cmd("say Hello there, Austin!")
        self.assertIn("sent to thread Trip (delivery is asynchronous", out)
        files = self.outbox_files()
        self.assertEqual(len(files), 1, files)
        self.assertTrue(files[0].endswith(".json"), files)
        path = self.settings.eldr_dir / "outbox" / files[0]
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload, {"thread": self.config()["thread_id"], "text": "Hello there, Austin!"})
        self.assertNotIn(self.passphrase, path.read_text(encoding="utf-8"))

    def test_say_refuses_without_a_thread(self):
        self.setup_seat()
        out = self.cmd("say hello")
        self.assertIn("no thread yet", out)
        self.assertEqual(self.outbox_files(), [])

    def test_say_refuses_empty_text(self):
        self.setup_seat()
        self.cmd("use-thread abcd1234")
        out = self.cmd("say    ")
        self.assertIn("empty message", out)
        self.assertEqual(self.outbox_files(), [])

    def test_task_prefixes_the_agent_name(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB + " --name relay-agent")
        self.cmd('thread "Trip"')
        self.cmd("task book the 9am table, it's for two")
        payload = self._only_outbox_payload()
        self.assertEqual(payload["text"], "@relay-agent book the 9am table, it's for two")

    def test_pause_and_resume_texts(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB + " --name relay-agent")
        self.cmd('thread "Trip"')
        self.cmd("pause")
        self.assertEqual(self._outbox_texts()[-1], "@relay-agent STOP. Pause until I say resume.")
        self.cmd("resume")
        self.assertEqual(self._outbox_texts()[-1], "@relay-agent resume.")

    def test_task_refuses_without_an_agent(self):
        self.setup_seat()
        self.cmd('thread "Trip"')
        out = self.cmd("task hi")
        self.assertIn("no agent paired", out)

    def _only_outbox_payload(self):
        texts = self._outbox_payloads()
        self.assertEqual(len(texts), 1, texts)
        return texts[0]

    def _outbox_payloads(self):
        d = self.settings.eldr_dir / "outbox"
        return [json.loads((d / n).read_text(encoding="utf-8")) for n in self.outbox_files()]

    def _outbox_texts(self):
        return [p["text"] for p in self._outbox_payloads()]


class FeedTests(SeatTestCase):
    def test_feed_sanitizes_esc_bidi_and_line_separator_and_truncates(self):
        self.setup_seat()
        long_text = "x" * 2000
        self.write_feed([
            {"ts": "2026-12-20T10:00:00+00:00", "type": "message", "from": "Austin",
             "fromIdentity": "f" * 64, "participant": "human", "text": "red \x1b[31mALERT\x1b[0m done"},
            {"ts": "2026-12-20T10:01:00+00:00", "type": "message", "from": "Austin",
             "fromIdentity": "f" * 64, "participant": "human", "text": "rtl ‮ drow"},
            {"ts": "2026-12-20T10:02:00+00:00", "type": "message", "from": "relay-agent",
             "fromIdentity": "a" * 64, "participant": "agent", "text": "para sep\nline two"},
            {"ts": "2026-12-20T10:03:00+00:00", "type": "message", "from": "Austin",
             "fromIdentity": "f" * 64, "participant": "human", "text": long_text},
            {"ts": "2026-12-20T10:04:00+00:00", "type": "sent", "summary": "sent to austin via thread(1 reached)"},
        ])
        out = self.cmd("feed 20")
        self.assertNotIn("\x1b", out)
        self.assertNotIn("‮", out)
        self.assertNotIn(" ", out)
        self.assertIn("<U+001B>", out)
        self.assertIn("<U+202E>", out)
        self.assertIn("<U+2028>", out)
        self.assertIn("↵ line two", out)
        self.assertIn("relay-agent [AI]:", out)
        self.assertIn("Austin: red", out)
        self.assertIn("[sent to austin via thread(1 reached)]", out)
        self.assertIn(" …(truncated, 2000 chars)", out)
        shown = out.split("Austin: ")[-1]
        self.assertIn("x" * 1500, shown)
        self.assertNotIn("x" * 1501, shown)
        # Only newlines may remain as control characters in the output.
        for ch in out:
            if ch == "\n":
                continue
            cp = ord(ch)
            self.assertFalse(cp < 0x20 or 0x7F <= cp <= 0x9F, hex(cp))

    def test_feed_default_and_bounds(self):
        self.setup_seat()
        self.write_feed([{"ts": "2026-12-20T10:00:00+00:00", "type": "message", "from": "A",
                          "participant": "human", "text": "m%d" % i} for i in range(30)])
        self.assertEqual(len(self.cmd("feed").split("\n")), 20)
        self.assertEqual(len(self.cmd("feed 5").split("\n")), 5)
        self.assertEqual(len(self.cmd("feed 999").split("\n")), 30)
        self.assertIn("usage: /eldr feed", self.cmd("feed lots"))

    def test_feed_without_a_file_is_empty_not_an_error(self):
        self.setup_seat()
        self.assertEqual(self.cmd("feed"), "(no messages yet)")


class SanitizerUnitTests(unittest.TestCase):
    def test_c0_c1_del_and_bidi_are_escaped(self):
        raw = "a\x00b\x07c\x1bd\x7fe\x9bf‎g‏h⁦i⁩j؜k"
        out = es.sanitize(raw)
        self.assertEqual(out, "a<U+0000>b<U+0007>c<U+001B>d<U+007F>e<U+009B>f<U+200E>g<U+200F>h"
                              "<U+2066>i<U+2069>j<U+061C>k")

    def test_newline_becomes_return_symbol_and_plain_text_is_untouched(self):
        self.assertEqual(es.sanitize("one\ntwo"), "one↵ two")
        self.assertEqual(es.sanitize("héllo wörld ✓ 日本"), "héllo wörld ✓ 日本")

    def test_clip_message(self):
        self.assertEqual(es.clip_message("short"), "short")
        long = "y" * 1600
        shown = es.clip_message(long)
        self.assertEqual(shown, "y" * 1500 + " …(truncated, 1600 chars)")


class ErrorHandlingTests(SeatTestCase):
    def test_subprocess_error_is_reported_without_the_passphrase(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB)
        self.control(fail_on="sponsor", echo_secret=True)
        out = self.cmd("renew")
        self.assertIn("eldr: eldr-chat sponsor failed (exit 1)", out)
        self.assertIn("injected failure for sponsor", out)
        self.assertNotIn(self.passphrase, out)
        self.assertIn("<redacted>", out)

    def test_run_eldr_clips_stderr_and_redacts(self):
        self.setup_seat()
        secret = self.passphrase
        fake_proc = mock.Mock(returncode=2, stdout="", stderr=("boom " + secret + " ") + "q" * 900)
        with mock.patch.object(es.subprocess, "run", return_value=fake_proc):
            with self.assertRaises(es.EldrError) as ctx:
                self.seat.run_eldr(["whoami"])
        msg = str(ctx.exception)
        self.assertNotIn(secret, msg)
        self.assertIn("<redacted>", msg)
        self.assertLessEqual(len(msg), 200 + es.STDERR_LIMIT)

    def test_unknown_subcommand_and_help(self):
        out = self.cmd("frobnicate")
        self.assertIn("unknown subcommand 'frobnicate'", out)
        self.assertIn("pair-agent", out)
        self.assertIn("Slash commands only", self.cmd(""))

    def test_commands_before_setup_say_so(self):
        self.assertIn("no Eldr seat yet", self.cmd("status"))
        self.assertIn("no Eldr seat yet", self.cmd("card"))

    def test_missing_eldr_chat_binary_is_a_readable_error(self):
        self.settings.eldr_chat = Path(self.tmp) / "no-such-eldr-chat"
        out = self.cmd("setup")
        self.assertIn("eldr-chat is not installed yet", out)


class StatusTests(SeatTestCase):
    def test_status_reports_listener_thread_sponsorship_and_contacts(self):
        self.setup_seat()
        self.cmd("pair-agent " + AGENT_NPUB + " --name relay-agent")
        self.cmd('thread "Trip"')
        self.set_unit("active")
        self.write_feed([{"ts": "2026-12-20T10:00:00+00:00", "type": "sent", "summary": "x"}])
        out = self.cmd("status")
        self.assertIn("listener: eldr-seat active", out)
        self.assertIn("feed: 1 lines", out)
        self.assertIn("thread: Trip (", out)
        self.assertIn("agent relay-agent: sponsored until", out)
        self.assertIn("contacts: 1", out)
        self.assertEqual(self.unit_state_value(), "active")
        self.assertNotIn(self.passphrase, out)


class SecretHygieneTests(SeatTestCase):
    def test_passphrase_never_in_any_argv_or_output(self):
        """Run a whole session and check every argv the fakes recorded, every returned
        string, the config and the outbox against the passphrase."""
        outputs = []
        outputs.append(self.setup_seat())
        secret = self.passphrase
        self.set_unit("active")
        outputs.append(self.cmd("pair-agent " + AGENT_NPUB + " --name relay-agent"))
        outputs.append(self.cmd("card"))
        outputs.append(self.cmd("add " + "ELDR-CARD v1\nhuman: %s\nagent-npub: %s\n" % (HUMAN_LINK, AGENT_NPUB)))
        outputs.append(self.cmd('thread "Trip"'))
        outputs.append(self.cmd("say hello"))
        outputs.append(self.cmd("task book it"))
        outputs.append(self.cmd("status"))
        outputs.append(self.cmd("feed"))
        outputs.append(self.cmd("renew"))
        outputs.append(self.cmd("revoke"))
        outputs.append(self.cmd("invites"))
        self.control(fail_on="thread", echo_secret=True)
        outputs.append(self.cmd("thread Other"))  # injected failure that echoes the passphrase

        argv_texts = []
        for name in ("fake-argv.log",):
            p = self.seat_dir / name
            if p.exists():
                argv_texts.append(p.read_text(encoding="utf-8"))
        if os.path.exists(self.sys_log):
            with open(self.sys_log, encoding="utf-8") as f:
                argv_texts.append(f.read())
        for text in argv_texts + outputs:
            self.assertNotIn(secret, text)
        self.assertTrue(argv_texts, "the fakes should have recorded argv")
        self.assertNotIn(secret, (self.settings.eldr_dir / "config.json").read_text(encoding="utf-8"))
        for name in self.outbox_files():
            self.assertNotIn(secret, (self.settings.eldr_dir / "outbox" / name).read_text(encoding="utf-8"))


class NoLlmToolsTests(unittest.TestCase):
    def test_register_adds_the_slash_command_and_two_hooks_and_no_tools(self):
        import importlib
        plugin = importlib.import_module("eldr_seat")

        class Ctx:
            def __init__(self):
                self.commands = []
                self.hooks = []

            def register_command(self, name, handler, description="", args_hint=""):
                self.commands.append((name, handler, description))

            def register_hook(self, name, callback, **kwargs):
                self.hooks.append((name, callback))

            def __getattr__(self, attr):  # any other registration (a tool, a model hook) is a failure
                if attr.startswith("register") or attr.startswith("dispatch"):
                    raise AssertionError("eldr must not call ctx.%s" % attr)
                raise AttributeError(attr)

        ctx = Ctx()
        with mock.patch.dict(os.environ, {"ELDR_SEAT_DIR": "/nonexistent-eldr-test"}):
            plugin.register(ctx)
        self.assertEqual([c[0] for c in ctx.commands], ["eldr"])
        self.assertTrue(callable(ctx.commands[0][1]))
        # The only hook is pre_llm_call, which blocks app-chat turns bound to Eldr (channels.py).
        self.assertEqual([h[0] for h in ctx.hooks], ["pre_llm_call", "transform_tool_result"])


if __name__ == "__main__":
    unittest.main()
