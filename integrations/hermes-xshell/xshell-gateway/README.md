# xshell-gateway: Eldr transport (patches)

Two patches that add an Eldr transport to `sybild`, the gateway in
[xshell-gateway](https://github.com/rdevaul/xshell-gateway). With them, the assistant
answers in Eldr threads through `eldr-chat`, and it gets a read-only `project` tool group.

## Base

- Upstream: https://github.com/rdevaul/xshell-gateway
- Base commit: `7305500488d2092f4e94e7657ec1c5c6e5f831c6`
  ("Merge pull request #10 from rdevaul/feat/images")
- `0001-Add-an-Eldr-transport-and-a-read-only-project-tool-g.patch`, made on top of that commit:
  - the Eldr transport (`src/eldr.rs`, `src/eldr/envelope.rs`);
  - the `project` tool group (`src/project.rs`);
  - the `[eldr]` config section;
  - the `deploy/eldr/` example config and workspace, where the deployed user gets only
    `project_list`, `project_read` and `session_status`, under a closed approval policy;
  - tests (`tests/eldr.rs` plus unit tests).
  It also pins the xshell dependencies to rev 51fa9487 in `Cargo.lock`.
- `0002-Add-per-thread-reply-modes-set-by-the-owner.patch`, on top of 0001: reply modes
  (`src/eldr/modes.rs`). In a 1:1 chat the owner sends `/mode <thread-id> off|decide|always`. `off`
  admits only the owner's messages that tag the agent, `decide` (the default) lets the model answer
  or stay silent, and `always` tells it to answer. The mode is applied before any model turn, and
  survives a restart. `/mode` from anyone else has no effect.

## What the transport does

- Runs one long-lived `eldr-chat --json --state <dir> listen` child and reads one JSON line per
  event. Only `message` events are admitted: messages in a listed thread (`[eldr] allowed_threads`,
  empty means any thread) or the owner's one-to-one chat.
- Every other sender is untrusted. Their text is framed per NIP-AD: per-read nonce markers, quoted
  lines, escaped control and bidi characters, and refused rather than truncated when too long.
- Replies are written atomically into an outbox directory for `listen` to send, so every reply
  passes the AI account's bridge gates. No other `eldr-chat` subcommand is ever run.

## Apply and build

```sh
git clone https://github.com/rdevaul/xshell-gateway.git
cd xshell-gateway
git checkout -b eldr-transport 7305500488d2092f4e94e7657ec1c5c6e5f831c6
git am /path/to/integrations/hermes-xshell/xshell-gateway/patches/*.patch
cargo build --release --locked        # produces target/release/sybild
cargo test --no-fail-fast 2>&1 | grep "test result"
```

`rust-toolchain.toml` pins Rust 1.98.0. Install it with rustup, which builds with that pin.

Checked on this base: `git am` applies both patches with no conflict; `cargo fmt --check` and `cargo clippy --all-targets` are clean; 135 lib tests plus the integration tests pass. On macOS (debug build,
cargo 1.100.0 from Homebrew, no rustup) all unit and integration tests pass, including
`tests/upgrade.rs`. On a Linux x86_64 VM (release build, Rust 1.98.0) `tests/upgrade.rs`
`conversations_carry_on_from_an_older_build` times out after 30 s. That happens on the unpatched
base commit too, so it predates these patches. The cause is not established.

## Deploy example

`deploy/eldr/` holds an example `sybild.toml`, `xshell.toml` and workspace files. They use the
placeholders `REPLACE_WITH_OWNER_IDENTITY_HEX`, `<MODEL_ID>`, `<OWNER_NAME>`, `<AGENT_NAME>`
and Eldr's default relay `relay.lerants.com`. The tests use the fixture owner name `Pat`. For a full deployment, see
the sandbox kit in `../sandbox/` and the runbook in `../docs/RUNBOOK.md`.

## License

The patches are MIT-licensed, like upstream xshell-gateway (MIT License, Copyright (c) 2026
xshell-gateway contributors, project by Richard DeVaul). They carry no SPDX header, so they keep
the upstream license text.
