# SPDX-License-Identifier: AGPL-3.0-only
"""Eldr chats in the Hermes app: one persistent app chat per Eldr conversation.

  * Anything the owner types in a bound chat goes verbatim to the Eldr outbox. The turn is blocked
    (pre_llm_call), so no model ever sees the text.
  * Incoming messages of a bound conversation are posted into the chat as notes, the way Hermes
    delivers a cron result: plain text in the history, no model call. (Plugin cards are not used:
    the phone app shows only their placeholder line.)
  * A note is ordinary history, so three guards keep it from a model: a chat that has held Eldr
    messages never runs one, even after /eldr close; nor does a branch of it; and session_search
    results from those chats are removed (on_transform_tool_result).

Two parts:
  * ChannelStore: ~/.hermes/eldr/channels.json (600), written under a lock file.
  * HermesBridge: the ONLY place that imports Hermes gateway internals. Every import is lazy, so
    the rest of the module works with a fake bridge (tests) and the plugin still loads if Hermes
    changes. Any failure becomes BridgeError with a short message.

Stdlib only, Python 3.9+. Never logs message text, keys or passphrases.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    from .display import local_hhmm, sanitize
except ImportError:  # loaded as a top-level module (unit tests)
    from display import local_hhmm, sanitize  # type: ignore

logger = logging.getLogger(__name__)

CARD_MAX = 2000  # one posted card (a note in the chat) holds at most this many characters
CARD_PART_RESERVE = 25  # room for " (part 10/10)" in a split card's header
RATE_MAX = 6  # cards per chat per window, so a flood cannot fill the gateway's queue
RATE_WINDOW_S = 60.0
HISTORY_N = 10  # earlier messages posted when a chat is first opened
WAIT_S = 8.0  # how long a turn waits for the outbox file to be picked up
POLL_S = 2.0
BACKOFF_S = 10.0
TURNS_KEEP = 200
SEEN_KEEP = 100
LOCK_WAIT_S = 5.0
CANONICAL_TIMEOUT_S = 3.0  # the hook runs on every turn and Hermes drops hooks after 30 s
CANONICAL_KEEP = 500
ANCESTORS_MAX = 50
OUTSTANDING_KEEP = 20
BODY_PREFIX = "│ "  # every body line carries it, so a message cannot imitate a card header
MODES = ("off", "decide", "always")
UNCERTAIN = frozenset({"cancelled", "post_failed", "timeout"})
DROP = frozenset({"card_conflict", "invalid_card"})

UNREADABLE = ("Not sent: I can't read the list of Eldr chats, so I stopped this message instead of "
              "passing it to the assistant. Try again, or run /eldr channels.")
HELD_ELDR = ("Not sent: this chat holds Eldr messages, so the assistant does not run in it. "
             "Open a new chat for the assistant, or type /eldr here <name> to link this one to Eldr.")
SEARCH_WITHHELD = json.dumps({"success": False, "error": (
    "That is an Eldr chat. Its messages come from other people and are only for the owner, so they "
    "are not available to you. Ask the owner what was said.")})
SEARCH_UNCHECKED = json.dumps({"success": False, "error": (
    "Chat search is off for now: the list of Eldr chats could not be checked, and those must not be "
    "shown to you. Tell the owner to run /eldr channels.")})
NOT_CONFIRMED = ("Queued, but I could not confirm it was picked up. Check /eldr channels before "
                 "you resend, so it is not sent twice.")


class ChannelError(Exception):
    """A failure whose message is safe to show. Never includes message text."""


class BridgeError(Exception):
    """Any failure in the Hermes gateway bridge, with a short message."""


def _block(message: str) -> Dict[str, str]:
    return {"action": "block", "message": message}


def _empty_store() -> Dict[str, Any]:
    return {"version": 1, "owner_subject": None, "feed_cursor": None, "turns": [], "channels": {},
            "peer_chats": []}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- store

class ChannelStore:
    def __init__(self, base: Path):
        self.base = Path(base)
        self.path = self.base / "channels.json"
        self.lock_path = self.base / ".channels.lock"

    def read(self) -> Dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _empty_store()
        except OSError as exc:
            raise ChannelError("channels.json is unreadable (%s)" % type(exc).__name__)
        try:
            data = json.loads(raw)
        except ValueError:
            raise ChannelError("channels.json is not valid JSON")
        if not isinstance(data, dict):
            raise ChannelError("channels.json has an unexpected shape")
        for key, value in _empty_store().items():
            data.setdefault(key, value)
        if not isinstance(data["channels"], dict) or not isinstance(data["turns"], list) \
                or not isinstance(data["peer_chats"], list):
            raise ChannelError("channels.json has an unexpected shape")
        return data

    def write(self, data: Dict[str, Any]) -> None:
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.base, 0o700)
        tmp = self.path.with_name(".channels.json.%d.tmp" % os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ChannelError("the channel store is busy; try again")
                    time.sleep(0.05)
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the flock

    @contextlib.contextmanager
    def transact(self) -> Iterator[Dict[str, Any]]:
        """Read, change, write, under the lock. Nothing is written if the body raises or changes
        nothing (the poster runs this every POLL_S)."""
        with self.locked():
            data = self.read()
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before:
                self.write(data)

    def mentions(self, session_id: str) -> bool:
        """Whether the file's raw text names *session_id*, for when it cannot be parsed."""
        try:
            return session_id in self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False


# ---------------------------------------------------------------- the gateway bridge

