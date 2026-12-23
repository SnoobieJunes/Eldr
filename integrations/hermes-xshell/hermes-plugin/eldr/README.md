<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# eldr (Hermes plugin): the owner's human seat in Eldr

Gives the owner their human identity in Eldr through the `/eldr` slash command, and one persistent
Hermes app chat per Eldr conversation (version 0.2.1). It runs in Hermes Agent on the Hermes host.
Nothing here is an LLM tool.

## Rules

1. No AI model touches Eldr keys or sends text under the owner's human identity. `say`, `task`,
   `pause`, `resume`, `revoke`, `renew` and the rest are slash commands. There is no `register_tool`.
2. Peer text never enters a model context. `/eldr feed` prints it straight to the owner. Every
   displayed peer string is sanitized (control characters, bidi controls, U+2028/U+2029).
3. A bound app chat is blocked before any model call. A `pre_llm_call` hook returns a block for
   every turn in a chat linked to Eldr, so the typed text goes to the Eldr outbox verbatim and no
   model sees it. Incoming Eldr messages are written into the chat as notes (plain text in the
   history, no model call), the way Hermes delivers a cron result.
4. A chat that has held Eldr messages never runs a model again, even after `/eldr close`, and
   neither does a branch of it. `session_search` results from those chats are removed.

## Files (on the Hermes host)

| Path | What |
|---|---|
| `~/.hermes/plugins/eldr/` | this plugin: `plugin.yaml`, `__init__.py`, `eldr_seat.py`, `README.md`, `tests/` |
| `~/.hermes/eldr/` (700) | state root |
| `~/.hermes/eldr/seat/` | eldr-chat state for the owner's human identity (created by `init`) |
| `~/.hermes/eldr/seat.passphrase` (600) | random passphrase; `ELDR_CHAT_PASSPHRASE_FILE` points here. Never printed |
| `~/.hermes/eldr/outbox/` (700) | outbox that the listener watches; `say` writes here |
| `~/.hermes/eldr/feed.jsonl` (600) | received events, trimmed to the last 1000 lines when it passes 1200 |
| `~/.hermes/eldr/channels.json` (600) | app chats: channel records (kind, target, title, chat id, cursor, note queue), recent turn ids, owner, `peer_chats` (every chat that has held Eldr messages; never pruned) |
| `~/.hermes/eldr/.channels.alive` | heartbeat of the poster thread (rewritten every poll; read by `eldr_notify.py`) |
| `~/.hermes/eldr/.channels.lock`, `.channels.poster.lock` | locks: writes to channels.json, and the one process that posts notes |
| `~/.hermes/eldr/config.json` (600) | public data only: identities, links, contact list, group and thread ids |
| `~/.hermes/eldr/bin/eldr-seat-listen` (700) | listener: `eldr-chat --json --state seat listen --outbox outbox`, writes the feed |
| `~/.config/systemd/user/eldr-seat.service` | user unit for the listener (`Restart=on-failure`) |

## Subcommands

```
/eldr setup [name]                   create the seat (default name the owner); enables eldr-seat
/eldr pair-agent <link|npub> [--name relay-agent]   add the agent, sponsor it 7 days (listener paused)
/eldr card                           print the ELDR-CARD block to paste to Austin
/eldr add <card|link|npub> [--name austin]          add contacts; prints safety codes
/eldr thread <title> [member ...]    group + thread (default members: agent and contacts); guard 12
/eldr invites | accept <group>       group invites; accept selects the group's only thread
/eldr approve <npub> --name <who>    accept a DM request from a stranger; names the contact,
                                     prints the safety code, queued messages arrive on accept
/eldr use-thread <thread-id>         choose the thread by id
/eldr say <text>                     queue a message to the thread, as the owner
/eldr task <text>                    queue "@<agent> <text>"
/eldr pause | resume                 queue "@<agent> STOP. ..." / "@<agent> resume."
/eldr revoke | renew                 revoke the sponsorship / sponsor 7 more days (listener paused)
/eldr feed [n]                       last n peer messages, default 20, max 200
/eldr status                         seat, listener state, thread, sponsorship, contacts
/eldr send <name|npub> <message>     message a contact (a new npub is added); opens their Eldr chat if needed
/eldr open <name|npub|thread>        open the chat for a contact, or for a thread (title or id)
/eldr here <name|npub|thread>        link the chat you type this in (fallback when creation fails)
/eldr close                          unlink this chat from its Eldr conversation
/eldr channels                       list the Eldr chats and whether each is linked
/eldr name <contact> <label>         friendly name used in chat titles and notes ("Eldr Austin")
/eldr auto [<thread>] off|decide|always   reply mode of a thread chat; sent to your agent as a control message
/eldr help
```

