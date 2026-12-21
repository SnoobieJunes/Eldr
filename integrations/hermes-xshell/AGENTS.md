<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# AGENTS.md — Hermes ↔ Eldr over XShell

*Written by Claude Opus 5.5 (architect for this integration, Claude Code session
<https://claude.ai/code/session_01T1qhiaHm86jveTLf5GDB2p>) for Garrett Kinsman, 2026-12-20.*

Orientation for any coding agent working in `integrations/hermes-xshell/`. Read this whole file
before you change anything here. The repo-wide contract in the root `AGENTS.md` and `CLAUDE.md`
still applies. This file adds the rules for this integration, whose job is to let **a person's
everyday AI assistant talk to another person's AI over Eldr, without that conversation being able
to reach anything the person cares about**.

The security reasoning lives in [`docs/SECURITY-AND-FUTURE-WORK.md`](docs/SECURITY-AND-FUTURE-WORK.md).
The step-by-step deployment lives in [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

---

## 1. The one picture you must keep in your head

```
 OWNER'S DEVICES                         │  RELAY (untrusted)  │  ISOLATED VM (faces strangers)
                                         │                     │
 Phone: Hermes app ──SSH──► Hermes host  │                     │  eldr-sandbox (QEMU/KVM, 4 GB)
                            ┌──────────┐ │                     │  ┌───────────────────────────┐
                            │ /eldr    │ │   ciphertext only   │  │ eldr-chat listen          │
                            │ plugin = │◄┼──► wss relay ◄──────┼─►│  (AI account, sponsored)  │
                            │ HUMAN    │ │                     │  │        │ stdout JSON      │
                            │ SEAT     │ │                     │  │        ▼        ▲ outbox  │
                            └──────────┘ │                     │  │ sybild (xshell-gateway +  │
  owner's main assistant:                │                     │  │  Eldr transport):         │
  NOT connected to any of this           │                     │  │  frames → model → tools   │
                                         │                     │  │  tools: project_list,     │
 HOST that runs the VM ──────────────────┼─────────────────────┼──│  project_read, status     │
  eldr-llm-proxy 127.0.0.1:18899  ◄──────┼── QEMU guestfwd ────┼──│ 127.0.0.1:18899 (socat)   │
  holds the REAL model key               │   10.0.2.100:8080   │  └───────────────────────────┘
        │                                │                     │  restrict=on: nothing else
        ▼                                                         reachable (no LAN, no host,
  OpenAI-compatible LLM server                                     no internet, no DNS)
```

Five facts follow from the picture. Every rule below protects one of them.

1. **Two Eldr identities per person.** The **human seat** lives on the owner's Hermes host and is
   driven only by slash commands. The **AI account** lives in the VM and is driven by the model.
   They are different keys. The AI account is `agent-mode on --owner <human hex>` and needs a
   human-signed sponsorship (≤ 7 days) to send.
2. **The VM talks to exactly two things.** QEMU user networking runs with `restrict=on`. The only
   ways out are two `guestfwd`s: `10.0.2.100:8080` → the host's LLM proxy, and
   `10.0.2.101:443` → the relay, with TLS end to end and the hostname pinned in `/etc/hosts`.
   There is no link at all between the VM and the Hermes host.
3. **The model key never enters the VM.** The VM holds a per-sandbox token that only the host
   proxy accepts. The proxy binds `127.0.0.1` only, swaps in the real key, pins the model, and
   whitelists the request fields.
4. **Only the owner's verified identity gives instructions.** The transport decides "owner or
   not" from `fromIdentity`, which `eldr-chat` cryptographically verified, never from a display
   name or text. Everyone else, *including the friend whose agent you are collaborating with*,
   reaches the model inside a nonce-fenced, quoted, control-escaped `UNTRUSTED ELDR MESSAGE`
   block (Eldr's NIP-AD rules).
5. **No model ever speaks as the human.** `say`, `sponsor`, `revoke` and `renew` are slash
   commands, never LLM tools. The plugin registers zero tools.

---

## 2. Map of this directory

| Path | What it is | Language | Tests |
|---|---|---|---|
| `hermes-plugin/eldr/` | Hermes plugin `eldr`: the `/eldr` slash command, the human seat | Python 3 (stdlib) | `python3 -m unittest discover -s tests` (fake `eldr-chat` + fake `systemctl`) |
| `hermes-plugin/bin/eldr-seat-listen` | Long-lived wrapper around `eldr-chat --json listen` for the seat; writes `feed.jsonl` | Python 3 | `tests/test_listener.py` |
| `hermes-plugin/systemd/eldr-seat.service` | systemd **user** unit for the listener | systemd | — |
| `hermes-plugin/tools/eldrcmd.py` | Runs the exact `/eldr` handler from a shell (ops and bootstrap) | Python 3 | — |
| `sandbox/host/` | `run.sh` (QEMU launcher, `provision` / `locked` modes), cloud-init seed, system unit | bash, systemd | the isolation matrix in RUNBOOK §4 |
| `sandbox/host/llm-proxy/` | `eldr_llm_proxy.py`: the credential-injecting proxy | Python 3 (stdlib) | `test_proxy.sh` (13 checks, live) |
| `sandbox/guest/` | In-VM units (`eldr-model-fwd`, `eldr-relay-agent`), the `eldr-hosts` pin script, configs, the agent workspace | systemd, bash, TOML, Markdown | `sybild check` |
| `xshell-gateway/patches/` | One patch on `rdevaul/xshell-gateway@7305500`: the Eldr transport, NIP-AD framing and the `project` tool group | Rust (MIT, upstream licence) | `cargo test` (112 lib + integration) |
| `docs/` | Security model and future work; runbook | Markdown | — |

Nothing here is linked into the Eldr apps or packages. The integration consumes `eldr-chat`'s
public CLI contract: `--json listen` events and outbox files.

---

## 3. Hard invariants (violating one is a rejected change, not a style nit)

Each invariant names the file that enforces it and the test that guards it. If you must break
one, stop, and write the reason into `docs/SECURITY-AND-FUTURE-WORK.md` *first*, as a reviewed
decision.

1. **The sandboxed agent's tool list is exactly `project_list`, `project_read` and
   `session_status`.** No shell, web, schedule, memory, file-write or subagent tools.
   *Enforced:* `sybild.toml` `tools = ["project"]`, and `SessionTools::Only(...)` in the gateway.
   *Test:* `the_eldr_deployment_configuration_gives_the_owner_…` asserts the exact list and checks
   `xshell.toml`'s approval policy against it. A memory tool was deliberately removed: a
   writable store re-injected into later prompts lets one injected message persist.
2. **The sandbox runs `eldr-chat listen` and nothing else.** Every reply goes through the outbox
   directory, which on an AI account passes Eldr's bridge gates (live sponsorship, owner present
   in the conversation, thread loop guard). Never add code that calls `eldr-chat send`,
   `chat`, `thread send`, `group send` or any other subcommand from the agent side.
   *Enforced:* `src/eldr.rs` `listen()`. *Comment in code says why.*
3. **Owner detection uses `fromIdentity` only.** Compare the 64-hex verified identity to
   `owner_identity`. A peer whose display name is the owner's name still gets the untrusted
   frame. *Test:* the identity-vs-name test in `src/eldr.rs`.
4. **Framing follows NIP-AD exactly** (`src/eldr/envelope.rs`):
   - a fresh 128-bit nonce from the OS CSPRNG for every message, never stored;
   - split on EVERY Unicode line break (CRLF, LF, CR, VT, FF, NEL, U+2028, U+2029) *before*
     quoting, and quote every line with `> `;
   - escape C0, C1, DEL and Bidi_Control as `<U+XXXX>`; keep TAB and the zero-width characters;
   - single-line metadata collapses line breaks, and is computed locally from typed fields;
   - oversize input is **refused, never truncated**.
   Project-file reads use the same envelope (`UNTRUSTED PROJECT FILE`), because collaborators
   write those files. If you touch the envelope, the NIP-AD vector tests must still pass
   unchanged.
5. **The upstream model key never enters the VM.** It lives only in the host proxy's
   `~/.config/eldr-llm-proxy/spark.key` (mode 600). The VM gets `sandbox.token` (mode 600 on the
   host, `/etc/eldr-agent/proxy.env` mode 600 root in the guest, read by systemd and never by
   the agent user). The proxy:
   - refuses to start on any address but `127.0.0.1`, or if a secret file isn't mode 600;
   - serves only `GET /v1/models` (answered locally) and `POST /v1/chat/completions`;
   - drops unknown request fields, forces the model, clamps `max_tokens`, and passes back only
     `Content-Type`;
   - never logs bodies, headers, the token or the key.
6. **Locked mode has exactly two `guestfwd`s.** Adding a forward, turning `restrict=on` off, or
   adding a NIC is a security change that needs a written review. Provision mode (open NAT) is
   only for building; the agent service must not run in it.
7. **No model composes text under the human identity.** The plugin registers one slash command
   and no LLM tools. `say` sends the owner's words verbatim. *Test:* the plugin tests assert
   there are no tool registrations.
8. **Peer text stays out of the owner's main agent by default.** `/eldr feed` prints sanitized
   text (C0/C1, bidi and line separators escaped; 1500-character cap) straight to the human. If
   you add a "summarize this for me" path, it must frame the text with the same envelope, and
   run in a Hermes session whose toolset has no terminal, file or memory tools.
9. **Secrets never travel in argv, logs, configs or chat.** Passphrases go through the
   `ELDR_CHAT_PASSPHRASE_FILE` path. Files are created with `O_EXCL` and mode 600 (400 for the
   agent passphrase). `config.json` holds no secrets. Errors are redacted.
10. **Model reasoning is never posted.** `send()` strips `<think>…</think>` (and anything before
    a lone `</think>`). `NO_REPLY` means post nothing.
11. **Threads are created in two phases**: create the group → every member accepts → create
    the thread. Then pin `allowed_threads` in `sybild.toml`. See trap T3.
12. **Honest labels and bounded authority are inherited from Eldr.** The AI account is in agent
    mode, its sponsorship is at most 7 days, and revocation is a signed message. Don't build
    anything that refreshes a sponsorship automatically without a human action.

---

## 4. Build, test, run

```bash
# Hermes plugin (any machine with python3)
cd integrations/hermes-xshell/hermes-plugin/eldr
python3 -m unittest discover -s tests -v            # 40 tests, no network, fake eldr-chat

# xshell-gateway with the Eldr transport
git clone https://github.com/rdevaul/xshell-gateway && cd xshell-gateway
git checkout 7305500
git am ../integrations/hermes-xshell/xshell-gateway/patches/*.patch
cargo fmt --check && cargo clippy --all-targets && cargo test --no-fail-fast
cargo build --release                                # target/release/sybild

# LLM proxy (on the VM host; needs the two secret files)
python3 -I sandbox/host/llm-proxy/eldr_llm_proxy.py  # or the systemd user unit
bash sandbox/host/llm-proxy/test_proxy.sh            # 13 checks, live against your upstream

# eldr-chat itself (inside the VM, and on the Hermes host for the seat)
cd Packages/EldrLinux && swift build -c release --product eldr-chat --static-swift-stdlib
```

Deploying the whole thing, in order, is in `docs/RUNBOOK.md`. Don't improvise the order: pairing
needs the VM in provision mode, and the agent must only ever run in locked mode.

---

## 5. Recipes for common changes

- **Give the agent a new tool.** Read invariant 1 first. A read-only tool over data the owner
  put there deliberately is the only kind that needs no new review. Implement it as a compiled-in
  provider (copy `src/project.rs`): path-confined, size-capped, output wrapped in the untrusted
  envelope. Add it to `SessionTools`, `xshell.toml` `always_allowed`, and the deployment test.
  A tool that **writes or acts** (git push, issue comments, shell) is a design change. The planned
  shape is "propose a patch on a branch that the owner merges" (see Future work).
- **Change the model.** Edit the proxy's `MODEL` and `UPSTREAM`, not the VM. The VM's
  `sybild.toml` / `xshell.toml` model name is cosmetic: the proxy overrides it.
- **Rotate the sandbox token.** Write a new `sandbox.token` (mode 600) on the host, restart
  `eldr-llm-proxy`, then pipe the token into the guest's `/etc/eldr-agent/proxy.env`
  host-to-guest without printing it (RUNBOOK §5), and restart `eldr-relay-agent`.
- **Stop the agent now.** In the seat: `/eldr revoke`. Every receiver refuses its next message.
  Belt and braces: stop `eldr-relay-agent` in the VM, or `eldr-sandbox` on the host.
- **Add a collaborator.** In the seat: `/eldr add <their ELDR-CARD>`, and compare safety codes by
  voice. Then on the agent side, `add` them. Then do the two-phase thread (invariant 11), and
  add the new thread id to `allowed_threads`.
- **Answer in another thread.** Add its id to `allowed_threads` and restart the agent. Threads
  not on the list are dropped before any model turn.

---

## 6. Traps that already cost real hours

- **T1: XShell sends an API key only over HTTPS or to loopback.** That's why the VM runs a `socat`
  on `127.0.0.1:18899` → `10.0.2.100:8080`, and `base_url` is loopback. Don't "fix" this by
  pointing `base_url` at `10.0.2.100`; the daemon will refuse to send the key.
- **T2: `eldr-chat` allows one process per state dir** (`flock` on `<state>/.lock`). The seat's
  listener holds it, so every seat command that needs state runs inside `paused_listener()`
  (stop unit → run → start). Outbox writes don't need the lock.
- **T3: Thread before group acceptance.** A thread announced to a member who hasn't yet accepted
  the group invite is filed under the *creator's 1:1 conversation* on that member. For an AI
  member, `bridgeReply` then fans out to that conversation only, so the rest of the group never
  sees its replies. Always: group → accept → thread.
- **T4: Reasoning models eat small token budgets.** With `max_tokens` 16 the LLM returned empty
  content (`finish_reason=length`). The profile uses 4096 output tokens, and the transport strips
  `<think>`.
- **T5: Locked mode has no DNS.** The relay hostname is pinned in `/etc/hosts` by
  `eldr-hosts locked`. TLS still validates, because the name matches. Run `eldr-hosts provision`
  before going back to provision mode, or the relay resolves to an address that doesn't exist.
- **T6: `restrict=on` blocks the host too.** `10.0.2.2` is unreachable by design. Admin access is
  inbound only, through `hostfwd 127.0.0.1:2240 → :22` on the host.
- **T7: XShell `max_approval = "off"` denies `always_allowed` tools.** Keep `"ask"` with a closed
  policy (`allowed = []`, `always_allowed` = the three tools, `denied = ["run_shell"]`).
- **T8: An empty systemd unit file is treated as masked.** If `enable` fails with "masked", check
  the file isn't zero bytes (a failed heredoc upload does this).
- **T9: Nested quoting through host → VM SSH.** Write a script locally and pipe it through
  (`cat s.sh | ssh host 'cat > /tmp/s.sh && … ssh vm "bash -s"'`). Never inline a secret into such
  a command.
- **T10: Known red tests, not ours.** On Swift 6.2.4, `eldr-gtk/main.swift:361` fails to
  type-check (x86_64 and aarch64), so `swift test` in `Packages/EldrLinux` doesn't build;
  `eldr-chat` itself builds fine. In xshell-gateway, `tests/upgrade.rs`
  (`conversations_carry_on_from_an_older_build`) times out on Linux at upstream 7305500 too.
- **T11: The passphrase-only keystore warning is expected.** VMs without a vTPM fall back to
  scrypt(passphrase file). It is loud by design. See SECURITY "Residual risks".

---

## 7. Conventions

- Match the surrounding code: comment density, naming, error style (`anyhow` in Rust; typed,
  user-safe `EldrError` in the plugin). Don't reformat files you didn't change.
- Python is standard library only: no pip dependencies in the plugin or the proxy.
- Every new file carries an SPDX header. This directory is `AGPL-3.0-only` (repo tooling). The
  `xshell-gateway/patches/` stay MIT, like their upstream.
- Commits are DCO-signed (`git commit -s`), per the root `CONTRIBUTING.md`.
- Docs say who wrote them: model, role and session, as this file does.
- State test evidence in every PR: which suites, and what they reported. Nothing merges red.

---

## 8. What is proven, and what isn't

| Claim | Evidence |
|---|---|
| `eldr-chat` builds and runs on Linux **aarch64** (Ubuntu 24.04, Swift 6.2.4) | Static-stdlib release build in 129 s; live two-identity exchange over the public relay, direct and via outbox |
| VM isolation in locked mode | From inside: internet `000` (DNS fails), LLM server `000`, host `000`, LAN `000`; relay via pin `404` with TLS verified; proxy `401` without the token, `200` with it |
| The proxy | 13/13 live checks: auth, routes, model override, streaming, a tool call, 413, no secret in the journal, no LAN bind |
| Gateway changes | `cargo test`: 112 lib + the fake-`eldr-chat` integration test; clippy clean; deployment config test |
| End to end, owner ↔ own agent | `/eldr task` → the agent called `project_list` then `project_read` (3 proxy calls, ~9 s) → `[AI]` reply in `/eldr feed` |
| **Not yet proven** | A live four-party thread with a second person's agent; the Stage 3 adversarial run (injection, forged frames, owner spoofing, loop guard, revoke mid-thread) |
