#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""eldr_notify.py — Eldr watchdog for a Hermes cron job (no_agent=True).

Prints a short notification for each NEW Eldr feed event the owner should see, and
prints NOTHING when there is nothing new (the cron job then stays silent).
The feed itself is written by eldr-seat-listen (see ~/.hermes/eldr/).

Auto-approve is OFF by default (since 2026-12-22): a stranger's
message stays a pending *request* until the owner accepts it with /eldr approve. With
ELDR_AUTO_APPROVE=1, new requests are approved automatically: the watchdog stops
eldr-seat, runs `eldr-chat accept <npub> --name peer-<tail6>`, and restarts the
listener; the queued message then decrypts into the feed as a normal message.
The safety code is shown so the identity can still
be verified out of band.

Cursor: ~/.hermes/eldr/.notify.cursor keeps (sha256 of the last raw feed line, its ts).
If the feed was trimmed and the hash is gone, events with ts >= cursor are treated as
new (hash dedup still applies). First run baselines silently.

Test hooks: ELDR_SEAT_DIR, ELDR_SEAT_ELDR_CHAT, ELDR_SEAT_SYSTEMCTL, ELDR_AUTO_APPROVE.
Stdlib only.
"""

import hashlib
import json
import os
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
BASE = os.environ.get("ELDR_SEAT_DIR") or os.path.join(HOME, ".hermes", "eldr")
FEED = os.path.join(BASE, "feed.jsonl")
CONFIG = os.path.join(BASE, "config.json")
CHANNELS = os.path.join(BASE, "channels.json")  # app chats: their messages are shown in the chat
HEARTBEAT = os.path.join(BASE, ".channels.alive")  # written by the plugin's poster thread
HEARTBEAT_STALE_S = 300
CURSOR = os.path.join(BASE, ".notify.cursor")
PASSFILE = os.path.join(BASE, "seat.passphrase")
SEAT = os.path.join(BASE, "seat")
ELDR_CHAT = os.environ.get("ELDR_SEAT_ELDR_CHAT") or os.path.join(HOME, ".local", "bin", "eldr-chat")
SYSTEMCTL = os.environ.get("ELDR_SEAT_SYSTEMCTL") or "systemctl"
UNIT = "eldr-seat"
AUTO_APPROVE = os.environ.get("ELDR_AUTO_APPROVE", "0") == "1"

NOTIFY_TYPES = ("message", "request", "group-invite", "quarantined", "violation")
MAX_EVENTS = 10
MAX_APPROVE_PER_RUN = 5
TEXT_LIMIT = 500

# Same rules as the eldr plugin's sanitize(): peer text must stay on one screen.
_BIDI_AND_LINE_SEPS = frozenset(
    [0x200E, 0x200F, 0x2028, 0x2029]
    + list(range(0x202A, 0x202F))
    + list(range(0x2066, 0x206A))
)


def sanitize(text):
    out = []
    for ch in text:
        cp = ord(ch)
        if ch == "\n":
            out.append("↵ ")
        elif cp < 0x20 or 0x7F <= cp <= 0x9F or cp in _BIDI_AND_LINE_SEPS:
            out.append("<U+%04X>" % cp)
        else:
            out.append(ch)
    return "".join(out)


def load_json_dict(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def label_for(rec, cfg):
    """Display name for the sender: known contact, else truncated identity."""
    ident = str(rec.get("fromIdentity", ""))
    for c in cfg.get("contacts", []):
        if c.get("identity") == ident:
            return str(c.get("name") or ident[:12])
    who = str(rec.get("from", ""))
    return who if who else ident[:12] or "unknown"


def thread_note(rec, cfg):
    if rec.get("thread") and rec.get("thread") == cfg.get("thread_id"):
        title = str(cfg.get("thread_title") or "")
        return " (in '%s')" % title[:80] if title else ""
    return ""


def format_event(rec, cfg):
    t = rec.get("type")
    if t == "message":
        who = label_for(rec, cfg)
        ai = " [AI]" if str(rec.get("participant", "")) == "agent" else ""
        text = sanitize(str(rec.get("text", "")))[:TEXT_LIMIT]
        return "Eldr — new message from %s%s%s:\n%s" % (who, ai, thread_note(rec, cfg), text)
    if t == "request":
        return "Eldr — %s" % sanitize(str(rec.get("summary", "message request")))
    # group-invite / quarantined / violation
    note = " (handle: /eldr invites, /eldr accept <group>)" if t == "group-invite" else ""
    return "Eldr — %s%s" % (sanitize(str(rec.get("summary", t))), note)


# ---- auto-approve (mirrors the plugin's listener pause dance) ----

def _systemctl(*args):
    try:
        proc = subprocess.run([SYSTEMCTL, "--user"] + list(args), capture_output=True,
                              text=True, timeout=30)
        return proc.returncode, (proc.stdout or proc.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return 127, "systemctl unavailable"


def _run_eldr(args):
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", HOME),
           "ELDR_CHAT_PASSPHRASE_FILE": PASSFILE}
    proc = subprocess.run([ELDR_CHAT, "--json", "--state", SEAT] + args, capture_output=True,
                          text=True, timeout=60, env=env)
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
    return {"type": "error", "error": "no json output (exit %s)" % proc.returncode}


def auto_approve(npub):
    """Accept one pending request. Returns (ok, detail). Never leaves the listener stopped."""
    name = "peer-" + npub[-6:]
    was_active = _systemctl("is-active", UNIT)[1] == "active"
    if was_active and _systemctl("stop", UNIT)[0] != 0:
        return False, "could not stop eldr-seat"
    try:
        rec = _run_eldr(["accept", npub, "--name", name])
        if rec.get("type") != "accepted":
            return False, str(rec.get("error", "accept failed"))[:120]
        safety = _run_eldr(["contact", "safety", name])
        code = str(safety.get("code", ""))
        return True, "auto-approved as %s%s" % (name, "; safety code %s" % code if code else "")
    finally:
        if was_active and _systemctl("start", UNIT)[0] != 0:
            sys.stderr.write("eldr_notify: eldr-seat did NOT restart; run: "
                             "systemctl --user start eldr-seat\n")


CONTROL_PREFIXES = ("Reply mode for ", "Usage: /mode")


def is_agent_control(rec, agent_identity):
    """A 1:1 reply from the own agent (identity from pair-agent) to a /mode control message."""
    return (bool(agent_identity) and rec.get("type") == "message"
            and rec.get("fromIdentity") == agent_identity and not rec.get("thread")
            and not rec.get("groupID") and str(rec.get("text", "")).startswith(CONTROL_PREFIXES))


def bound_channels():
    """Channels of app chats that are linked to a chat right now (channels.json, written by the
    plugin). An unlinked channel is not shown anywhere, so its messages are still notified."""
    chans = load_json_dict(CHANNELS).get("channels")
    if not isinstance(chans, dict):
        return []
    return [c for c in chans.values() if isinstance(c, dict) and c.get("session_id")]


def channel_owns(rec, chan):
    """The same routing as the plugin's channels.record_matches (without the seat's own identity,
    which the feed never carries as a message)."""
    if chan.get("kind") == "thread":
        return rec.get("thread") == chan.get("target")
    return (chan.get("kind") == "dm" and not rec.get("thread") and not rec.get("groupID")
            and rec.get("fromIdentity") == chan.get("target"))


def heartbeat_fresh():
    """True when the plugin's poster touched its heartbeat in the last HEARTBEAT_STALE_S seconds."""
    try:
        return time.time() - os.path.getmtime(HEARTBEAT) <= HEARTBEAT_STALE_S
    except OSError:
        return False