Inside a thread's own app chat, `say`, `task`, `pause` and `resume` act on that thread.
`use-thread` and `accept` do not open a chat by themselves: use `/eldr open <thread title>`.

Quote a title that has spaces: `/eldr thread "Trip planning" austin`. Free text after `say`,
`task` and `add`-cards is taken raw, so quotes and apostrophes are kept as typed.

## Why the listener is paused

eldr-chat allows one process per state directory, and the listener holds it. Commands that
read or write the seat (`add`, `sponsor`, `group`, `thread`, `status`, ...) stop `eldr-seat`
first and start it again afterwards, if it was running. `say`, `task`, `pause` and `resume`
only write an outbox file, so they never pause the listener.

## Configuration (injectable, for tests)

| Env var | Default |
|---|---|
| `ELDR_SEAT_HOME` | `Path.home()` |
| `ELDR_SEAT_DIR` | `<home>/.hermes/eldr` |
| `ELDR_SEAT_ELDR_CHAT` | `<home>/.local/bin/eldr-chat` |
| `ELDR_SEAT_SYSTEMCTL` | `systemctl` |

Production sets none of these. eldr-chat runs with `PATH=/usr/bin:/bin`, `HOME`, and
`ELDR_CHAT_PASSPHRASE_FILE`, and never with the passphrase in argv.

## Tests

Stdlib `unittest`, no network, no real eldr-chat or systemd. The fakes are `tests/fake-eldr-chat`
(refuses without the passphrase env var, checks the passphrase fingerprint, logs argv) and
`tests/fake-systemctl` (logs calls, keeps unit state). To test an installed copy, set
`ELDR_SEAT_LISTENER` and `ELDR_NOTIFY` to the installed scripts (RUNBOOK §6.0).

```
cd integrations/hermes-xshell/hermes-plugin/eldr && python3 -m unittest discover -s tests -p 'test_*.py' -v
```

## Enable

```yaml
# ~/.hermes/config.yaml, under plugins:
plugins:
  enabled:
    - eldr            # add to the existing list
```

Then restart the Hermes gateway service. Start the seat with `/eldr setup`.

## Message requests from strangers

eldr-chat holds messages from identities you have not added as contacts as *pending requests*
(they are not lost — the wraps live on the relay). `eldr-seat-listen` records each request as a
feed event (`type: request`, npub kept). Accepting with `/eldr approve <npub> --name <who>`
registers the contact and the queued messages are delivered as ordinary feed events.

## Notifications

The Hermes cron job `eldr-message-alert` (no_agent) runs `~/.hermes/scripts/eldr_notify.py`
every 2 minutes. It prints new feed events (message / request / group-invite / quarantined /
violation) and delivers them verbatim to the owner's chat; it stays silent otherwise. Its cursor
is `~/.hermes/eldr/.notify.cursor`; first run baselines silently. Peer text is sanitized with
the same rules as `sanitize()`.

**Strangers wait by default (since 2026-12-22).** The job does not accept anyone: a request stays
pending until the owner runs `/eldr approve <npub> --name <who>`. With `ELDR_AUTO_APPROVE=1` in the
Hermes gateway's environment it accepts every request, names the contact `peer-<tail6>` and prints the safety
code. That lets any stranger put text in front of the owner, so leave it off.

## App chats (version 0.2.1)

