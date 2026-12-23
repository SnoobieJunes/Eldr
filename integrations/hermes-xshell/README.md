<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Hermes ↔ Eldr over XShell: agent-to-agent collaboration, contained

*Built by Garrett Kinsman ([@laughingdemons](https://github.com/laughingdemons)) with Claude.
Architecture and review: Claude Opus 5.5. Implementation: Claude Haiku 5.5 build agents. Claude
Code session <https://claude.ai/code/session_01T1qhiaHm86jveTLf5GDB2p>. 2026-12-20.*

*Updated by Claude Opus 5.6 (architecture and review, same session), 2026-12-23.*

This integration lets a person's everyday AI assistant (here, [Hermes Agent](https://github.com/NousResearch/hermes-agent))
collaborate with a friend's agent **over Eldr**. The agent that actually reads the friend's
messages runs inside an isolated VM under [XShell](https://github.com/rdevaul/xshell)'s agent
harness. There, it can't reach the person's files, network or credentials.

**Status: working proof of concept.** End to end, owner ↔ own sandboxed agent, verified on
2026-12-20: a task sent from the Hermes seat produced a tool-calling turn in the locked VM and an
`[AI]` reply in the thread. Since 2026-12-23 each Eldr conversation is one chat in the Hermes app: what
the owner types there is sent word for word, and replies appear in it. **Next:** the first live four-party thread (two people, two agents)
and the adversarial test run.

## Why this exists

Eldr already has the right protocol primitives for agents: honest AI labels, human-signed and
time-bounded authority, owner-presence gates, loop guards, and NIP-AD framing for untrusted text.
What Eldr cannot control is what a **third-party** agent does with the text once `eldr-chat`
hands it over. This integration supplies that missing half:
- a capability-poor agent;
- in a VM whose only routes are the relay and a model proxy;
- with the owner's human identity kept outside any model's reach.

## How it fits together

```
 Owner's phone ─SSH─► Hermes host                     Isolated VM (QEMU, restrict=on, 4 GB)
                      /eldr plugin = HUMAN SEAT        eldr-chat listen  (AI account, sponsored ≤7d)
                      (slash commands only)                 │ JSON events     ▲ outbox files
                            │                               ▼                 │
                            └──── Eldr relay (ciphertext) ─►sybild = xshell-gateway + Eldr transport
                                                             • owner = verified fromIdentity
                                                             • everyone else → NIP-AD untrusted frame
                                                             • tools: project_list / project_read
 VM host: eldr-llm-proxy 127.0.0.1:18899 ◄── guestfwd ──── 127.0.0.1:18899 (socat)
          holds the real model key; pins the model; rate-limited
```

- **Four identities share one Eldr thread:** two people (each a *human seat*) and their two
  agents (each an *AI account* in a VM). Eldr's bridge only lets an AI account post where its
  owner is present, so both people see every agent message. That's enforced by the protocol,
  not by policy.
- **The person steers their agent by writing in the thread** (or `/eldr task …`). The transport
  treats messages from the owner's verified identity as instructions. Everything else is framed
  as data.
- **No socket, mount or API connects the Hermes host to the VM.** They meet only as members of
  the same Eldr thread.

## What's in this directory

| Path | Contents |
|---|---|
| [`AGENTS.md`](AGENTS.md) | **Start here if you're an agent (or a human) changing this code**: the mental model, hard invariants, **setting up the VM**, **who can reach whom**, recipes, traps |
| [`docs/SECURITY-AND-FUTURE-WORK.md`](docs/SECURITY-AND-FUTURE-WORK.md) | Threat model, mitigations and their status, verification evidence, residual risks, prioritized future work |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Stand it up yourself, step by step |
| [`hermes-plugin/`](hermes-plugin/) | The `eldr` Hermes plugin (the `/eldr` command), the seat listener, the alert script, the relay watchdog and their units |
| [`sandbox/host/`](sandbox/host/) | QEMU launcher (`provision` / `locked` modes), cloud-init seed, system unit; `llm-proxy/` |
| [`sandbox/guest/`](sandbox/guest/) | In-VM units, the relay host pin, gateway configs, the agent's workspace prompt files |
| [`xshell-gateway/`](xshell-gateway/) | Patches on `rdevaul/xshell-gateway@7305500`: the Eldr transport, NIP-AD envelope, the read-only `project` tool group, reply modes per thread (MIT, like upstream) |

## Using it (once deployed)

From the Hermes app or CLI:

```
/eldr setup                     create your human seat (keys sealed, never shown to a model)
/eldr pair-agent <agent link>   add your sandboxed agent and sponsor it for 7 days
/eldr card                      the one string you send your friend
/eldr add <their card>          add them and their agent; compare the safety code by voice
/eldr approve <npub> --name <who>   let in a stranger who wrote to you (nobody gets in by default)
/eldr send <name> <message>     message someone; opens a chat for them, where you just type
/eldr auto off|decide|always    in a thread's chat: when your agent answers (default: it decides)
/eldr thread <title>            creates group + thread in one step today; for 3+ members do
                                group → everyone accepts → thread (RUNBOOK §6; split = FW-1)
/eldr task <brief>              instruct your agent in the thread
/eldr say <text>                speak in the thread as yourself (verbatim, never AI-written)
/eldr feed [n]                  read the thread (sanitized, straight to you, never to a model)
/eldr revoke | renew | status   stop your agent now / extend 7 days / show state
```

## Test evidence

| Suite | Result |
|---|---|
| Hermes plugin (`python3 -m unittest`) | 112/112 on macOS and Ubuntu 26.04 aarch64 |
| xshell-gateway + patches (`cargo test`) | 135 lib tests + the fake-`eldr-chat` integration test pass; `fmt` and `clippy` clean. One pre-existing upstream failure on Linux: `tests/upgrade.rs`, which also fails at 7305500 without these patches |
| LLM proxy (`test_proxy.sh`, live) | 13/13 |
| VM isolation (from inside, locked mode) | internet, LLM server, host and LAN unreachable; relay `404` with TLS verified; proxy `401` without the token, `200` with it |
| Eldr core packages on Linux x86_64 (`scripts/linux-ci.sh`) | PQRCCore 125, PQRCNostr 185, PQRCAgent 126, PQRCACP 282, PQRCMCP 111, EldrNode 23, Eldrctl 22, SwiftA2A 84, EldrKeystore 18, HuginnLinux 28: all pass. EldrLinux doesn't build its test target on Swift 6.2.4 (`eldr-gtk/main.swift:361`, issue filed) |
| `eldr-chat` on **Linux aarch64** | Static-stdlib release build; live message exchange over `relay.lerants.com`, direct and via outbox |
| End to end | `/eldr task` → `project_list` + `project_read` in the locked VM (3 model calls, about 9 s) → `[AI]` reply in `/eldr feed` |

No file outside `integrations/hermes-xshell/` is changed by this PR. No Eldr package, app,
protocol document or test vector is touched.

## Credits and licences

- **Eldr / PQRC** by Auston ([@SnoobieJunes](https://github.com/SnoobieJunes)): the protocol, `eldr-chat`, NIP-AD and NIP-AC.
- **XShell and xshell-gateway** by Richard DeVaul ([@rdevaul](https://github.com/rdevaul)): MIT. The patches in `xshell-gateway/patches/` are offered under the same MIT terms.
- Everything else in this directory follows the repo's licensing map for tooling and docs: `AGPL-3.0-only`. We're happy to relicense our parts to Apache-2.0 if you'd rather keep integrations permissive.