def _short(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    return type(exc).__name__ + (" (%s)" % reason if isinstance(reason, str) and reason else "")


def _uuid() -> str:
    return uuid.uuid4().hex


class HermesBridge:
    """Every gateway-internal import lives here. Methods are safe to call from any plain thread,
    never from the gateway's event loop."""

    CAPS = frozenset({"session:create", "session:read", "session:submit", "session:control"})
    TRANSPORT = "eldr-plugin"

    def __init__(self, ctx: Any = None, home: Optional[Path] = None, timeout: float = 60.0):
        self._ctx = ctx
        self._home = Path(home) if home else None
        self._timeout = timeout

    def home(self) -> Path:
        if self._home is not None:
            return self._home
        # The same profile home plugin_cards.post reads: ctx._manager.home_path.
        manager = getattr(self._ctx, "_manager", None)
        home_path = getattr(manager, "home_path", None)
        if home_path:
            return Path(home_path)
        from hermes_constants import get_hermes_home  # type: ignore
        return Path(get_hermes_home())

    def in_gateway(self) -> bool:
        try:
            from gateway.session_cron import owner_for_home  # type: ignore
            return owner_for_home(self.home()) is not None
        except Exception:  # Hermes missing, or no gateway in this process
            return False

    def _owner(self) -> Tuple[Any, Any]:
        try:
            from gateway.session_cron import owner_for_home  # type: ignore
            owner = owner_for_home(self.home())
        except Exception as exc:
            raise BridgeError("gateway internals unavailable (%s)" % type(exc).__name__)
        if owner is None:
            raise BridgeError("no Hermes gateway runs in this process")
        return owner

    def _call(self, make: Callable[[Any], Any], timeout: Optional[float] = None) -> Any:
        """Run make(authority) on the gateway loop and wait for its result."""
        authority, loop = self._owner()
        try:
            from hermes_cli.plugin_messages import _on_gateway_loop  # type: ignore
            if _on_gateway_loop():
                raise BridgeError("called on the gateway event loop")
        except ImportError:
            pass
        try:
            future = asyncio.run_coroutine_threadsafe(make(authority), loop)
            return future.result(timeout=timeout or self._timeout)
        except BridgeError:
            raise
        except concurrent.futures.TimeoutError:
            raise BridgeError("the gateway did not answer in time")
        except Exception as exc:
            raise BridgeError(_short(exc))

    # ---- coroutines, run on the gateway loop
    async def _c_route(self, authority: Any, sid: str) -> str:
        from gateway.session_authorities import owner_scope  # type: ignore
        from gateway.session_local_recovery import restore_local_session  # type: ignore
        with owner_scope(authority):
            if authority.sessions.get(sid) is None:
                restore_local_session(authority, sid)
            live = authority.sessions.get(sid)
            if live is None:
                raise BridgeError("the chat is not live")
            return str(live.route)

    async def _c_subject(self, authority: Any, sid: str) -> str:
        live = authority.sessions.get(sid)
        if live is None or live.source is None:
            raise BridgeError("the chat is not live")
        uid = getattr(live.source, "user_id", None)
        if not isinstance(uid, str) or not uid:
            raise BridgeError("the chat has no owner")
        return uid

    async def _c_canonical(self, authority: Any, sid: str) -> str:
        from gateway.session_persistence import authority_persistence  # type: ignore
        return str(authority_persistence(authority).bindings.lineage_owner(sid))

    async def _c_ancestors(self, authority: Any, sid: str) -> List[str]:
        from gateway.session_persistence import authority_persistence  # type: ignore
        sessions = authority_persistence(authority).sessions
        out: List[str] = []
        row = sessions.get(sid)
        while row is not None and row.parent_session_id and len(out) < ANCESTORS_MAX:
            out.append(str(row.parent_session_id))
            row = sessions.get(row.parent_session_id)
        return out

    async def _c_note(self, authority: Any, sid: str, card_id: str, text: str) -> Dict[str, Any]:
        """gateway.session_cron._admit_local_delivery plus a request id, so that a retry after an
        uncertain result is recognised and not written twice."""
        from gateway.config import Platform  # type: ignore
        from gateway.session_authorities import owner_scope  # type: ignore
        from gateway.session_automation import AdmissionReplay, admit_route_wake  # type: ignore
        from gateway.session_local_recovery import local_adapter_map, restore_local_session  # type: ignore
        from persistence.core.errors import AuthorityRefusal  # type: ignore
        replay = AdmissionReplay()
        try:
            with owner_scope(authority):
                restore_local_session(authority, sid)
                source = authority.sessions[sid].source
                adapter = local_adapter_map(authority)[Platform.LOCAL]
                # 'cron' is the producer Hermes always writes as a note, never runs as a turn.
                admitted = await admit_route_wake(authority.runner, adapter, source, text, "cron", {},
                                                  request_id=card_id, replay=replay)
        except AuthorityRefusal as exc:
            reason = str(getattr(exc, "reason", "") or "")
            return {"ok": False, "error": "card_conflict" if reason == "admission_conflict" else "refused",
                    "detail": reason}
        if not admitted:
            return {"ok": False, "error": "no_conversation"}
        return {"ok": True, "card_id": card_id, "status": "queued" if replay.created else "duplicate"}

    async def _c_exists(self, authority: Any, sid: str) -> bool:
        from gateway.session_persistence import authority_persistence  # type: ignore
        return authority_persistence(authority).sessions.get(sid) is not None

    async def _c_create(self, authority: Any, subject: str, request_id: str) -> str:
        from gateway.session_authorities import owner_scope  # type: ignore
        from gateway.session_contract import SessionActor  # type: ignore
        from gateway.session_local import create_local_session  # type: ignore
        actor = SessionActor(subject, authority.profile_id, self.CAPS, self.TRANSPORT)
        # source 'gui' is what the app's own chats are created with (created_source 'desktop'); the
        # owner is actor.subject, which must equal the user_id of the chat the command came from.
        with owner_scope(authority):
            ref = create_local_session(authority, actor, {"request_id": request_id, "source": "gui"})
        return str(ref.session_id)

    async def _c_title(self, authority: Any, sid: str, title: str) -> None:
        from gateway.session_contract import SessionActor, SessionRef  # type: ignore
        from gateway.session_mutations import mutate_session  # type: ignore
        from gateway.session_persistence import authority_persistence  # type: ignore
        from persistence.core.errors import AuthorityRefusal  # type: ignore
        live = authority.sessions.get(sid)
        if live is None:
            raise BridgeError("the chat is not live")
        actor = SessionActor(live.source.user_id, authority.profile_id, self.CAPS, self.TRANSPORT)
        ref = SessionRef(authority.profile_id, sid)
        for attempt in range(2):
            row = authority_persistence(authority).sessions.get(sid)
            if row is None:
                raise BridgeError("the chat row is missing")
            params = {"session_id": sid, "request_id": _uuid(), "expected_revision": row.runtime_revision,
                      "operation": "rename", "payload": {"title": title}}
            try:
                await mutate_session(authority, actor, ref, params)
                return None
            except AuthorityRefusal as exc:
                if getattr(exc, "reason", "") == "revision_conflict" and attempt == 0:
                    continue
                raise
        return None

    async def _c_subject_or_none(self, authority: Any, sid: str) -> Optional[str]:
        try:
            return await self._c_subject(authority, sid)
        except BridgeError:
            return None

    # ---- the public surface used by Channels
    def subject_of(self, session_id: str) -> str:
        return self._call(lambda a: self._c_subject(a, session_id))

    def canonical_session(self, session_id: str) -> str:
        return self._call(lambda a: self._c_canonical(a, session_id), CANONICAL_TIMEOUT_S)

    def ancestors_of(self, session_id: str) -> List[str]:
        """The chats *session_id* was branched from, nearest first."""
        return self._call(lambda a: self._c_ancestors(a, session_id), CANONICAL_TIMEOUT_S)

    def chat_exists(self, session_id: str) -> bool:
        return self._call(lambda a: self._c_exists(a, session_id))

    def create_chat(self, title: str, subject: str, request_id: str) -> str:
        """Create a local chat owned by *subject*. Hermes derives the chat id from *request_id*, so
        the same request always returns the same chat. The title is set separately (set_title)."""
        if not subject:
            raise BridgeError("no owner subject known")
        return self._call(lambda a: self._c_create(a, subject, request_id))

    def set_title(self, session_id: str, title: str) -> None:
        self._call(lambda a: self._c_title(a, session_id, title))

    def ensure_live(self, session_id: str) -> str:
        """Make the chat live in this process; returns its route (session key)."""
        return self._call(lambda a: self._c_route(a, session_id))

    def post(self, session_id: str, card_id: str, text: str) -> Dict[str, Any]:
        """Write one card into the chat as a note, with no model call. A refusal is a result with
        "ok": False and "error"; BridgeError is raised only if the bridge is broken."""
        return self._call(lambda a: self._c_note(a, session_id, card_id, note_text(text)))


# ---------------------------------------------------------------- cursors, matching, cards

def _line_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


EMPTY_CURSOR: Dict[str, Any] = {"hash": None, "ts": "", "seen": []}


def _cursor_at(lines: List[Tuple[str, Dict[str, Any]]], idx: int) -> Dict[str, Any]:
    raw, rec = lines[idx]
    seen = [_line_hash(r) for r, _ in lines[max(0, idx - SEEN_KEEP + 1): idx + 1]]
    return {"hash": _line_hash(raw), "ts": str(rec.get("ts") or ""), "seen": seen}


def cursor_end(lines: List[Tuple[str, Dict[str, Any]]]) -> Dict[str, Any]:
    return _cursor_at(lines, len(lines) - 1) if lines else dict(EMPTY_CURSOR)


def new_after(lines: List[Tuple[str, Dict[str, Any]]], cursor: Optional[Dict[str, Any]]) -> List[Tuple[str, Dict[str, Any]]]:
    """Lines after *cursor*. If the feed was trimmed and the cursor's line is gone, fall back to
    timestamps and skip the hashes already seen (the same idea as eldr_notify.py)."""
    cursor = cursor or EMPTY_CURSOR
    hashes = [_line_hash(raw) for raw, _ in lines]
    h = cursor.get("hash")
    if h is not None and h in hashes:
        idx = len(hashes) - 1 - hashes[::-1].index(h)
        return lines[idx + 1:]
    seen = set(cursor.get("seen") or [])
    ts0 = str(cursor.get("ts") or "")
    return [(raw, rec) for (raw, rec), hh in zip(lines, hashes)
            if hh not in seen and str(rec.get("ts") or "") >= ts0]


# Replies from the owner's own agent to the /mode control messages (sent by /eldr auto). They arrive
# as 1:1 messages (thread and groupID null) from the agent identity recorded by pair-agent.
_CTL_SET_RE = re.compile(r"^Reply mode for ([^\s:]+): (off|decide|always)\.?\s*$")
_CTL_REFUSED_RE = re.compile(r"^Reply mode for ([^\s:]+) not changed: (.*)$", re.S)
CONTROL_PREFIXES = ("Reply mode for ", "Usage: /mode")


def parse_control(rec: Dict[str, Any], agent_identity: Optional[str]) -> Optional[Tuple[str, str, str]]:
    """(thread_id, "set", mode) or (thread_id, "refused", reason) for the agent's reply to a /mode
    message; None for anything else (including the "Usage: /mode" reply, which names no thread)."""
    if not agent_identity or rec.get("type") != "message":
        return None
    if rec.get("fromIdentity") != agent_identity or rec.get("thread") or rec.get("groupID"):
        return None
    text = str(rec.get("text") or "")
    m = _CTL_SET_RE.match(text)
    if m:
        return (m.group(1), "set", m.group(2))
    m = _CTL_REFUSED_RE.match(text)
    if m:
        return (m.group(1), "refused", m.group(2).strip())
    return None


def is_agent_control_text(rec: Dict[str, Any], agent_identity: Optional[str]) -> bool:
    """Any reply from the own agent to a /mode message (confirmations and usage). These are never
    shown as chat messages and never announced; they only change channel state or the thread's card."""
    return bool(agent_identity) and rec.get("fromIdentity") == agent_identity and not rec.get("thread") \
        and not rec.get("groupID") and str(rec.get("text") or "").startswith(CONTROL_PREFIXES)


def record_matches(rec: Dict[str, Any], kind: str, target: str, seat_identity: Optional[str],
                   agent_identity: Optional[str] = None) -> bool:
    if rec.get("type") != "message":
        return False
    if seat_identity and rec.get("fromIdentity") == seat_identity:
        return False
    if kind == "thread":
        ctl = parse_control(rec, agent_identity)
        if ctl is not None:  # the mode confirmation is a card in the thread it is about
            return ctl[0] == target
        return rec.get("thread") == target
    if is_agent_control_text(rec, agent_identity):
        return False
    return (not rec.get("thread")) and (not rec.get("groupID")) and rec.get("fromIdentity") == target


def _sender_label(rec: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    ident = str(rec.get("fromIdentity") or "")
    for contact in cfg.get("contacts") or []:
        if isinstance(contact, dict) and contact.get("identity") == ident:
            return str(contact.get("label") or contact.get("name") or ident[:12])
    return str(rec.get("from") or ident[:12] or "unknown")


def _header(rec: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    name = sanitize(_sender_label(rec, cfg)[:60])
    ai = " [AI]" if rec.get("participant") == "agent" else ""
    return "%s%s · %s" % (name, ai, local_hhmm(rec.get("ts")))


def _body_lines(text: str, width: int) -> List[str]:
    """*text* as sanitized display lines of at most *width* characters, each with BODY_PREFIX."""
    room = width - len(BODY_PREFIX)
    out: List[str] = []
    for line in text.replace("\r\n", "\n").strip("\n").split("\n"):
        shown = sanitize(line)
        out.extend(BODY_PREFIX + shown[i:i + room] for i in range(0, max(len(shown), 1), room))
    return out


def _pages(header: str, text: str) -> List[str]:
    """One message as card texts: header and body, split into parts when over CARD_MAX."""
    if not text:
        return [header]
    whole = "\n".join([header] + _body_lines(text, CARD_MAX - len(header) - 1))
    if len(whole) <= CARD_MAX:
        return [whole]
    budget = CARD_MAX - len(header) - CARD_PART_RESERVE
    parts: List[List[str]] = [[]]
    size = 0
    for line in _body_lines(text, budget - 1):
        if parts[-1] and size + len(line) + 1 > budget:
            parts.append([])
            size = 0
        parts[-1].append(line)
        size += len(line) + 1
    return ["\n".join(["%s (part %d/%d)" % (header, k + 1, len(parts))] + lines)
            for k, lines in enumerate(parts)]


def note_units(header: str, text: str = "") -> List[Dict[str, Any]]:
    """Cards the plugin itself writes (not from the feed). They survive a chat being re-created."""
    return [{"id": _uuid(), "text": page, "note": True} for page in _pages(header, text)]


def card_id_for(raws: List[str], part: int, tag: str) -> str:
    """First 32 hex of sha256 over the raw feed lines and the part index (plus a tag, so history
    cards and batch cards can never share an id)."""
    data = (tag + "\n" + "\n".join(raws) + "\n#%d" % part).encode("utf-8")
    return hashlib.sha256(data).hexdigest()[:32]


def _control_entry(ctl: Tuple[str, str, str]) -> str:
    _tid, kind, value = ctl
    if kind == "set":
        return "Auto-reply: %s" % sanitize(_clip_text(value, 20))
    return "Auto-reply not changed: %s" % sanitize(_clip_text(value, 300))


def _clip_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def build_units(msgs: List[Tuple[str, Dict[str, Any]]], cfg: Dict[str, Any], tag: str) -> List[Dict[str, str]]:
    """Cards for *msgs* (raw line, record), in order: several short messages share one card, a
    message longer than the card limit is split into parts. Each unit is {"id", "text"}."""
    units: List[Dict[str, str]] = []
    raws: List[str] = []
    entries: List[str] = []
    size = 0

    def flush() -> None:
        if entries:
            units.append({"id": card_id_for(raws, 0, tag), "text": "\n\n".join(entries)})

    agent = cfg.get("agent_identity") if isinstance(cfg.get("agent_identity"), str) else None
    for raw, rec in msgs:
        ctl = parse_control(rec, agent)
        # A mode confirmation is a short card without a sender header.
        pages = [_control_entry(ctl)] if ctl is not None else _pages(_header(rec, cfg), str(rec.get("text") or ""))
        if len(pages) > 1:
            flush()
            entries, raws, size = [], [], 0
            units.extend({"id": card_id_for([raw], k, tag), "text": page} for k, page in enumerate(pages))
            continue
        entry = pages[0]
        if entries and size + len(entry) + 2 > CARD_MAX:
            flush()
            entries, raws, size = [], [], 0
        size += len(entry) + (2 if entries else 0)
        entries.append(entry)
        raws.append(raw)
    flush()
    return units


def write_outbox(outbox_dir: Path, obj: Dict[str, Any]) -> Path:
    """One outbox file, written atomically like eldr_seat._write_outbox: <ms>-<ns>-<random>.json.part
    (600), then renamed to .json. Returns the .json path. eldr-chat sends in name order, and names are
    never reused: _result_of looks results up by name."""
    outbox_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(outbox_dir, 0o700)
    stem = "%d-%06d-%s" % (*divmod(time.time_ns(), 10**6), uuid.uuid4().hex[:8])
    part = outbox_dir / (stem + ".json.part")
    final = outbox_dir / (stem + ".json")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, final)
    except BaseException:
        try:
            os.unlink(part)
        except OSError:
            pass
        raise
    return final


def _find_key(st: Dict[str, Any], session_id: Optional[str]) -> Optional[str]:
    if not session_id:
        return None
    for key, ch in st["channels"].items():
        if isinstance(ch, dict) and ch.get("session_id") == session_id:
            return key
    return None


def _label_of(ch: Dict[str, Any]) -> str:
    return sanitize(str(ch.get("label") or ch.get("contact") or ch.get("key") or "")[:80])


def _settle(ch: Dict[str, Any]) -> None:
    """The cursor moves only once every card for it has been posted (an ok result each)."""
    if not ch.get("queue") and ch.get("pending") is not None:
        ch["cursor"] = ch["pending"]
        ch["pending"] = None


def note_text(text: str) -> str:
    """Card text as a note. An app may render notes as Markdown: keep the line breaks, and break
    image and link syntax so a peer cannot load a remote image or hide where a link goes."""
    return text.replace("![", "! [").replace("](", "] (").replace("\n", "  \n")


def _echo(head: str, text: str) -> str:
    """*head* and what was typed. Hermes stores a blocked turn's own text only as "[Message
    withheld ...]", which is what the phone shows, so the reply carries the text."""
    return "%s\n\n%s" % (head, text)


def _chat_title(label: str) -> str:
    return "Eldr " + label


def _new_channel(kind: str, key: str, target: str, contact: Optional[str], label: str,
                 session_id: Optional[str], now: float) -> Dict[str, Any]:
    return {"key": key, "kind": kind, "target": target, "contact": contact, "label": label,
            "session_id": session_id, "cursor": None, "pending": None, "queue": [],
            "retry_after": 0, "auto": "decide", "created_at": _iso(now)}


# ---------------------------------------------------------------- Channels: the feature

class Channels:
    """The channel feature. Commands (eldr_seat.py) and the poster call into this. Fake-able:
    pass any object with the HermesBridge methods."""

    def __init__(self, base: Path, bridge: Any, load_config: Callable[[], Dict[str, Any]], *,
                 sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.time,
                 wait_s: float = WAIT_S):
        self.base = Path(base)
        self.store = ChannelStore(self.base)
        self.bridge = bridge
        self.feed_path = self.base / "feed.jsonl"
        self.outbox_dir = self.base / "outbox"
        self.alive_path = self.base / ".channels.alive"
        self.poster_lock_path = self.base / ".channels.poster.lock"
        self._load_config = load_config
        self._sleep = sleep
        self._now = now
        self._wait_s = wait_s
        self._paces: Dict[str, deque] = {}
        self._open_lock = threading.RLock()  # the poster and /eldr commands both open chats
        self._bound: set = set()  # chats known to be linked, for when channels.json is unreadable
        self._canonical: Dict[str, str] = {}
        self._ancestors: Dict[str, List[str]] = {}

    # ---- helpers
    def _cfg(self) -> Dict[str, Any]:
        try:
            cfg = self._load_config()
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def _snapshot(self) -> List[Tuple[str, Dict[str, Any]]]:
        try:
            with open(self.feed_path, "r", encoding="utf-8", errors="replace") as f:
                raw_lines = f.readlines()
        except FileNotFoundError:
            return []
        out: List[Tuple[str, Dict[str, Any]]] = []
        for ln in raw_lines:
            raw = ln.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append((raw, rec))
        return out

    def _seat_identity(self, cfg: Dict[str, Any]) -> Optional[str]:
        ident = cfg.get("seat_identity")
        return str(ident) if isinstance(ident, str) and ident else None

    def _matching(self, lines: List[Tuple[str, Dict[str, Any]]], ch: Dict[str, Any],
                  cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
        seat = self._seat_identity(cfg)
        agent = cfg.get("agent_identity") if isinstance(cfg.get("agent_identity"), str) else None
        return [(raw, rec) for raw, rec in lines
                if record_matches(rec, ch["kind"], ch["target"], seat, agent)]

    def _queue_for(self, new: List[Tuple[str, Dict[str, Any]]], ch: Dict[str, Any],
                   cfg: Dict[str, Any]) -> List[Dict[str, str]]:
        return build_units(self._matching(new, ch, cfg), cfg, "batch")

    def _history_queue(self, ch: Dict[str, Any], lines: List[Tuple[str, Dict[str, Any]]],
                       cfg: Dict[str, Any]) -> List[Dict[str, str]]:
        return build_units(self._matching(lines, ch, cfg)[-HISTORY_N:], cfg, "history")

    def _read(self) -> Dict[str, Any]:
        st = self.store.read()
        self._bound = {str(ch["session_id"]) for ch in st["channels"].values()
                       if isinstance(ch, dict) and ch.get("session_id")} | set(st["peer_chats"])
        return st

    def _canonical_of(self, session_id: str) -> str:
        """The chat *session_id* belongs to. The answer never changes, so it is asked once."""
        known = self._canonical.get(session_id)
        if known is None:
            known = str(self.bridge.canonical_session(session_id))
            if len(self._canonical) >= CANONICAL_KEEP:
                self._canonical.clear()
            self._canonical[session_id] = known
        return known

    def _ancestors_of(self, session_id: str) -> List[str]:
        """Asked once per chat: where a chat was branched from never changes."""
        known = self._ancestors.get(session_id)
        if known is None:
            known = list(self.bridge.ancestors_of(session_id))
            if len(self._ancestors) >= CANONICAL_KEEP:
                self._ancestors.clear()
            self._ancestors[session_id] = known
        return known

    def _holds_eldr(self, session_id: str) -> bool:
        """Whether the chat, or one it was branched from, is or was an Eldr chat."""
        if session_id in self._bound:
            return True
        if not self._bound or not self.bridge.in_gateway():
            return False
        return self._canonical_of(session_id) in self._bound \
            or any(sid in self._bound for sid in self._ancestors_of(session_id))

    def _make_chat(self, title: str, subject: Optional[str], request_id: str) -> Tuple[Optional[str], str]:
        """(session_id, "") or (None, reason). The title failing leaves the chat (sid, reason)."""
        if not subject:
            return None, ("no app chat is known yet: type /eldr once inside a Hermes app chat, then retry")
        try:
            sid = self.bridge.create_chat(title, subject, request_id)
        except Exception as exc:
            return None, _bridge_reason(exc)
        try:
            self.bridge.set_title(sid, title)
        except Exception as exc:
            return sid, "the chat was created but could not be titled (%s)" % _bridge_reason(exc)
        return sid, ""

    # ---- hook: pre_llm_call
    def on_pre_llm_call(self, session_id: Optional[str] = None, turn_id: Optional[str] = None,
                        user_message: Any = None, **_kw: Any) -> Optional[Dict[str, str]]:
        """Unbound chats: None, fast. Bound chats: always a block, so no model call happens."""
        if not isinstance(session_id, str) or not session_id:
            return None
        ids = [session_id]
        try:
            st = self._read()
        except Exception as exc:
            logger.warning("eldr chat list unreadable: %s", type(exc).__name__)
            try:
                ids.append(self._canonical_of(session_id))
            except Exception:
                pass
            bound = any(sid in self._bound or self.store.mentions(sid) for sid in ids)
            return _block(UNREADABLE) if bound else None
        key = _find_key(st, session_id)
        if key is None and self._bound:
            try:
                if self.bridge.in_gateway():
                    key = _find_key(st, self._canonical_of(session_id))
            except Exception as exc:  # only a compressed Eldr chat needs this, and those run no model
                logger.warning("eldr chat lookup failed: %s", type(exc).__name__)
        if key is None:
            try:
                return _block(HELD_ELDR) if self._holds_eldr(session_id) else None
            except Exception as exc:
                logger.warning("eldr chat ancestry lookup failed: %s", type(exc).__name__)
                return None
        state = {"written": False}
        try:
            return self._bound_turn(key, turn_id, user_message, state)
        except Exception as exc:  # the hook must never let a bound chat's text reach a model
            logger.warning("eldr chat turn failed: %s", type(exc).__name__)
            if state["written"]:
                return _block(NOT_CONFIRMED)
            return _block("Not sent: the Eldr chat hit an error (%s). Your message was NOT sent to Eldr."
                          % type(exc).__name__)

    def _bound_turn(self, key: str, turn_id: Any, user_message: Any, state: Dict[str, bool]) -> Dict[str, str]:
        if not isinstance(user_message, str):
            return _block("Not sent: attachments and rich messages can't go to Eldr yet. Nothing was sent.")
        if not isinstance(turn_id, str) or not turn_id:
            return _block("Not sent: this message has no turn id, so it could not be tracked. Nothing was sent.")
        if user_message.strip() == "":
            return _block("Not sent: the message is empty.")
        with self.store.transact() as st:
            ch = st["channels"].get(key)
            if not isinstance(ch, dict) or not ch.get("session_id"):
                return _block("Not sent: this chat is no longer linked to Eldr.")
            if turn_id in st["turns"]:
                return _block("Already sent once. This copy was not sent again.")
            # The turn id is recorded before the outbox file exists: a crash after this point can
            # lose the message, but can never send it twice.
            st["turns"] = (st["turns"] + [turn_id])[-TURNS_KEEP:]
            if ch["kind"] == "dm":
                if not ch.get("contact"):
                    raise ChannelError("the channel has no contact name")
                obj = {"to": ch["contact"], "text": user_message}
            else:
                obj = {"thread": ch["target"], "text": user_message}
            label = _label_of(ch)
        path = write_outbox(self.outbox_dir, obj)
        state["written"] = True
        outcome, reason = self._outcome(path)
        if outcome == "sent":
            return _block(_echo("✓ Sent to %s" % label, user_message))
        if outcome == "failed":
            return _block(_echo("✗ Not delivered to %s: %s" % (label, reason), user_message))
        self._track(key, path)
        return _block(_echo("Waiting to send to %s. I'll post here when it goes out." % label, user_message))

    # ---- hook: transform_tool_result
    def on_transform_tool_result(self, tool_name: Any = None, result: Any = None, **_kw: Any) -> Optional[str]:
        """session_search without the Eldr chats: their messages are for the owner, not for a model.
        None leaves a result as it is."""
        if tool_name != "session_search" or not isinstance(result, str):
            return None
        try:
            self._read()
            if not self._bound:
                return None
            data = json.loads(result)
            if not isinstance(data, dict):
                raise ValueError("unexpected session_search result")
            if data.get("session_id") and self._holds_eldr(str(data["session_id"])):
                return SEARCH_WITHHELD
            changed = False
            hits = data.get("results")
            if isinstance(hits, list):
                kept = [h for h in hits if not (isinstance(h, dict) and h.get("session_id")
                                                and self._holds_eldr(str(h["session_id"])))]
                if len(kept) != len(hits):
                    data["results"], data["count"], changed = kept, len(kept), True
            return json.dumps(data, ensure_ascii=False) if changed else None
        except Exception as exc:  # Hermes keeps the original result when a hook fails, so never raise
            logger.warning("eldr search filter failed: %s", type(exc).__name__)
            return SEARCH_UNCHECKED

    def _outcome(self, path: Path) -> Tuple[str, str]:
        """("sent" | "failed" | "waiting", reason), waiting up to wait_s for the listener."""
        deadline = self._now() + self._wait_s
        while path.exists():
            if self._now() >= deadline:
                return "waiting", ""
            self._sleep(0.25)
        return self._result_of(path.name)

    def _result_of(self, name: str) -> Tuple[str, str]:
        """The result of an outbox file that is gone. eldr-chat writes failed/<epoch>-<name> before it
        removes a file it could not send, so no stub means the send succeeded."""
        stubs = list((self.outbox_dir / "failed").glob("*-" + name))
        if not stubs:
            return "sent", ""
        try:
            error = json.loads(stubs[0].read_text(encoding="utf-8")).get("error")
        except (OSError, ValueError, AttributeError):
            error = None
        return "failed", sanitize(_clip_text(str(error or "Eldr gave no reason"), 160))

    def _track(self, key: str, path: Path) -> None:
        """Remember an unsent file so the poster can report what became of it."""
        with self.store.transact() as st:
            ch = st["channels"].get(key)
            if isinstance(ch, dict):
                ch["outstanding"] = (list(ch.get("outstanding") or [])
                                     + [{"file": path.name, "ts": _iso(self._now())}])[-OUTSTANDING_KEEP:]

    def _report_outstanding(self, ch: Dict[str, Any]) -> None:
        still = []
        for item in ch.get("outstanding") or []:
            if (self.outbox_dir / item["file"]).exists():
                still.append(item)
                continue
            outcome, reason = self._result_of(item["file"])
            at = local_hhmm(item.get("ts"))
            text = ("✓ Sent: your message from %s" % at if outcome == "sent"
                    else "✗ Not delivered: your message from %s. %s" % (at, reason))
            ch["queue"] = list(ch.get("queue") or []) + note_units(text)
        if still:
            ch["outstanding"] = still
        else:
            ch.pop("outstanding", None)

    # ---- commands (eldr_seat.py)
    def remember_subject(self, session_id: Optional[str]) -> None:
        """Keep the owner of the app's chats (the user_id of the chat a command came from)."""
        if not session_id:
            return
        try:
            subject = self.bridge.subject_of(session_id)
        except Exception:
            return
        if isinstance(subject, str) and subject:
            with self.store.transact() as st:
                st["owner_subject"] = subject

    def owner_subject(self) -> Optional[str]:
        return self.store.read().get("owner_subject")

    def channel_for_session(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not session_id:
            return None
        st = self.store.read()
        key = _find_key(st, session_id)
        return st["channels"][key] if key else None

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        return self.store.read()["channels"].get(key)

    def find_channels(self, text: str) -> List[Dict[str, Any]]:
        """Channels whose label or key matches *text* (case-insensitive)."""
        q = text.casefold()
        out = []
        for ch in self.store.read()["channels"].values():
            if not isinstance(ch, dict):
                continue
            names = {str(ch.get("label") or "").casefold(), str(ch.get("contact") or "").casefold(),
                     str(ch.get("key") or "").casefold(), str(ch.get("target") or "").casefold()}
            if q in names:
                out.append(ch)
        return out

    def open_dm(self, contact: Dict[str, Any], label: str) -> Tuple[Dict[str, Any], str, str]:
        """Find or create the DM channel for *contact*. Returns (channel, status, reason):
        status "exists" (already bound), "created", or "failed"; reason is "" or a short note."""
        identity = str(contact["identity"])
        return self._open("dm", "dm:" + identity, identity, str(contact["name"]), label)

    def open_thread(self, thread_id: str, title: str) -> Tuple[Dict[str, Any], str, str]:
        return self._open("thread", "thread:" + thread_id, thread_id, None, title)

    def _open(self, kind: str, key: str, target: str, contact: Optional[str],
              label: str) -> Tuple[Dict[str, Any], str, str]:
        with self._open_lock:
            st = self.store.read()
            existing = st["channels"].get(key)
            existing = existing if isinstance(existing, dict) else {}
            if existing.get("session_id"):
                if not self._chat_deleted(str(existing["session_id"])):
                    return existing, "exists", ""
                existing = self._forget_chat(key)
            # One request id per conversation: a retry or a race returns the same chat. "gen" moves
            # on only when the owner deleted or unlinked the previous one.
            request_id = "eldr:%s:%d" % (key, int(existing.get("gen") or 0))
            sid, reason = self._make_chat(_chat_title(label), st.get("owner_subject"), request_id)
            ch = self._store_channel(kind, key, target, contact, label, sid)
            return ch, ("created" if sid else "failed"), reason

    def _chat_deleted(self, session_id: str) -> bool:
        """True only when Hermes says the chat is gone; any doubt counts as still there."""
        try:
            return self.bridge.in_gateway() and self.bridge.chat_exists(session_id) is False
        except Exception:
            return False

    def _forget_chat(self, key: str, closed: bool = False) -> Dict[str, Any]:
        """Unlink the channel's chat; the next one gets a new id."""
        with self.store.transact() as st:
            ch = st["channels"][key]
            ch["session_id"] = None
            ch["gen"] = int(ch.get("gen") or 0) + 1
            if closed:
                ch["closed"] = True  # the owner's choice: only a command opens it again
            return dict(ch)

    def _store_channel(self, kind: str, key: str, target: str, contact: Optional[str], label: str,
                       sid: Optional[str]) -> Dict[str, Any]:
        """Create or complete the channel record. A channel that becomes bound starts with the last
        HISTORY_N earlier messages as one card, and its cursor moves to the feed's end once posted."""
        lines = self._snapshot()
        cfg = self._cfg()
        now = self._now()
        with self.store.transact() as st:
            ch = st["channels"].get(key)
            if not isinstance(ch, dict):
                ch = _new_channel(kind, key, target, contact, label, None, now)
                st["channels"][key] = ch
            if sid is not None and not ch.get("session_id"):
                self._start_chat(ch, sid, lines, cfg)
            if sid is not None:
                ch["label"] = label
            if kind == "dm" and contact:
                ch["contact"] = contact
            return dict(ch)

    def _start_chat(self, ch: Dict[str, Any], sid: str, lines: List[Tuple[str, Dict[str, Any]]],
                    cfg: Dict[str, Any]) -> None:
        notes = [unit for unit in ch.get("queue") or [] if unit.get("note")]
        ch["queue"] = self._history_queue(ch, lines, cfg) + notes
        ch["pending"] = cursor_end(lines)
        ch["retry_after"] = 0
        ch["session_id"] = sid
        ch.pop("closed", None)

    def ensure_record(self, kind: str, key: str, target: str, contact: Optional[str], label: str) -> Dict[str, Any]:
        """The channel record without any chat (for /eldr here, when no chat is created)."""
        with self.store.transact() as st:
            ch = st["channels"].get(key)
            if not isinstance(ch, dict):
                ch = _new_channel(kind, key, target, contact, label, None, self._now())
                st["channels"][key] = ch
            return dict(ch)

    def send_and_wait(self, key: str, obj: Dict[str, Any], from_session: Optional[str]) -> Tuple[str, str]:
        """Send one message by command; returns _outcome's result. Unless the command was typed in the
        channel's own chat, a "You" card shows the message there."""
        path = write_outbox(self.outbox_dir, obj)
        outcome, reason = self._outcome(path)
        if outcome == "waiting":
            self._track(key, path)
        if outcome != "failed":
            with self.store.transact() as st:
                ch = st["channels"].get(key)
                if isinstance(ch, dict) and ch.get("session_id") != from_session:
                    header = "You · %s%s" % (local_hhmm(_iso(self._now())),
                                             " (waiting to send)" if outcome == "waiting" else "")
                    ch["queue"] = list(ch.get("queue") or []) + note_units(header, str(obj["text"]))
        return outcome, reason

    def write_only(self, obj: Dict[str, Any]) -> None:
        write_outbox(self.outbox_dir, obj)

    def bind_here(self, session_id: str, channel_key: str) -> Dict[str, Any]:
        """Point a channel at the chat the command was typed in (the fallback when creation fails)."""
        try:
            canonical = self._canonical_of(session_id) or session_id
        except Exception:
            canonical = session_id
        lines = self._snapshot()
        cfg = self._cfg()
        with self._open_lock, self.store.transact() as st:
            ch = st["channels"].get(channel_key)
            if not isinstance(ch, dict):
                raise ChannelError("no such channel")
            other = _find_key(st, canonical)
            if other is not None and other != channel_key:
                raise ChannelError("this chat is already linked to \"%s\". Type /eldr close first"
                                   % _label_of(st["channels"][other]))
            if ch.get("session_id") != canonical:
                self._start_chat(ch, canonical, lines, cfg)
            return dict(ch)

    def close_here(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._open_lock:
            key = _find_key(self.store.read(), session_id)
            return self._forget_chat(key, closed=True) if key is not None else None

    def request_auto(self, channel_key: str, mode: str) -> Dict[str, Any]:
        """Record that a mode change was asked for. The stored mode changes only when the agent's
        confirmation arrives in the feed (see poll_once)."""
        with self.store.transact() as st:
            ch = st["channels"].get(channel_key)
            if not isinstance(ch, dict):
                raise ChannelError("no such channel")
            ch["auto_requested"] = mode
            return dict(ch)

    def set_title_for(self, channel_key: str, label: str) -> str:
        """Rename a bound channel's chat. Returns "" or a short note on failure."""
        with self.store.transact() as st:
            ch = st["channels"].get(channel_key)
            if not isinstance(ch, dict):
                return ""
            ch["label"] = label
            sid = ch.get("session_id")
            title = _chat_title(label)
        if not sid:
            return ""
        try:
            self.bridge.set_title(sid, title)
            return ""
        except Exception as exc:
            return "the chat could not be renamed (%s)" % _bridge_reason(exc)

    def describe(self) -> List[str]:
        st = self.store.read()
        lines = []
        for ch in st["channels"].values():
            if not isinstance(ch, dict):
                continue
            state = "bound" if ch.get("session_id") else "not bound to a chat"
            extra = ""
            if ch.get("kind") == "thread":
                extra = ", auto %s" % ch.get("auto", "decide")
                if ch.get("auto_requested"):
                    extra += " (change to %s waiting for the agent)" % ch["auto_requested"]
            pending = len(ch.get("queue") or [])
            queue = ", %d waiting" % pending if pending else ""
            lines.append("  %s (%s, %s%s)%s" % (_label_of(ch), ch.get("kind"), state, extra, queue))
        return lines

    # ---- heartbeat, poster
    def heartbeat(self) -> None:
        tmp = self.base / ".channels.alive.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_iso(self._now()) + "\n")
        os.replace(tmp, self.alive_path)

    def poll_once(self) -> None:
        """One pass of the poster: auto-create DM chats for known contacts, build cards, post them."""
        if not self.bridge.in_gateway():
            return
        self.heartbeat()
        cfg = self._cfg()
        lines = self._snapshot()
        st = self._read()
        if st.get("feed_cursor") is None:
            with self.store.transact() as s:
                if s.get("feed_cursor") is None:
                    s["feed_cursor"] = cursor_end(lines)
            return
        # Auto-create: a message from a known contact that has no chat yet.
        new = new_after(lines, st.get("feed_cursor"))
        owner = st.get("owner_subject")
        agent = cfg.get("agent_identity") if isinstance(cfg.get("agent_identity"), str) else None
        if owner:
            by_identity = {str(c.get("identity")): c for c in cfg.get("contacts") or [] if isinstance(c, dict)}
            for raw, rec in new:
                if rec.get("type") != "message" or rec.get("thread") or rec.get("groupID"):
                    continue
                contact = by_identity.get(str(rec.get("fromIdentity")))
                if contact is None or contact.get("kind") == "agent" or (agent and str(contact.get("identity")) == agent):
                    continue  # the own agent's 1:1 messages never open a chat
                known = st["channels"].get("dm:" + str(contact.get("identity")))
                if isinstance(known, dict) and (known.get("session_id") or known.get("closed")):
                    continue
                self.open_dm(contact, str(contact.get("label") or contact.get("name")))
        with self.store.transact() as s:
            # Mode confirmations change the stored mode here, from the agent's reply, never from the command.
            for _raw, rec in new:
                ctl = parse_control(rec, agent)
                if ctl is None:
                    continue
                ch = s["channels"].get("thread:" + ctl[0])
                if isinstance(ch, dict):
                    if ctl[1] == "set":
                        ch["auto"] = ctl[2]
                    ch.pop("auto_requested", None)
            s["feed_cursor"] = cursor_end(lines)
        # Build cards for bound channels with nothing queued, then post what is queued.
        for key in [k for k, ch in self.store.read()["channels"].items() if isinstance(ch, dict) and ch.get("session_id")]:
            with self.store.transact() as s:
                ch = s["channels"].get(key)
                if not isinstance(ch, dict) or not ch.get("session_id"):
                    continue
                _settle(ch)
                # A pending cursor means a batch is still being posted from the store: never build a
                # second batch from a cursor that has not been settled yet.
                if ch.get("queue") or ch.get("pending") is not None:
                    pass
                else:
                    fresh = self._queue_for(new_after(lines, ch.get("cursor")), ch, cfg)
                    if fresh:
                        ch["queue"] = fresh
                        ch["pending"] = cursor_end(lines)
                    else:
                        ch["cursor"] = cursor_end(lines)
                self._report_outstanding(ch)
            self._drain(key)

    def _paced_out(self, key: str) -> bool:
        stamps = self._paces.setdefault(key, deque())
        now = self._now()
        while stamps and now - stamps[0] > RATE_WINDOW_S:
            stamps.popleft()
        return len(stamps) >= RATE_MAX

    def _drain(self, key: str) -> None:
        for _ in range(RATE_MAX):
            with self.store.transact() as st:
                ch = st["channels"].get(key)
                if not isinstance(ch, dict) or not ch.get("session_id"):
                    return
                _settle(ch)
                if not ch.get("queue"):
                    return
                if self._now() < float(ch.get("retry_after") or 0):
                    return
                unit = dict(ch["queue"][0])
                sid = ch["session_id"]
                if sid not in st["peer_chats"]:  # recorded before the text lands there, and kept for good
                    st["peer_chats"].append(sid)
            if self._paced_out(key):
                return
            try:
                result = self.bridge.post(sid, unit["id"], unit["text"])
            except Exception as exc:
                result = {"ok": False, "error": "bridge", "detail": _bridge_reason(exc)}
            self._paces.setdefault(key, deque()).append(self._now())
            ok = isinstance(result, dict) and result.get("ok") is True
            err = ""
            if not ok:
                err = str(result.get("error") or "unknown") if isinstance(result, dict) else "unknown"
            with self.store.transact() as st:
                ch = st["channels"].get(key)
                if not isinstance(ch, dict) or not ch.get("queue") or ch["queue"][0].get("id") != unit["id"]:
                    return
                if ok or err in DROP:
                    if err in DROP:
                        logger.warning("eldr channel card dropped: %s", err)
                    ch["queue"].pop(0)
                    ch["retry_after"] = 0
                    _settle(ch)
                elif err in UNCERTAIN:
                    return  # same card, same id, next pass
                else:
                    ch["retry_after"] = self._now() + BACKOFF_S
                    logger.info("eldr channel card waiting: %s", err or "unknown")
                    break
        else:
            return
        # The owner deleted the chat and a new message is waiting: open a new one for it.
        if self._chat_deleted(sid):
            self._open(ch["kind"], key, ch["target"], ch.get("contact"), str(ch.get("label") or ""))


def _bridge_reason(exc: BaseException) -> str:
    return _short(exc)


class Poster(threading.Thread):
    """The one thread that posts incoming messages. Only the process holding the flock posts."""

    def __init__(self, chan: Channels, interval: float = POLL_S):
        super().__init__(name="eldr-channels", daemon=True)
        self.chan = chan
        self.interval = interval
        self._fd: Optional[int] = None

    def _try_lock(self) -> Optional[int]:
        fd = os.open(self.chan.poster_lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
            return None

    def run(self) -> None:
        backoff = self.interval
        while True:
            try:
                if self._fd is None:
                    if not self.chan.bridge.in_gateway():
                        time.sleep(self.interval)
                        continue
                    self._fd = self._try_lock()
                    if self._fd is None:  # another process posts; check again later
                        time.sleep(10.0)
                        continue
                self.chan.poll_once()
                backoff = self.interval
            except Exception as exc:  # never die: log the type only, back off, carry on
                logger.warning("eldr channel poller error: %s", type(exc).__name__)
                backoff = min(backoff * 2, 60.0)
                time.sleep(backoff)
                continue
            time.sleep(self.interval)
