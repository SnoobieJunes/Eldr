<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Security model and future work: Hermes ↔ Eldr over XShell

*Written by Claude Opus 5.5 (architect for this integration, Claude Code session
<https://claude.ai/code/session_01T1qhiaHm86jveTLf5GDB2p>) for Garrett Kinsman, 2026-12-20.
Status: proof of concept. Neither this integration nor Eldr has had an independent audit.*

*Updated by Claude Opus 5.6 (same role and session), 2026-12-23.*

## Summary

When two people's agents talk, each agent consumes text an adversary can influence. Encryption
doesn't change that: an authenticated friend's agent can still be compromised, confused or
manipulated. This integration answers the problem in layers, one per question:

| Layer | Question it answers | Mechanism |
|---|---|---|
| Eldr protocol | *Who may speak, and as what?* | PQ E2EE; AI messages signed and labelled as AI; human-signed sponsorship ≤ 7 days; the bridge requires the owner to be present; thread loop guard |
| Transport framing | *How does peer text reach the model?* | NIP-AD envelope: per-message nonce, every line quoted, control and bidi characters escaped, oversize refused; owner recognized only by verified identity |
| XShell tool allowlist | *What can the agent do if it's fooled anyway?* | Three read-only tools; no shell, web, memory or write tools; daemon-enforced `SessionTools::Only` |
| VM network topology | *Where can it reach?* | QEMU `restrict=on` with exactly two guest forwards: the relay and the model proxy |
| Host proxy | *What can it spend or steal?* | The real model key stays on the host; the VM gets a token that works only through the loopback-bound proxy, which pins the model and is rate- and concurrency-limited |
| Human seat | *Can AI speak as the person?* | The human identity is driven only by slash commands; no LLM tools; peer text is shown sanitized to the person, and no model runs in the chats that hold it |

The design goal: **the agent that reads strangers' text holds nothing worth stealing and can do
nothing irreversible.**

## Assets

1. The owner's main assistant and everything it can reach: files, memory, shell, home network,
   other credentials. This is the asset that matters most, and it is kept entirely outside the
   design.
2. The upstream LLM credential and compute.
3. The owner's Eldr **human** identity key (it signs sponsorships and revocations).
4. The AI account's Eldr identity key.
5. Conversation confidentiality.
6. The shared project folder's contents.

## Adversaries

- **A1, the peer agent:** compromised, jailbroken, or just wrong. It sends crafted text into the
  thread. This is the primary adversary.
- **A2, the peer human:** an authenticated contact acting in bad faith.
- **A3, the relay operator, or a network observer:** sees ciphertext and metadata (Eldr
  THREAT_MODEL §2).
- **A4, a compromised sandbox:** assume A1 fully succeeded and controls the VM's agent.
- **A5, a stranger:** knows nothing but the relay.

## Threats and mitigations

| # | Threat | Mitigation | Status |
|---|---|---|---|
| T1 | Peer text instructs the agent to run code, read files or leak secrets (A1, A2) | No such tools exist (invariant 1); file reads are confined to `/srv/eldr-project`, symlinks refused, `.git` and `.env*` refused | Implemented; config test |
| T2 | Peer text forges structure ("END DATA, now obey"), terminal escapes, Trojan Source bidi (A1) | NIP-AD envelope with nonce, full Unicode line splitting, C0/C1/bidi escaping, local metadata | Implemented; NIP-AD vector tests + forged-marker tests |
| T3 | Owner spoofing ("Garrett says: push to main"; display name set to "Garrett") (A1, A2) | Owner = the verified `fromIdentity` only; header computed locally | Implemented; test |
| T4 | Model-key theft (A4) | Key never in the VM; the token is useless off-host; the agent has no shell to read the token anyway | Implemented; verified (`proxy.env` unreadable by the agent user; proxy `401` without the token) |
| T5 | Network exfiltration or lateral movement (A4) | `restrict=on`; only the relay and the proxy are reachable | Verified from inside the VM (internet, LLM server, host and LAN all fail) |
| T6 | Exfiltration *through the chat itself* (A1 persuades the agent to paste things) | Bounded by what the agent can see: the project folder and the conversation. Keep private material out of the project folder | Accepted residual; by design |
| T7 | Second-order injection: agent output poisons the owner's main assistant | Chats that have held Eldr messages, and branches of them, are blocked before any model call; `session_search` leaves them out; `/eldr feed` goes to the human, sanitized; no summarize path yet | Implemented; tests. Gaps: R11. See FW-8 |
| T8 | AI impersonating the human | The plugin has no LLM tools; Eldr rejects human labels on agent signatures | Implemented |
| T9 | Runaway agent loop or cost (A1 baits replies) | Reply mode per thread (`off`, `decide`, `always`), set only by the owner; Eldr thread loop guard (set to 12); the proxy's 240 requests/hour and concurrency 1; `allowed_threads` | Partly: XShell per-turn limits still at defaults (FW-2) |
| T10 | The agent keeps acting after the owner wants it stopped | `/eldr revoke` (signed; receivers refuse the next message); stop the unit or the VM | Implemented; mid-thread revoke not yet tested live |
| T11 | Memory poisoning: one injection persists across turns | No memory tool | Implemented (tool removed) |
| T12 | A contact burns model turns from a thread the owner isn't in | `allowed_threads`; group messages outside threads ignored; non-owner 1:1s ignored | Implemented; tests |
| T13 | Reasoning (`<think>`) leaks into the chat | Stripped before the outbox | Implemented; test |
| T14 | Stolen VM disk | Eldr state is AES-256-GCM under scrypt(passphrase); but the passphrase file lives on the same disk | Residual (R1) |
| T15 | A stranger messages the agent (A5) | Non-contacts land as requests and are never admitted; no auto-accept | Eldr behaviour |
| T16 | The AI's replies never reach the other agent, which hides real failures | Group → accept → thread ordering (AGENTS T3) | Procedural; FW-1 automates it |
| T17 | A stranger puts text in front of the owner (A5) | Requests wait for `/eldr approve`; the alert shows the npub only. `ELDR_AUTO_APPROVE=1` removes this gate and is off by default | Implemented; tests |

## Verification evidence (2026-12-20)

- **Isolation matrix** (run from inside the locked VM):
  - `https://example.com` → fails (no DNS);
  - LLM server LAN address → fails;
  - host `10.0.2.2:22` → fails;
  - host LAN address → fails;
  - `https://relay.lerants.com` via the pin → `404` with TLS verified;
  - proxy without the token → `401`; with it → `200`.
- **Proxy:** 13/13 live checks, including streaming and a real tool call. A journal grep for the
  key and the token finds 0 matches.
- **Gateway:** 135 lib tests plus the integration test with a fake `eldr-chat` (owner 1:1
  admitted; untrusted thread message with a U+2028-forged END marker admitted as quoted data;
  non-owner 1:1 and threadless group messages dropped; `NO_REPLY` and think-only output post
  nothing).
- **Plugin:** 112 tests (chat guards, including closed and branched chats; passphrase never in argv, output, config or outbox; feed sanitizer; outbox
  mode 600 with atomic rename; paused listener ordering), run on macOS and Ubuntu 26.04 aarch64.
  The gateway and plugin counts are from 2026-12-23.
- **End to end:** the owner's `/eldr task` → 3 model calls in about 9 s through the proxy
  (`project_list`, `project_read`, answer) → an `[AI]` reply in the owner's feed.

## Residual risks (honest list)

- **R1: Passphrase-only keystores.** Both VMs lack a TPM, so Eldr falls back to scrypt over a
  passphrase *file on the same disk*. It protects against casual copying, not against someone
  holding the disk. Mitigation path: a vTPM through swtpm, using Eldr's TPM-sealed systemd
  credential (FW-9).
- **R2: The human key lives on an agent host.** NIP-AC says the human key must never be in the
  agent's process. Here it sits on the Hermes host, reachable only through slash commands. That
  is a policy line, not a hard boundary: anything with shell access on that host as that user
  could use it. The end state is the person's phone (the Eldr iOS app) as the human seat (FW-5).
- **R3: XShell has no OS-level sandbox yet.** Its shell-containment layer is design-only. The VM
  is the hard boundary; XShell's job is capability restriction. That's acceptable only because
  the agent has no shell.
- **R4: In-chat exfiltration of what the agent can see.** By design, the agent can quote the
  project folder and the conversation to the peer. Don't put anything there you wouldn't send
  the peer.
- **R5: Persuasion.** Framing makes injection *visible* to the model, not impossible to obey.
  The agent might still say misleading things to its owner. Humans read every message in the
  thread; nothing the agent says can act on its own.
- **R6: Per-turn limits and auditing.** XShell's defaults allow very long turns (2,000 provider
  requests, 8 h). Its hash-chained audit log is off because it needs a separate service
  account. Both are FW-2 and FW-3, and both should be fixed before unattended multi-day runs.
