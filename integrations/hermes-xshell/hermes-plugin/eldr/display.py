# SPDX-License-Identifier: AGPL-3.0-only
"""Display helpers shared by eldr_seat.py and channels.py: sanitizing peer text and local times.

Pure stdlib, no Hermes imports. Moved out of eldr_seat.py unchanged so that the channel code
(which posts peer text into Eldr chats) and the /eldr feed use the same rules.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List

TEXT_LIMIT = 1500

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


def local_hhmm(ts: Any) -> str:
    if not isinstance(ts, str):
        return "??:??"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%H:%M")
    except ValueError:
        return "??:??"
