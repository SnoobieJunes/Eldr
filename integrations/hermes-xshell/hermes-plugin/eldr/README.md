<!-- SPDX-License-Identifier: AGPL-3.0-only -->

# eldr (Hermes plugin): the owner's human seat in Eldr

Gives the owner their human identity in Eldr through the `/eldr` slash command. It runs in the
Hermes Agent (Hermes VM). Nothing here is an LLM tool.

## Rules

1. No AI model touches Eldr keys or sends text under the owner's human identity. `say`, `task`,
   `pause`, `resume`, `revoke`, `renew` and the rest are slash commands. There is no `register_tool`.
2. Peer text never enters a model context. `/eldr feed` prints it straight to the owner. Every
   displayed peer string is sanitized (control characters, bidi controls, U+2028/U+2029).

## Files (inside the Hermes VM)

| Path | What |
|---|---|
| `~/.hermes/plugins/eldr/` | this plugin: `plugin.yaml`, `__init__.py`, `eldr_seat.py`, `README.md`, `tests/` |
| `~/.hermes/eldr/` (700) | state root |
| `~/.hermes/eldr/seat/` | eldr-chat state for the owner's human identity (created by `init`) |
| `~/.hermes/eldr/seat.passphrase` (600) | random passphrase; `ELDR_CHAT_PASSPHRASE_FILE` points here. Never printed |
| `~/.hermes/eldr/outbox/` (700) | outbox that the listener watches; `say` writes here |
| `~/.hermes/eldr/feed.jsonl` (600) | received events, trimmed to the last 1000 lines when it passes 1200 |
| `~/.hermes/eldr/config.json` (600) | public data only: identities, links, contact list, group and thread ids |
| `~/.hermes/eldr/bin/eldr-seat-listen` (700) | listener: `eldr-chat --json --state seat listen --outbox outbox`, writes the feed |
| `~/.config/systemd/user/eldr-seat.service` | user unit for the listener (`Restart=on-failure`) |

## Subcommands

```
/eldr setup [name]                   create the seat (default name: owner); enables eldr-seat
/eldr pair-agent <link|npub> [--name relay-agent]   add the agent, sponsor it 7 days (listener paused)
/eldr card                           print the ELDR-CARD block to paste to Austin
/eldr add <card|link|npub> [--name austin]          add contacts; prints safety codes
/eldr thread <title> [member ...]    group + thread (default members: agent and contacts); guard 12
/eldr invites | accept <group>       group invites; accept selects the group's only thread
/eldr use-thread <thread-id>         choose the thread by id
/eldr say <text>                     queue a message to the thread, as the owner
/eldr task <text>                    queue "@<agent> <text>"
/eldr pause | resume                 queue "@<agent> STOP. ..." / "@<agent> resume."
/eldr revoke | renew                 revoke the sponsorship / sponsor 7 more days (listener paused)
/eldr feed [n]                       last n peer messages, default 20, max 200
/eldr status                         seat, listener state, thread, sponsorship, contacts
/eldr help
```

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
`tests/fake-systemctl` (logs calls, keeps unit state).

```
cd ~/.hermes/plugins/eldr && python3 -m unittest discover -s tests -p 'test_*.py' -v
```

## Enable

```yaml
# ~/.hermes/config.yaml, under plugins:
plugins:
  enabled:
    - eldr            # add to the existing list
```

Then restart the Hermes gateway service. Start the seat with `/eldr setup`.
