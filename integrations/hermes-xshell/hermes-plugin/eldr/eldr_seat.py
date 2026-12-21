# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's human seat in Eldr, as a Hermes slash command: /eldr <subcommand> [args].

Design rules (see README.md):
  * No LLM tool is registered. Only the /eldr slash command. No model handles Eldr keys
    or sends text under the human identity.
  * Peer text never enters a model context. /eldr feed prints it straight to the owner.
  * Every subcommand returns plain text for display.

Stdlib only, Python 3.9+. Nothing in this module imports Hermes; the registration uses
the ctx object that Hermes passes to register(ctx).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

UNIT = "eldr-seat"
DEFAULT_SEAT_NAME = "owner"
DEFAULT_AGENT_NAME = "relay-agent"
DEFAULT_AUSTIN_NAME = "austin"
SPONSOR_DAYS = 7
SPONSOR_LABEL = "the owner's relay agent"
THREAD_GUARD = "12"
FEED_DEFAULT = 20
FEED_MAX = 200
FEED_LINE_BUDGET = 1200  # the listener keeps at most this many lines
TEXT_LIMIT = 1500
STDERR_LIMIT = 500
EXTERNAL_TIMEOUT = 60
SYSTEMCTL_TIMEOUT = 30
CHILD_PATH = "/usr/bin:/bin"

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
_IDENT_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{4,128}$")
_LINK_RE = re.compile(r"^(pqrc:\S+|npub1[0-9a-z]{20,}|[0-9a-f]{64})$")
_CARD_LINE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z-]*)\s*:\s*(\S+)\s*$", re.MULTILINE)
_NAME_OPT_RE = re.compile(r"--name\s+(\S+)")


class EldrError(Exception):
    """A user-facing failure. The message is already safe to display."""


# ---------------------------------------------------------------- display sanitizer

_BIDI_AND_LINE_SEPS = frozenset(
    [0x061C, 0x200E, 0x200F, 0x2028, 0x2029]
    + list(range(0x202A, 0x202F))  # U+202A..U+202E
    + list(range(0x2066, 0x206A))  # U+2066..U+2069
)


def sanitize(text: str) -> str:
    """Make peer or eldr-chat text safe to print on one screen.

    C0 and C1 controls (incl. ESC, DEL) become <U+XXXX>; newline becomes "↵ "; bidi
    controls and the line/paragraph separators U+2028/U+2029 become <U+XXXX>.
    """
    out: List[str] = []
    for ch in text:
        cp = ord(ch)
        if ch == "\n":
            out.append("↵ ")
        elif cp < 0x20 or 0x7F <= cp <= 0x9F or cp in _BIDI_AND_LINE_SEPS:
            out.append("<U+%04X>" % cp)
        else:
            out.append(ch)
    return "".join(out)


def clip_message(raw: str) -> str:
    """Sanitize a message body, keeping at most TEXT_LIMIT raw characters."""
    n = len(raw)
    body = raw if n <= TEXT_LIMIT else raw[:TEXT_LIMIT]
    shown = sanitize(body)
    if n > TEXT_LIMIT:
        shown += " …(truncated, %d chars)" % n
    return shown


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _local_hhmm(ts: Any) -> str:
    if not isinstance(ts, str):
        return "??:??"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%H:%M")
    except ValueError:
        return "??:??"


def _fmt_epoch(value: Any) -> str:
    try:
        return datetime.fromtimestamp(int(value)).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown"


def format_feed_record(rec: Dict[str, Any]) -> str:
    ts = _local_hhmm(rec.get("ts"))
    if rec.get("type") == "message":
        who = sanitize(_clip(str(rec.get("from") or "?"), 200))
        ai = " [AI]" if rec.get("participant") == "agent" else ""
        return "%s %s%s: %s" % (ts, who, ai, clip_message(str(rec.get("text") or "")))
    summary = str(rec.get("summary") or rec.get("type") or "event")
    return "%s [%s]" % (ts, sanitize(_clip(summary, 500)))