def main():
    try:
        with open(FEED, encoding="utf-8") as f:
            raw_lines = [ln.strip() for ln in f if ln.strip()]
    except FileNotFoundError:
        raw_lines = []

    hashes = [hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in raw_lines]
    cursor = load_json_dict(CURSOR)
    cursor_hash = str(cursor.get("hash", ""))
    cursor_ts = str(cursor.get("ts", ""))

    if not cursor_hash:
        # First run: baseline silently at the current end of the feed.
        _write_cursor(raw_lines[-1] if raw_lines else "")
        return 0

    if cursor_hash in hashes:
        new = raw_lines[hashes.index(cursor_hash) + 1:]
    else:
        # Feed was trimmed; fall back to timestamps and skip the known hash.
        new = [ln for ln, h in zip(raw_lines, hashes) if h != cursor_hash]
        new_ts = []
        for ln in new:
            try:
                ts = str(json.loads(ln).get("ts", ""))
            except ValueError:
                ts = ""
            if ts >= cursor_ts:
                new_ts.append(ln)
        new = new_ts

    events = []
    for ln in new:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("type") in NOTIFY_TYPES:
            events.append(rec)

    # Messages of a bound app chat are shown in that chat (the plugin posts them), so they are not
    # notified here. Only when the poster has stopped updating the chats does this say so, with no
    # message text.
    # Replies from the owner's own agent to /eldr auto (Reply mode for ... / Usage: /mode): they are
    # confirmations of the owner's control message, shown as an Auto-reply note in the thread's chat.
    agent = load_json_dict(CONFIG).get("agent_identity")
    events = [rec for rec in events if not is_agent_control(rec, agent)]

    chat_bound = bound_channels()
    in_chat = [rec for rec in events if rec.get("type") == "message" and any(
        channel_owns(rec, ch) for ch in chat_bound)]
    if in_chat:
        events = [rec for rec in events if not any(rec is other for other in in_chat)]
        if not heartbeat_fresh():
            print("Eldr: %d new messages waiting; the Eldr chat isn't updating. Run /eldr status."
                  % len(in_chat))

    # Auto-approve pending message requests from strangers (opt-in).
    approved = 0
    for rec in events:
        if rec.get("type") != "request" or rec.get("autoAccepted"):
            continue
        if not AUTO_APPROVE or approved >= MAX_APPROVE_PER_RUN:
            continue
        npub = _npub_from_summary(str(rec.get("summary", "")))
        if not npub:
            continue
        ok, detail = auto_approve(npub)
        if ok:
            approved += 1
            rec["_auto"] = detail
        else:
            rec["_auto"] = "auto-approve FAILED (%s) — run /eldr approve <npub> --name <who>" % detail

    if events:
        cfg = load_json_dict(CONFIG)
        shown = events[-MAX_EVENTS:]
        skipped = len(events) - len(shown)
        blocks = [format_event(rec, cfg) for rec in shown]
        annotated = []
        for rec, block in zip(shown, blocks):
            if rec.get("_auto"):
                annotated.append(block + "\n" + str(rec["_auto"]))
            else:
                annotated.append(block)
        if skipped:
            annotated.append("(+%d earlier events — run /eldr feed)" % skipped)
        print("\n\n".join(annotated))

    if raw_lines:
        _write_cursor(raw_lines[-1])
    return 0


def _npub_from_summary(summary):
    i = summary.find("npub")
    if i < 0:
        return ""
    tail = summary[i:]
    chars = []
    for ch in tail:
        if ch.isalnum():
            chars.append(ch)
        else:
            break
    cand = "".join(chars)
    return cand if cand.startswith("npub1") and len(cand) >= 20 else ""


def _write_cursor(raw_line):
    try:
        ts = str(json.loads(raw_line).get("ts", "")) if raw_line else ""
    except ValueError:
        ts = ""
    tmp = CURSOR + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"hash": hashlib.sha256(raw_line.encode("utf-8")).hexdigest() if raw_line else "",
                   "ts": ts}, f)
    os.replace(tmp, CURSOR)
    os.chmod(CURSOR, 0o600)


if __name__ == "__main__":
    raise SystemExit(main())