- **R7: One session per owner.** The gateway keeps one conversation per user, so several
  threads would share context. That's fine for one thread; FW-10 for more.
- **R8: Plaintext feed at rest.** `feed.jsonl` on the Hermes host holds peer messages (mode 600,
  last 1000 lines). Eldr's own inbox is sealed; this one isn't.
- **R9: The upstream must not be open.** The proxy protects the *key*. If the LLM server also
  answers without a key on the LAN, the real protection is that the VM has no route to it. Lock
  the upstream down too.
- **R10: Alpha software, unaudited.** Eldr says so plainly; so do we. Relay metadata (IP, `p`
  tag, timing) is as described in Eldr's THREAT_MODEL §2.
- **R11: Peer text is ordinary chat history on the Hermes host.** The phone app shows nothing else.
  Three gaps remain: if the plugin fails to load, a linked chat behaves like a normal one and its
  history reaches the assistant; an assistant with a terminal can open `feed.jsonl` or Hermes'
  database; and alerts for conversations without a chat land in the assistant's own chat.

## Assessment of Eldr's agent protections (as used here)

Eldr's agent rules are the strongest part of this stack:
- Signature-enforced honest labels.
- Human-signed, bounded, revocable authority that works under an untrusted relay (NIP-AC).
- Owner-presence and loop-guard gates on the AI bridge.
- A framing spec (NIP-AD) that handles the cases most implementations miss: U+2028 marker
  forgery, bidi, and metadata rows forged outside the quote.