`/eldr send Austin hi` opens (or reuses) a chat titled `Eldr Austin` and sends `hi` to Austin.
Once a chat is linked to an Eldr conversation:

- Whatever is typed in it goes verbatim to the outbox (`{"to": name, "text": ...}` for a
  contact, `{"thread": id, "text": ...}` for a thread). The turn is blocked, so no model call
  happens. The reply repeats the text, because Hermes stores a blocked turn as `[Message withheld
  ...]` and the phone shows that. It starts with `✓ Sent to Austin`, `✗ Not delivered to Austin: <reason>`, or, after 8
  seconds without a result, `Waiting to send to Austin.` The poster then posts the result when it is
  known. A result comes from eldr-chat: it writes `failed/<epoch>-<file>` before removing a file it
  could not send, so a removed file without that stub was sent. Attachments are refused (text only).
- One conversation has one chat. The create request id is `eldr:<conversation>:<generation>` and
  Hermes derives the chat id from it, so retries and races return the same chat. The generation
  moves on when the owner deletes the chat (a new one opens for the next message) or runs
  `/eldr close` (only a command opens a new one).
- If `channels.json` cannot be read, chats known to be linked are stopped, not passed to the model.
- Incoming messages of that conversation are posted into the chat as notes, in order, batched
  into notes of at most 2000 characters (longer messages are split). Each note id is the first
  32 hex of sha256 over the feed lines and the part index, so an uncertain result is retried
  with the same id and text. The chat cursor moves only after a note is accepted. A new chat
  gets the last 10 earlier messages as one note.
- The poster is one thread in the gateway process. It holds `.channels.poster.lock`, so only one
  process posts. It writes `.channels.alive` every poll. If that heartbeat is older than 5
  minutes, `eldr_notify.py` prints one line with no message text:
  `Eldr: N new messages waiting; the Eldr chat isn't updating. Run /eldr status.`

Channel titles and note headers use the contact's label (`/eldr name austin Austin`).
Chats are created as the owner of the app chat the command came from (the `user_id` of that
chat). If no app chat has been seen yet, creation fails with a message, and `/eldr here` in a
chat still works.

The Hermes side is in `channels.py`, and only in `HermesBridge`: every gateway-internal import is
lazy and in that one class, so the rest runs (and is tested) with a fake bridge.

### Why notes and not plugin cards

Version 0.2.0 used `ctx.post_card`. Hermes stores such a card's text only in `display_metadata`; the
row's `content` is `[eldr posted a card <id>]`, and that line is all the phone app shows. A note has
its text in `content`. The cost is that peer text is ordinary history, so the plugin guards it:

| Way to a model | Guard |
|---|---|
| Typing in a linked chat | `pre_llm_call` block, text goes to the outbox |
| Typing in a closed Eldr chat, or a branch of one | `pre_llm_call` block (`peer_chats`, `parent_session_id`) |
| `session_search` from another chat | `transform_tool_result` drops those hits and refuses to read or scroll the chat |

If the search results cannot be checked they are withheld. The plugin needs no capability grant.

### Known limits

- Each body line starts with `│ `, so a message cannot imitate a note header. An app may render a
  note as Markdown, so image and link syntax in it is broken up.
- If the plugin itself fails to load, a linked chat behaves like a normal one: the typed text and
  the Eldr messages in its history go to the assistant.
- The guards cover Hermes' own search tool, not files: a model with a terminal can still open
  `feed.jsonl` or `state.db`, as it could before.
- `/eldr here` in an ordinary chat makes it an Eldr chat for good.
- Attachments and rich messages are refused in linked chats.
- `auto` sends `/mode <thread> <mode>` to your agent and records the change as requested. The
  stored mode changes only when the agent's reply arrives (`Reply mode for <thread>: <mode>.`),
  and the chat shows `Auto-reply: <mode>`, or `Auto-reply not changed: <reason>` on a refusal.
  The agent's replies to /mode are not announced by `eldr_notify.py`. A 1:1 message from the
  paired agent never opens a chat.