# ---------------------------------------------------------------- settings

@dataclass
class Settings:
    """Where things live. Injectable so tests use a fake eldr-chat and a fake systemctl.

    Env overrides (for tests; production leaves them unset):
      ELDR_SEAT_HOME        user home (default: Path.home())
      ELDR_SEAT_DIR         the eldr state dir (default: <home>/.hermes/eldr)
      ELDR_SEAT_ELDR_CHAT   eldr-chat binary (default: <home>/.local/bin/eldr-chat)
      ELDR_SEAT_SYSTEMCTL   systemctl binary (default: systemctl)
    """

    home: Path
    eldr_dir: Path
    eldr_chat: Path
    systemctl: str

    @classmethod
    def from_env(cls) -> "Settings":
        home = Path(os.environ.get("ELDR_SEAT_HOME") or Path.home())
        eldr_dir = Path(os.environ.get("ELDR_SEAT_DIR") or (home / ".hermes" / "eldr"))
        eldr_chat = Path(os.environ.get("ELDR_SEAT_ELDR_CHAT") or (home / ".local" / "bin" / "eldr-chat"))
        systemctl = os.environ.get("ELDR_SEAT_SYSTEMCTL") or "systemctl"
        return cls(home=home, eldr_dir=eldr_dir, eldr_chat=eldr_chat, systemctl=systemctl)


# ---------------------------------------------------------------- the seat