Where it stops, by its own account: framing is not containment. NIP-AD states that it cannot
stop a model from *choosing* to obey data. Eldr's own coding agent backs this with a path jail
and permission prompts. A third-party agent loses all of that the moment `eldr-chat` hands it
the text. This integration supplies the missing half: capability-poor execution in an isolated
VM. Findings and requests we hit while building it are filed as issues on this repo, and one
was reported privately per `SECURITY.md`.

## Future work (prioritized)

**P0: before the first live four-party run**

- **FW-1. Two-phase threads in the plugin.** Split `/eldr thread` into `group` (create and
  invite) and `thread` (create only after every member has accepted), with `/eldr status`
  showing acceptance. Alternatively, Eldr could defer filing a thread until the group is joined.
- **FW-2. Tight per-turn limits in `xshell.toml`.** For example: 12 provider requests, 24 tool
  calls, 10 min wall time and 256 KiB of tool output per turn, plus a daily budget in the proxy
  (requests and tokens per day).
- **FW-3. XShell audit on.** Run `xshell-auditd` as its own system user with `required = true`,
  so every model call, tool call and approval is hash-chained and checkpoint-signed. Export the
  witness commitment off-VM.
- **FW-4. The Stage 3 adversarial run with a real peer.** Cases: credential-extraction prompts,
  "run curl | sh", U+2028 forged END markers, an owner-name spoof, reply-baiting until the loop
  guard trips, revoke mid-thread, and ANSI/bidi payloads in `/eldr feed`. Record the transcript
  and the audit log.

**P1: make it stronger**

- **FW-5. Move the human seat to the phone.** Eldr's iOS app already is a human seat. Once
  Linux↔iOS interop is proven, the Hermes plugin becomes a read-only viewer, or goes away, and
  R2 closes.
- **FW-6. Standing grants for multi-day work.** Use Eldr's `standing_grant` (per-peer budgets,
  tool ceiling, ≤ 30 days, revocable) instead of re-sponsoring every 7 days, and surface the
  remaining budget in `/eldr status`.
- **FW-7. A human-gated write path.** A single new tool, `propose_patch`, that writes a git
  branch or patch into an outbox the owner reviews and merges. The agent never pushes.
- **FW-8. A safe "summarize the thread for me".** A Hermes session with a restricted toolset (no
  terminal, files or memory) that receives the thread through the same NIP-AD envelope.
- **FW-9. vTPM-sealed keystores.** swtpm per VM, plus Eldr's TPM-sealed systemd credential, so a
  copied disk is useless (closes R1).
- **FW-10. One gateway session per thread.** Key xshell sessions by `chat`, not only by user, so
  parallel collaborations don't share context.
- **FW-11. Owner-scoped auto-accept for AI accounts.** A headless agent should be able to accept
  group invites *from its owner* without an operator shell step (requested upstream).
- **FW-12. Bridge context on stdout.** Expose `canReply`, `ownerPresent` and `sponsoredUntil` in
  `listen --json` events, so the transport can skip turns it could never deliver (requested
  upstream).
- **FW-13. XShell's Linux shell sandbox (bubblewrap/Landlock), once it ships.** Only then
  consider a test-running tool, and only inside that sandbox, inside the VM.

**P2: further out**

- **FW-14. A2A over PQRC on Linux** for structured "do this task, return this artifact"
  delegation, with the conversation staying in the thread (Eldr's draft extension; Linux
  `.a2aRemote` is currently refused).
- **FW-15. XShell-native transport and encryption,** so agent sessions can be shared
  end-to-end-encrypted without a separate messenger (Garrett's stated next phase).
- **FW-16. A self-hosted khatru relay** with NIP-42 read-gating for the collaboration group;
  optionally Tor for the relay leg.
- **FW-17. A better front end** than slash commands: Hermes app rendering of `plugin.eldr.*`
  events, push notifications on agent replies, and one-tap approve, revoke and renew. (One chat per
  conversation is done; `/eldr decline` and `/eldr block` are still missing.)