class EldrSeat:
    def __init__(self, settings: Settings):
        self.s = settings
        self._lock = threading.RLock()
        self._warnings: List[str] = []

    # ---- paths
    @property
    def seat_dir(self) -> Path:
        return self.s.eldr_dir / "seat"

    @property
    def passphrase_path(self) -> Path:
        return self.s.eldr_dir / "seat.passphrase"

    @property
    def outbox_dir(self) -> Path:
        return self.s.eldr_dir / "outbox"

    @property
    def feed_path(self) -> Path:
        return self.s.eldr_dir / "feed.jsonl"

    @property
    def config_path(self) -> Path:
        return self.s.eldr_dir / "config.json"

    @property
    def listener_path(self) -> Path:
        return self.s.eldr_dir / "bin" / "eldr-seat-listen"

    # ---- config (public data only; never secrets)
    def load_config(self) -> Dict[str, Any]:
        try:
            raw = self.config_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise EldrError("config.json is unreadable (%s)" % type(exc).__name__)
        try:
            data = json.loads(raw)
        except ValueError:
            raise EldrError("config.json is not valid JSON")
        if not isinstance(data, dict):
            raise EldrError("config.json has an unexpected shape")
        data.setdefault("contacts", [])
        return data

    def save_config(self, cfg: Dict[str, Any]) -> None:
        self._mkdir_private(self.s.eldr_dir)
        tmp = self.config_path.with_name(".config.json.%d.tmp" % os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.config_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _require_setup(self) -> Dict[str, Any]:
        cfg = self.load_config()
        if not self.seat_dir.is_dir() or not cfg.get("seat_identity"):
            raise EldrError("no Eldr seat yet. Run /eldr setup first.")
        return cfg

    def _upsert_contact(self, cfg: Dict[str, Any], name: str, identity: str, kind: str,
                        npub: Optional[str]) -> None:
        contacts = [c for c in cfg.get("contacts", []) if c.get("name") != name]
        entry: Dict[str, Any] = {"name": name, "identity": identity, "kind": kind}
        if npub:
            entry["npub"] = npub
        contacts.append(entry)
        cfg["contacts"] = contacts

    # ---- filesystem helpers
    def _mkdir_private(self, path: Path) -> None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path, 0o700)

    def _passphrase(self) -> str:
        try:
            return self.passphrase_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _redact(self, text: str) -> str:
        secret = self._passphrase()
        if secret and secret in text:
            text = text.replace(secret, "<redacted>")
        return text

    # ---- eldr-chat
    def run_eldr(self, args: Sequence[str], input: Optional[str] = None,
                 timeout: int = EXTERNAL_TIMEOUT) -> List[Dict[str, Any]]:
        """Run eldr-chat --json --state <seat> <args>. The passphrase is passed as a file path
        in the environment, never in argv or on stdin. Returns the JSON objects it printed."""
        env = {
            "PATH": CHILD_PATH,
            "HOME": str(self.s.home),
            "ELDR_CHAT_PASSPHRASE_FILE": str(self.passphrase_path),
        }
        argv = [str(self.s.eldr_chat), "--json", "--state", str(self.seat_dir)] + list(args)
        verb = args[0] if args else "?"
        try:
            proc = subprocess.run(argv, env=env, input=input, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout)
        except FileNotFoundError:
            raise EldrError("eldr-chat is not installed yet (expected at %s)" % self.s.eldr_chat)
        except subprocess.TimeoutExpired:
            raise EldrError("eldr-chat %s timed out after %ss" % (verb, timeout))
        except OSError as exc:
            raise EldrError("could not run eldr-chat (%s)" % type(exc).__name__)

        records: List[Dict[str, Any]] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                records.append(obj)

        if proc.returncode != 0:
            detail = proc.stderr.strip()
            if not detail:
                errs = [r.get("error") for r in records if r.get("type") == "error" and r.get("error")]
                detail = str(errs[0]) if errs else "no output"
            detail = self._redact(sanitize(detail))
            raise EldrError("eldr-chat %s failed (exit %s): %s" % (verb, proc.returncode,
                                                                   _clip(detail, STDERR_LIMIT)))
        return records

    @staticmethod
    def _one(records: List[Dict[str, Any]], rtype: str, verb: str) -> Dict[str, Any]:
        for r in records:
            if r.get("type") == rtype:
                return r
        raise EldrError("eldr-chat %s returned no '%s' record" % (verb, rtype))

    # ---- systemd user unit
    def _systemctl(self, *args: str) -> Tuple[int, str]:
        argv = [self.s.systemctl, "--user"] + list(args)
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=SYSTEMCTL_TIMEOUT, env=os.environ.copy())
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, type(exc).__name__
        return proc.returncode, (proc.stdout or proc.stderr).strip()

    def listener_active(self) -> bool:
        _, out = self._systemctl("is-active", UNIT)
        return out == "active"

    @contextlib.contextmanager
    def paused_listener(self) -> Iterator[None]:
        """eldr-chat allows one process per seat dir, and the listener holds it. Stop the
        listener for the duration, and restart it afterwards if it was running."""
        was_active = self.listener_active()
        if was_active:
            rc, out = self._systemctl("stop", UNIT)
            if rc != 0:
                raise EldrError("could not stop eldr-seat for this operation: %s" % _clip(out, 200))
        try:
            yield
        finally:
            if was_active:
                rc, out = self._systemctl("start", UNIT)
                if rc != 0:
                    self._warnings.append(
                        "WARNING: eldr-seat did not restart (%s). Run: systemctl --user start eldr-seat"
                        % _clip(out, 200))

    # ---- entry point for Hermes
    def handle(self, raw_args: str) -> str:
        """The /eldr command. Never raises; never returns the passphrase."""
        with self._lock:
            self._warnings = []
            try:
                out = self._dispatch(raw_args or "")
            except EldrError as exc:
                out = "eldr: %s" % exc
            except Exception as exc:  # noqa: BLE001 - keep the chat alive, say only the type
                logger.warning("eldr command failed: %s", type(exc).__name__)
                out = "eldr: unexpected error (%s)" % type(exc).__name__
            if self._warnings:
                out += "\n" + "\n".join(self._warnings)
            return self._redact(out)

    def _dispatch(self, raw: str) -> str:
        m = re.match(r"\s*(\S+)\s*(.*)$", raw, re.S)
        if not m:
            return self.help_text()
        sub, rest = m.group(1).lower(), m.group(2).strip()
        table = {
            "help": lambda r: self.help_text(),
            "setup": self.cmd_setup,
            "pair-agent": self.cmd_pair_agent,
            "card": lambda r: self.cmd_card(),
            "add": self.cmd_add,
            "thread": self.cmd_thread,
            "invites": lambda r: self.cmd_invites(),
            "accept": self.cmd_accept,
            "use-thread": self.cmd_use_thread,
            "say": self.cmd_say,
            "task": self.cmd_task,
            "pause": lambda r: self.cmd_pause(),
            "resume": lambda r: self.cmd_resume(),
            "revoke": lambda r: self.cmd_revoke(),
            "renew": lambda r: self.cmd_renew(),
            "feed": self.cmd_feed,
            "status": lambda r: self.cmd_status(),
        }
        fn = table.get(sub)
        if fn is None:
            return "unknown subcommand '%s'\n\n%s" % (sanitize(sub[:40]), self.help_text())
        return fn(rest)

    @staticmethod
    def _tokens(rest: str) -> List[str]:
        try:
            return shlex.split(rest)
        except ValueError:
            raise EldrError("could not parse arguments (check quotes)")

    @staticmethod
    def _name_arg(tokens: List[str], default: str) -> Tuple[List[str], str]:
        """Pull `--name X` out of tokens; returns (remaining tokens, name)."""
        name = default
        out: List[str] = []
        i = 0
        while i < len(tokens):
            if tokens[i] == "--name":
                if i + 1 >= len(tokens):
                    raise EldrError("--name needs a value")
                name = tokens[i + 1]
                i += 2
                continue
            out.append(tokens[i])
            i += 1
        if not _NAME_RE.match(name):
            raise EldrError("name must be 1-24 letters, digits, '-' or '_', starting with a letter")
        return out, name

    # ---- commands

    def cmd_setup(self, rest: str) -> str:
        name = rest.strip() or DEFAULT_SEAT_NAME
        if not _NAME_RE.match(name):
            raise EldrError("seat name must be 1-24 letters, digits, '-' or '_'")
        if self.seat_dir.exists() or self.passphrase_path.exists():
            cfg = self.load_config()
            return ("The Eldr seat already exists; not overwriting it.\n"
                    "identity: %s\nlink: %s\nUse /eldr status to check it."
                    % (cfg.get("seat_identity", "(unknown)"), cfg.get("seat_link", "(unknown)")))

        self._mkdir_private(self.s.eldr_dir)
        self._mkdir_private(self.outbox_dir)
        # The passphrase is random, written once (O_EXCL), mode 600. It is never printed.
        pw = secrets.token_urlsafe(32)
        fd = os.open(self.passphrase_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(pw)
        del pw

        try:
            with self.paused_listener():
                self.run_eldr(["init"])
                self.run_eldr(["settings", "--name", name])
                who = self._one(self.run_eldr(["whoami"]), "whoami", "whoami")
                cfg = {
                    "seat_name": name,
                    "seat_identity": who["identity"],
                    "seat_npub": who.get("npub"),
                    "seat_link": who["link"],
                    "agent_name": None,
                    "agent_identity": None,
                    "agent_npub": None,
                    "contacts": [],
                    "group": None,
                    "group_name": None,
                    "thread_id": None,
                    "thread_title": None,
                }
                self.save_config(cfg)
        except EldrError as exc:
            raise EldrError("%s. Setup did not finish. Setup refuses to run while "
                            "~/.hermes/eldr/seat or seat.passphrase exist, so check them before "
                            "removing them by hand to retry." % exc)

        rc, out = self._systemctl("enable", "--now", UNIT)
        listener = "enabled and started (eldr-seat)" if rc == 0 else (
            "NOT enabled: %s" % _clip(out, 200))
        return "\n".join([
            "Eldr seat created for %s." % name,
            "identity: %s" % who["identity"],
            "pairing link: %s" % who["link"],
            "listener: %s" % listener,
            "",
            "Next steps:",
            "  1. Pair your agent: /eldr pair-agent <agent pairing link or npub>",
            "  2. Send your card to Austin: /eldr card",
        ])

    def cmd_pair_agent(self, rest: str) -> str:
        cfg = self._require_setup()
        tokens, name = self._name_arg(self._tokens(rest), DEFAULT_AGENT_NAME)
        if len(tokens) != 1:
            raise EldrError("usage: /eldr pair-agent <agent pairing link or npub> [--name relay-agent]")
        target = tokens[0]
        if not _LINK_RE.match(target):
            raise EldrError("that does not look like a pairing link (pqrc:...) or npub")

        with self.paused_listener():
            added = self._one(self.run_eldr(["add", target, "--name", name]), "contact", "add")
            identity = str(added["identity"])
            npub = added.get("npub")
            cfg.update({"agent_name": name, "agent_identity": identity, "agent_npub": npub})
            self._upsert_contact(cfg, name, identity, "agent", npub)
            self.save_config(cfg)
            sp = self._one(self.run_eldr(["sponsor", name, "--days", str(SPONSOR_DAYS),
                                          "--label", SPONSOR_LABEL]), "sponsored", "sponsor")

        return "\n".join([
            "Paired agent %s." % name,
            "agent identity: %s" % identity,
            "sponsored until %s (%d days)" % (_fmt_epoch(sp.get("activeUntil")), SPONSOR_DAYS),
            "Next: /eldr card, then send it to Austin.",
        ])

    def cmd_card(self) -> str:
        cfg = self._require_setup()
        lines = ["ELDR-CARD v1", "human: %s" % cfg["seat_link"]]
        npub = cfg.get("agent_npub")
        if npub:
            lines.append("agent-npub: %s" % npub)
            header = "Your card (paste to Austin):"
        else:
            header = "Your card has no agent yet (run /eldr pair-agent first). Paste to Austin:"
        return header + "\n\n" + "\n".join(lines)

    def cmd_add(self, rest: str) -> str:
        cfg = self._require_setup()
        if "ELDR-CARD" in rest:
            fields = {k.lower(): v for k, v in _CARD_LINE_RE.findall(rest)}
            nm = _NAME_OPT_RE.search(rest)
            name = nm.group(1) if nm else DEFAULT_AUSTIN_NAME
            if not _NAME_RE.match(name):
                raise EldrError("name must be 1-24 letters, digits, '-' or '_', starting with a letter")
            human = fields.get("human")
            if not human:
                raise EldrError("card has no 'human:' line")
            agent = fields.get("agent") or fields.get("agent-npub")
            targets: List[Tuple[str, str, Optional[str], str]] = [
                (name, human, fields.get("human-identity"), "human")]
            if agent:
                targets.append((name + "-agent", agent, fields.get("agent-identity"), "agent"))
        else:
            tokens, name = self._name_arg(self._tokens(rest), DEFAULT_AUSTIN_NAME)
            if len(tokens) != 1:
                raise EldrError("usage: /eldr add <card|link|npub> [--name austin]")
            targets = [(name, tokens[0], None, "human")]

        for _, link, expect, _kind in targets:
            if not _LINK_RE.match(link):
                raise EldrError("a contact link is malformed (expected pqrc:... or npub)")
            if expect is not None and not _IDENT_RE.match(expect):
                raise EldrError("an expected identity is malformed")

        out_lines: List[str] = []
        with self.paused_listener():
            for cname, link, expect, kind in targets:
                args = ["add", link, "--name", cname]
                if expect:
                    args += ["--expect-identity", expect]
                rec = self._one(self.run_eldr(args), "contact", "add")
                self._upsert_contact(cfg, cname, str(rec["identity"]), kind, rec.get("npub"))
                self.save_config(cfg)
                safety = self._one(self.run_eldr(["contact", "safety", cname]), "safety",
                                   "contact safety")
                out_lines.append("Added %s (%s) as %s." % (cname, rec["identity"], kind))
                out_lines.append("Safety code for %s: %s" % (cname, safety.get("code")))
                out_lines.append("compare this code with %s by voice or Signal before you trust them."
                                 % cname)
        return "\n".join(out_lines)

    def cmd_thread(self, rest: str) -> str:
        cfg = self._require_setup()
        tokens = self._tokens(rest)
        if not tokens:
            raise EldrError("usage: /eldr thread <title> [member ...]  (quote the title if it has spaces)")
        title = tokens[0]
        if len(title) > 80:
            raise EldrError("thread title is longer than 80 characters")
        members = tokens[1:]
        for word in [title] + members:
            if word.startswith("-"):
                raise EldrError("titles and member names cannot start with '-' (they would read as eldr-chat flags)")
        if not members:
            members = self._default_members(cfg)
        if not members:
            raise EldrError("no members: pair an agent or add a contact first")

        with self.paused_listener():
            grp = self._one(self.run_eldr(["group", "create", title] + members), "group", "group create")
            gid = str(grp["groupID"])
            cfg.update({"group": gid, "group_name": title})
            self.save_config(cfg)
            thr = self._one(self.run_eldr(["thread", "create", gid, title]), "thread", "thread create")
            self.run_eldr(["thread", "guard", str(thr["threadID"]), THREAD_GUARD])
            cfg.update({"thread_id": str(thr["threadID"]), "thread_title": title})
            self.save_config(cfg)

        return "\n".join([
            "Thread '%s' created in group %s (%d members)." % (title, gid[:8],
                                                             len(grp.get("members") or members)),
            "thread id: %s" % thr["threadID"],
            "This is now the seat's thread. /eldr say posts there.",
        ])

    def _default_members(self, cfg: Dict[str, Any]) -> List[str]:
        names: List[str] = []
        if cfg.get("agent_name"):
            names.append(cfg["agent_name"])
        for c in cfg.get("contacts", []):
            n = c.get("name")
            if n and n not in names:
                names.append(n)
        return names

    def cmd_invites(self) -> str:
        cfg = self._require_setup()
        with self.paused_listener():
            invites = self._one(self.run_eldr(["group", "invites"]), "group-invites", "group invites")
        items = invites.get("invites") or []
        if not items:
            return "No group invites waiting."
        lines = ["Group invites waiting:"]
        for inv in items:
            lines.append("  %s (%s) from %s, %s members" % (
                sanitize(_clip(str(inv.get("name", "")), 80)), str(inv.get("groupID", ""))[:8],
                sanitize(_clip(str(inv.get("invitedBy") or "?"), 24)), inv.get("members", "?")))
        lines.append("Accept with: /eldr accept <group id>")
        return "\n".join(lines)

    def cmd_accept(self, rest: str) -> str:
        cfg = self._require_setup()
        tokens = self._tokens(rest)
        if len(tokens) != 1:
            raise EldrError("usage: /eldr accept <group id or name>")
        q = tokens[0]
        if q.startswith("-"):
            raise EldrError("usage: /eldr accept <group id or name>")
        with self.paused_listener():
            grp = self._one(self.run_eldr(["group", "accept", q]), "group", "group accept")
            gid = str(grp["groupID"])
            threads = [t for t in self.run_eldr(["threads"])
                       if t.get("type") == "thread" and t.get("conversation") in (gid, "group:" + gid)]
        cfg["group"] = gid
        if len(threads) == 1:
            cfg.update({"thread_id": str(threads[0]["threadID"]),
                        "thread_title": str(threads[0].get("title") or "")})
            self.save_config(cfg)
            return ("Joined group %s. Thread set: %s (%s)."
                    % (gid[:8], sanitize(_clip(str(cfg["thread_title"]), 80)), threads[0]["threadID"]))
        self.save_config(cfg)
        if not threads:
            return "Joined group %s. It has no thread yet; set one with /eldr use-thread <id>." % gid[:8]
        ids = ", ".join(str(t["threadID"]) for t in threads)
        return ("Joined group %s. It has %d threads; pick one with /eldr use-thread <id>: %s"
                % (gid[:8], len(threads), ids))

    def cmd_use_thread(self, rest: str) -> str:
        cfg = self._require_setup()
        tokens = self._tokens(rest)
        if len(tokens) != 1 or not _ID_RE.match(tokens[0]):
            raise EldrError("usage: /eldr use-thread <thread-id>")
        cfg["thread_id"] = tokens[0]
        cfg["thread_title"] = "(set by id)"
        self.save_config(cfg)
        return "Thread set to %s. /eldr say posts there." % tokens[0]

    def _write_outbox(self, obj: Dict[str, Any]) -> None:
        """Write one outbox file atomically: <ms>-<n>.json.part (mode 600), then rename to .json."""
        self._mkdir_private(self.outbox_dir)
        ms = int(time.time() * 1000)
        n = 0
        while True:
            stem = "%d-%d" % (ms, n)
            part = self.outbox_dir / (stem + ".json.part")
            try:
                fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                n += 1
                continue
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(obj, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(part, self.outbox_dir / (stem + ".json"))
            except BaseException:
                try:
                    os.unlink(part)
                except OSError:
                    pass
                raise
            return

    def _post(self, text: str) -> str:
        cfg = self._require_setup()
        thread = cfg.get("thread_id")
        if not thread:
            raise EldrError("no thread yet. Run /eldr thread <title> or /eldr accept <group> first.")
        if not text:
            raise EldrError("empty message: nothing sent")
        self._write_outbox({"thread": thread, "text": text})
        return ("sent to thread %s (delivery is asynchronous; check /eldr feed)."
                % (cfg.get("thread_title") or thread))

    def cmd_say(self, rest: str) -> str:
        return self._post(rest.strip())

    def _agent_name(self, cfg: Dict[str, Any]) -> str:
        name = cfg.get("agent_name")
        if not name:
            raise EldrError("no agent paired yet. Run /eldr pair-agent first.")
        return str(name)

    def cmd_task(self, rest: str) -> str:
        cfg = self._require_setup()
        text = rest.strip()
        if not text:
            raise EldrError("usage: /eldr task <text>")
        return self._post("@%s %s" % (self._agent_name(cfg), text))

    def cmd_pause(self) -> str:
        cfg = self._require_setup()
        return self._post("@%s STOP. Pause until I say resume." % self._agent_name(cfg))

    def cmd_resume(self) -> str:
        cfg = self._require_setup()
        return self._post("@%s resume." % self._agent_name(cfg))

    def cmd_revoke(self) -> str:
        cfg = self._require_setup()
        agent = self._agent_name(cfg)
        with self.paused_listener():
            rec = self._one(self.run_eldr(["revoke", agent]), "revoked", "revoke")
        ids = rec.get("ids") or []
        return "Revoked the sponsorship for %s (%s)." % (agent, ", ".join(str(i)[:8] for i in ids) or "no ids")

    def cmd_renew(self) -> str:
        cfg = self._require_setup()
        agent = self._agent_name(cfg)
        with self.paused_listener():
            sp = self._one(self.run_eldr(["sponsor", agent, "--days", str(SPONSOR_DAYS),
                                          "--label", SPONSOR_LABEL]), "sponsored", "sponsor")
        return "Sponsored %s until %s (%d days)." % (agent, _fmt_epoch(sp.get("activeUntil")), SPONSOR_DAYS)

    def _feed_records(self) -> List[str]:
        try:
            with open(self.feed_path, "r", encoding="utf-8", errors="replace") as f:
                return f.readlines()
        except FileNotFoundError:
            return []

    def cmd_feed(self, rest: str) -> str:
        tokens = self._tokens(rest)
        n = FEED_DEFAULT
        if tokens:
            if len(tokens) != 1 or not tokens[0].lstrip("-").isdigit():
                raise EldrError("usage: /eldr feed [n]  (n up to %d)" % FEED_MAX)
            n = max(1, min(int(tokens[0]), FEED_MAX))
        out: List[str] = []
        for line in self._feed_records()[-n:]:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(format_feed_record(rec))
        if not out:
            return "(no messages yet)"
        return "\n".join(out)

    def cmd_status(self) -> str:
        cfg = self._require_setup()
        listener_state = "active" if self.listener_active() else "inactive"
        with self.paused_listener():
            sp = self._one(self.run_eldr(["sponsorships"]), "sponsorships", "sponsorships")
            threads = [t for t in self.run_eldr(["threads"]) if t.get("type") == "thread"]
            contacts = self._one(self.run_eldr(["contacts"]), "contacts", "contacts")
        feed_lines = len(self._feed_records())

        lines = [
            "seat: %s (%s)" % (sanitize(_clip(str(cfg.get("seat_name") or ""), 40)), cfg["seat_identity"]),
            "listener: eldr-seat %s" % listener_state,
            "feed: %d lines (keeps the last %d) at %s" % (feed_lines, FEED_LINE_BUDGET, self.feed_path),
        ]
        tid = cfg.get("thread_id")
        if tid:
            lines.append("thread: %s (%s)" % (sanitize(_clip(str(cfg.get("thread_title") or "?"), 80)), tid))
        else:
            lines.append("thread: none set")
        agent_id = cfg.get("agent_identity")
        if agent_id:
            mine = [i for i in (sp.get("issued") or []) if i.get("agent") == agent_id]
            if mine:
                latest = max(mine, key=lambda i: int(i.get("activeUntil") or 0))
                state = " (REVOKED)" if latest.get("revokedAt") else ""
                lines.append("agent %s: sponsored until %s%s"
                             % (cfg.get("agent_name"), _fmt_epoch(latest.get("activeUntil")), state))
            else:
                lines.append("agent %s: no sponsorship found" % cfg.get("agent_name"))
        else:
            lines.append("agent: none paired")
        lines.append("contacts: %d" % len(contacts.get("contacts") or []))
        return "\n".join(lines)

    def help_text(self) -> str:
        return "\n".join([
            "Eldr human seat (owner). Slash commands only; no AI model runs these.",
            "  setup [name]                 create the seat (name default: owner)",
            "  pair-agent <link|npub> [--name relay-agent]",
            "                               add your relay agent and sponsor it for 7 days",
            "  card                         print your ELDR-CARD to paste to Austin",
            "  add <card|link|npub> [--name austin]",
            "                               add a contact (and their agent) from a card",
            "  thread <title> [member ...]  create a group and thread (default: agent + contacts)",
            "  invites                      list group invites waiting for you",
            "  accept <group>               accept an invite and select its thread",
            "  use-thread <thread-id>       choose the thread to post to",
            "  say <text>                   post to the thread as yourself",
            "  task <text>                  instruct your agent (sent as @agent <text>)",
            "  pause | resume               tell your agent to stop, or to continue",
            "  revoke                       revoke your agent's sponsorship",
            "  renew                        sponsor your agent for another 7 days",
            "  feed [n]                     last n peer messages (default 20, max 200)",
            "  status                       seat, listener, thread, sponsorship, contacts",
            "  help                         this list",
        ])


# ---------------------------------------------------------------- Hermes entry point

def register(ctx: Any) -> None:
    """Hermes calls this with its PluginContext. Only a slash command is registered."""
    seat = EldrSeat(Settings.from_env())
    ctx.register_command(
        "eldr",
        handler=seat.handle,
        description="The owner's human seat in Eldr (setup, pair-agent, say, feed, status, ...)",
        args_hint="<subcommand> [args]",
    )
