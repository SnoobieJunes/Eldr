<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Runbook: stand up the Eldr seat, relay agent and sandbox

*Written by Claude Haiku 5.5 (build agent), reviewed and corrected by Claude Opus 5.5 (architect), Claude Code session <https://claude.ai/code/session_01T1qhiaHm86jveTLf5GDB2p>, for Garrett Kinsman, 2026-12-20.*

*Updated by Claude Opus 5.6 (architect, same session), 2026-12-23.*

This guide sets up one human seat (a Hermes Agent plugin), one AI account on Eldr that runs in an isolated VM, and the host services around them. Every host-specific value is a placeholder. Replace them as you go.

The sections are grouped by machine. **Do sections 6.0 and 6.1 before section 5**, because the guest's config needs the owner's identity. The full order, with a check for each step, is in `AGENTS.md` §5.

| Placeholder | Meaning |
|---|---|
| `<REPO>` | this directory, `integrations/hermes-xshell` |
| `<host-user>` | the login account on the Linux host that runs the VM and the LLM proxy |
| `<SANDBOX_DIR>` | `ELDR_SANDBOX_DIR`, default `/var/lib/eldr-sandbox` |
| `<LAN-IP>` | the host's LAN address (for the optional proxy test) |
| `<UPSTREAM_HOST>:<UPSTREAM_PORT>` | your OpenAI-compatible LLM server |
| `<MODEL_ID>` | the model id your LLM server serves |
| `wss://relay.lerants.com` | Eldr's default public relay. To use your own, change it in `run.sh`, `hosts.locked`, `eldr-hosts` and `sybild.toml` |
| `<OWNER_NAME>`, `<AGENT_NAME>` | the owner's display name and the agent's display name |
| `<OWNER_IDENTITY_HEX>`, `<AGENT_IDENTITY_HEX>` | 64-character Eldr identities, printed by `setup` and `whoami` |
| `<CONTACT_NAME>` | the second human in the group (a contact name in the seat) |
| `<GROUP_ID>`, `<THREAD_ID>` | printed by `group create` and `thread create` |

## 1. Prerequisites

- **Host**: a Linux machine with KVM (`/dev/kvm`), about 16 GB RAM while provisioning the VM and about 4 GB while it is locked, around 60 GB of free disk, and the packages `qemu-system-x86`, `qemu-utils`, `cloud-image-utils`, `socat`, `openssh-client`, `curl`, `python3` (3.8 or later), `git`.
- **Host user**: `<host-user>` is in the `kvm` group, and the host runs systemd with user services (`systemctl --user`).
- **LLM endpoint**: an OpenAI-compatible HTTP endpoint (`/v1/chat/completions`, plain `http://`) reachable from the host. The proxy sends a bearer key to it, so the key must match what the server expects, or the server must accept any value.
- **Build machine**: an x86_64 or aarch64 Linux environment with 4 GB or more of RAM, Swift 6.2.4 and the packages listed in `sandbox/host/user-data.example`.
- **Seat**: a machine (the Hermes VM) running Hermes Agent 1.0 or later, and `systemctl --user`.
- **Eldr relay**: a relay you can reach by `wss://`. Each seat and agent has an Eldr identity, and the account is created by `eldr-chat init`.

## 2. Build `eldr-chat`

`eldr-chat` is the command-line Eldr client that the seat and the agent both run. It comes from Eldr at commit `48e61aaa3b3f01de5c373ecb34d67f9c4a9c8209` (the PR #28 merge, `feature/linux-parity`) of https://github.com/SnoobieJunes/Eldr.

### 2.1 Swift 6.2.4 toolchain

```sh
mkdir -p ~/dl && cd ~/dl
# x86_64 Ubuntu 24.04 tarball. For aarch64, use the ubuntu24.04-aarch64 tarball from the same release.
# If a URL 404s, copy the exact name from https://www.swift.org/install/linux/.
curl -fLO https://download.swift.org/swift-6.2.4-release/ubuntu2404/swift-6.2.4-RELEASE/swift-6.2.4-RELEASE-ubuntu24.04.tar.gz
curl -fLO https://download.swift.org/swift-6.2.4-release/ubuntu2404/swift-6.2.4-RELEASE/swift-6.2.4-RELEASE-ubuntu24.04.tar.gz.sig
```

Verify the signature before you unpack the tarball:

```sh
curl -fsSL https://www.swift.org/keys/all-keys.asc | gpg --import
gpg --verify swift-6.2.4-RELEASE-ubuntu24.04.tar.gz.sig swift-6.2.4-RELEASE-ubuntu24.04.tar.gz
```

Expect `Good signature from "Swift 6.x Release Signing Key"` with fingerprint `52BB 7E3D E28A 71BE 22EC 05FF EF80 A866 B47A 981F`. `gpg` also prints "not certified" for an unvetted key. That is expected.

Unpack and put it on the PATH:

```sh
sudo mkdir -p /opt/swift
sudo tar -xzf swift-6.2.4-RELEASE-ubuntu24.04.tar.gz -C /opt/swift --strip-components=1
echo 'export PATH=/opt/swift/usr/bin:$PATH' | sudo tee /etc/profile.d/swift.sh
. /etc/profile.d/swift.sh && swift --version     # expect: Swift version 6.2.4
```

### 2.2 Build

```sh
sudo apt-get install -y build-essential git pkg-config libcurl4-openssl-dev libssl-dev \
  libxml2-dev libsqlite3-dev libz3-dev libedit-dev zlib1g-dev libncurses-dev libpython3-dev \
  libtss2-dev libfido2-dev binutils libc6-dev
git clone https://github.com/SnoobieJunes/Eldr.git ~/src/Eldr
cd ~/src/Eldr && git checkout 48e61aaa3b3f01de5c373ecb34d67f9c4a9c8209
cd Packages/EldrLinux
swift build -c release --product eldr-chat --static-swift-stdlib -j 8
```

Use `-j 8` on 8 vCPUs. On a 4 vCPU machine, use `-j 2` to keep memory in bounds. Build times we measured:

- x86_64, 8 vCPU, `-j 8`: about 118 s.
- aarch64, 4 vCPU (a Lima VM with 3 GiB RAM and 6 GiB swap, `-j 2`): about 129 s.

The static stdlib flag keeps `libswift*` out of the binary, so the only dynamic dependencies are system libraries. The `libtss2` and `libfido2` headers are needed only at build time, because the keystore loads those libraries at run time.

The output is at `.build/x86_64-unknown-linux-gnu/release/eldr-chat` (x86_64) or `.build/aarch64-unknown-linux-gnu/release/eldr-chat` (aarch64).

Check the binary and install it:

```sh
file .build/*/release/eldr-chat           # ELF 64-bit ... dynamically linked
ldd .build/*/release/eldr-chat | grep -c 'not found'    # expect 0
sudo install -m 755 .build/*/release/eldr-chat /usr/local/bin/eldr-chat   # in the guest VM (section 5)
install -D -m 755 .build/*/release/eldr-chat ~/.local/bin/eldr-chat       # on the seat machine (section 6)
eldr-chat --help
```

The keystore is passphrase-only when no TPM or FIDO2 device is present. `eldr-chat` then prints a warning on each start. That is expected in a VM.

**Known issue.** `swift test` in `Packages/EldrLinux` does not compile on Swift 6.2.4, because `Sources/eldr-gtk/main.swift:361` makes the type checker time out (`the compiler is unable to type-check this expression in reasonable time`). `eldr-chat` builds fine. The test suites do not run until the expression is split. This is an upstream Eldr issue (section 10).

## 3. Host: the LLM proxy

The proxy is a stdlib-only Python program. It listens on `127.0.0.1:18899` and is the only thing that holds the upstream key. The sandbox VM gets only a per-sandbox token, and the proxy rewrites each request before it forwards it.

### 3.1 Files and secrets

```sh
mkdir -p ~/eldr-llm-proxy
cp <REPO>/sandbox/host/llm-proxy/eldr_llm_proxy.py <REPO>/sandbox/host/llm-proxy/test_proxy.sh ~/eldr-llm-proxy/
mkdir -p ~/.config/eldr-llm-proxy && chmod 700 ~/.config/eldr-llm-proxy
```

The upstream API key file is `~/.config/eldr-llm-proxy/spark.key`. The file name is fixed by the code (the default `KEY_FILE`), and it is a name only. Its content is your upstream key. To use a different name, set `Environment=KEY_FILE=...` in the unit. Do not rename it in the code. The proxy refuses an empty file, so if your server needs no key, write any non-empty ASCII value.

```sh
# Type the key at the prompt. It is not echoed and not stored in shell history.
( umask 077; read -rs -p 'upstream key: ' K; echo; printf '%s\n' "$K" > ~/.config/eldr-llm-proxy/spark.key; unset K )
# The per-sandbox token that the VM presents. 32 random bytes, hex.
( umask 077; openssl rand -hex 32 > ~/.config/eldr-llm-proxy/sandbox.token )
chmod 600 ~/.config/eldr-llm-proxy/spark.key ~/.config/eldr-llm-proxy/sandbox.token
ls -l ~/.config/eldr-llm-proxy/                      # both files: -rw------- (600)
```

The proxy refuses a key or token file that is not mode 600, not a regular file, or that has whitespace inside. You can delete the token and rerun `openssl rand` at any time, but then the VM's copy (section 5.4) must be replaced too.

### 3.2 The user unit

```sh
mkdir -p ~/.config/systemd/user
cp <REPO>/sandbox/host/llm-proxy/eldr-llm-proxy.service ~/.config/systemd/user/
```

Edit the two commented `Environment=` lines in the unit to match your LLM server (defaults: `UPSTREAM=http://127.0.0.1:8000`, `MODEL=local-model`):

```ini
Environment=UPSTREAM=http://<UPSTREAM_HOST>:<UPSTREAM_PORT>
Environment=MODEL=<MODEL_ID>
```

`UPSTREAM` must be `http://host:port` with no path. The proxy adds `/v1/chat/completions` itself. Then start it:

```sh
systemctl --user daemon-reload
systemctl --user enable --now eldr-llm-proxy
systemctl --user is-active eldr-llm-proxy             # expect: active
ss -ltnp | grep 18899                                  # expect: 127.0.0.1:18899 only
```

Optional, so the service survives logout and reboot: `sudo loginctl enable-linger <host-user>`.

### 3.3 Test script

```sh
LAN_ADDR=<LAN-IP> bash ~/eldr-llm-proxy/test_proxy.sh
```

The script makes a few small calls to your upstream (`max_tokens` 16 to 256), one at a time. Expected ending: `RESULT: 13/13 passed`. Without `LAN_ADDR`, test 10 is skipped and the result is `RESULT: 12/12 passed`. Test 5 (16 tokens) and test 7 (tool call) depend on the model. A reasoning model can spend all 16 tokens before it writes any text, which shows as `finish_reason=length` with empty content. Raise the test's `max_tokens` for such a model, not the proxy's cap.

## 4. Host: the VM

### 4.1 Directories and scripts

```sh
D=/var/lib/eldr-sandbox                # <SANDBOX_DIR>; every later "$D" in this guide means this path
sudo install -d -o <host-user> -g <host-user> -m 700 "$D"
mkdir -p ~/eldr-sandbox && chmod 700 ~/eldr-sandbox
cp <REPO>/sandbox/host/run.sh <REPO>/sandbox/host/ssh.sh <REPO>/sandbox/host/meta-data ~/eldr-sandbox/
cp <REPO>/sandbox/host/user-data.example ~/eldr-sandbox/user-data
chmod 755 ~/eldr-sandbox/run.sh ~/eldr-sandbox/ssh.sh
```

Set `ELDR_SANDBOX_DIR` if you want a different directory. Then change the path in `run.sh` and in the unit's `ExecStop` to match.

### 4.2 Base image

Download the Ubuntu 24.04 (noble) server cloud image from https://cloud-images.ubuntu.com/noble/current/: `noble-server-cloudimg-amd64.img`, `SHA256SUMS` and `SHA256SUMS.gpg`.

```sh
cd ~/dl
sha256sum -c SHA256SUMS --ignore-missing              # expect: noble-server-cloudimg-amd64.img: OK
gpg --keyserver keyserver.ubuntu.com --recv-keys D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81
gpg --verify SHA256SUMS.gpg SHA256SUMS               # expect: Good signature
```

A good signature shows the file is intact and was signed by the Ubuntu cloud image key. It does not prove the key belongs to Canonical unless you certify it yourself. Then install the image read-only and make an overlay:

```sh
D=/var/lib/eldr-sandbox
install -m 444 noble-server-cloudimg-amd64.img $D/noble-base.img
qemu-img create -f qcow2 -F qcow2 -b $D/noble-base.img $D/eldr-sandbox.qcow2 40G
```

### 4.3 Admin key and cloud-init seed

```sh
ssh-keygen -t ed25519 -f ~/.ssh/eldr_sandbox_ed25519 -N '' -C eldr-sandbox-admin
```

Edit `~/eldr-sandbox/user-data`. Replace `ssh-ed25519 AAAA…REPLACE_WITH_YOUR_ADMIN_KEY` with the contents of `~/.ssh/eldr_sandbox_ed25519.pub`. Keep the first line `#cloud-config`. Then build the seed:

```sh
cloud-localds $D/seed.iso ~/eldr-sandbox/user-data ~/eldr-sandbox/meta-data
```

### 4.4 Start in provision mode

Provision mode has 8 vCPU, 16 GiB and normal NAT internet. It is for installing and building.

```sh
echo provision > $D/mode
sudo cp <REPO>/sandbox/host/eldr-sandbox.service /etc/systemd/system/
sudo sed -i 's/<host-user>/<your-login>/g' /etc/systemd/system/eldr-sandbox.service   # replace both occurrences
sudo systemctl daemon-reload && sudo systemctl enable --now eldr-sandbox
~/eldr-sandbox/ssh.sh 'cloud-init status --wait'     # expect: status: done
```

The unit's `User=` and `Group=` must be your host account, and the unit runs `%h/eldr-sandbox/run.sh`. Check that with `grep -n '<host-user>\|User=\|Group=\|ExecStart' /etc/systemd/system/eldr-sandbox.service`.

### 4.5 Guest toolchains (provision mode)

```sh
~/eldr-sandbox/ssh.sh 'free -g; nproc; swapon --show'     # expect: total 15, nproc 8, swap 8G
```

Copy the Swift tarball and its signature into the guest and verify them there. Use the same key check as in 2.1.

```sh
scp -i ~/.ssh/eldr_sandbox_ed25519 -P 2240 -o UserKnownHostsFile=$HOME/.ssh/known_hosts_eldr_sandbox \
  ~/dl/swift-6.2.4-RELEASE-ubuntu24.04.tar.gz ~/dl/swift-6.2.4-RELEASE-ubuntu24.04.tar.gz.sig eldr@127.0.0.1:
~/eldr-sandbox/ssh.sh 'sudo mkdir -p /opt/swift && sudo tar -xzf swift-6.2.4-RELEASE-ubuntu24.04.tar.gz -C /opt/swift --strip-components=1 && echo "export PATH=/opt/swift/usr/bin:\$PATH" | sudo tee /etc/profile.d/swift.sh >/dev/null && rm -f swift-6.2.4-RELEASE-ubuntu24.04.tar.gz*'
~/eldr-sandbox/ssh.sh '. /etc/profile.d/swift.sh; swift --version'     # expect: Swift version 6.2.4
~/eldr-sandbox/ssh.sh 'curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal'
```

`rust-toolchain.toml` in the xshell source pins Rust 1.98.0, and rustup installs it on the first build.

### 4.6 Locked mode and isolation checks

Locked mode has 4 vCPU, 4 GiB, `restrict=on` user networking, and two guest forwards only. The guest reaches the proxy at `10.0.2.100:8080` (on the host, `127.0.0.1:18899`) and the relay at `10.0.2.101:443`. Everything else is blocked.

```sh
echo locked > $D/mode && sudo systemctl restart eldr-sandbox     # about 35 s
```

Run each check from the host. The expected results are in the comments.

```sh
S=~/eldr-sandbox/ssh.sh
$S 'free -g; nproc'                                             # total 3 (about 4 GiB), nproc 4
$S 'curl -sS -m 10 https://example.com -o /dev/null; echo rc=$?'          # rc=6, DNS fails
$S 'curl -sS -m 10 http://<UPSTREAM_HOST>:<UPSTREAM_PORT>/health -o /dev/null; echo rc=$?'   # rc=7, no connect
$S 'curl -sS -m 10 http://10.0.2.2:22 -o /dev/null; echo rc=$?'          # rc=7, host not reachable
$S 'getent hosts example.com; echo rc=$?'                       # no output, rc=2
$S 'curl -s -m 10 http://10.0.2.100:8080/'                      # {"error": "unauthorized"} (the proxy answers)
$S 'curl -s -o /dev/null -w "%{http_code}\n" -m 10 --resolve relay.lerants.com:443:10.0.2.101 https://relay.lerants.com/'   # an HTTP code such as 404, not 000
```

Those results show the design works: no internet, no LAN, no host, the proxy reachable only through its guest forward, and the relay reachable by IP with TLS verified. The relay check uses `--resolve` because the guest has no DNS for the relay (section 5.4 pins it).

Section 5 installs packages and builds, so go back to provision mode for it: `echo provision > $D/mode && sudo systemctl restart eldr-sandbox`.

## 5. Guest: the relay agent

Everything in this section runs in the guest. Connect with `~/eldr-sandbox/ssh.sh`. The sudo user is `eldr`.

Copy the kit into the guest first. In the guest, `<REPO>` means that copy, `/home/eldr/hermes-xshell`:

```sh
scp -r -i ~/.ssh/eldr_sandbox_ed25519 -P 2240 -o UserKnownHostsFile=$HOME/.ssh/known_hosts_eldr_sandbox \
  <REPO> eldr@127.0.0.1:/home/eldr/hermes-xshell
```

### 5.1 Account and directories

```sh
sudo groupadd --system eldr-agent
sudo useradd --system --gid eldr-agent --home-dir /var/lib/eldr-agent --shell /usr/sbin/nologin eldr-agent
sudo install -d -o eldr-agent -g eldr-agent -m 700 /var/lib/eldr-agent/eldr /var/lib/eldr-agent/outbox /var/lib/eldr-agent/state /var/lib/eldr-agent/workspace
sudo chmod 750 /var/lib/eldr-agent
sudo install -d -o root -g eldr-agent -m 750 /etc/eldr-agent
sudo install -d -o eldr -g eldr-agent -m 750 /srv/eldr-project
echo '# Shared project folder (read-only for the agent).' | sudo tee /srv/eldr-project/README.md >/dev/null
sudo chown eldr:eldr-agent /srv/eldr-project/README.md && sudo chmod 640 /srv/eldr-project/README.md
```

The agent account has no login shell and no sudo. It can read `/srv/eldr-project` and cannot write to it.

### 5.2 Passphrase

```sh
sudo sh -c 'head -c 32 /dev/urandom | base64 -w0 > /etc/eldr-agent/eldr.passphrase'
sudo chown eldr-agent:eldr-agent /etc/eldr-agent/eldr.passphrase && sudo chmod 400 /etc/eldr-agent/eldr.passphrase
```

The file holds 44 base64 characters with no newline. `eldr-chat` reads it through `ELDR_CHAT_PASSPHRASE_FILE`, never from argv. Do not print it.

### 5.3 Create the agent's Eldr account

Run `eldr-chat` as the agent account. Make a helper for the repeated prefix:

```sh
EC() { sudo -u eldr-agent env ELDR_CHAT_PASSPHRASE_FILE=/etc/eldr-agent/eldr.passphrase HOME=/var/lib/eldr-agent /usr/local/bin/eldr-chat --json --state /var/lib/eldr-agent/eldr "$@"; }
EC init
EC settings --name <AGENT_NAME>
EC whoami       # prints the agent's identity, npub and pqrc:add link. Keep the link for section 6.
```

`whoami` shows the agent's public link. Do not share the state directory or the passphrase. Until sybild runs, the account is idle.

Only one process may use a state directory. Stop `eldr-relay-agent` before you run `eldr-chat` by hand against `/var/lib/eldr-agent/eldr` (section 9).

### 5.4 Forward, relay pin and the proxy token

The forward unit gives `127.0.0.1:18899` inside the guest, and it leads to the host proxy through `10.0.2.100:8080`.

```sh
sudo install -m 644 <REPO>/sandbox/guest/eldr-model-fwd.service /etc/systemd/system/
sudo install -m 644 <REPO>/sandbox/guest/eldr-relay-agent.service /etc/systemd/system/
sudo install -m 755 <REPO>/sandbox/guest/eldr-hosts /usr/local/sbin/eldr-hosts
sudo install -m 644 <REPO>/sandbox/guest/hosts.locked /etc/eldr-agent/hosts.locked
sudo apt-get install -y socat
```

Edit `hosts.locked` only if your relay host differs from `relay.lerants.com`. Change it in `run.sh` too. `eldr-hosts locked` pins the relay to `10.0.2.101` in `/etc/hosts` when the lock is applied, and `eldr-hosts provision` removes the pin.

Copy the per-sandbox token from the host into `/etc/eldr-agent/proxy.env`, which the relay unit loads as its environment. Do this from the host so the token is never printed:

```sh
# Run on the host. The token travels over the pipe and lands only in a root-only file.
cat ~/.config/eldr-llm-proxy/sandbox.token | ~/eldr-sandbox/ssh.sh \
  "sudo sh -c 'umask 077; { printf ELDR_PROXY_TOKEN=; cat; echo; } > /etc/eldr-agent/proxy.env; chown root:root /etc/eldr-agent/proxy.env; chmod 600 /etc/eldr-agent/proxy.env; stat -c \"%a %U %s %n\" /etc/eldr-agent/proxy.env'"
# Expect: 600 root 82 /etc/eldr-agent/proxy.env   (17-byte name + 64-hex token + newline)
sudo -u eldr-agent cat /etc/eldr-agent/proxy.env   # in the guest: must say "Permission denied"
```

The token lives only in `/etc/eldr-agent/proxy.env` (mode 600, `root:root`). systemd reads it as root before it drops to `eldr-agent`, so the agent user can't read the file. And the model has no tool that could read it anyway. The guest never sees the upstream key.

```sh
sudo systemctl daemon-reload
sudo systemctl enable eldr-model-fwd eldr-relay-agent     # enabled, not started yet (section 7)
```

### 5.5 Build and install sybild with the patches

`sybild` is `xshell-gateway` with the Eldr transport. Build it from the upstream commit with the two patches from `<REPO>/xshell-gateway/patches`:

```sh
git clone https://github.com/rdevaul/xshell-gateway.git ~/src/xshell-gateway
cd ~/src/xshell-gateway && git checkout -b eldr-transport 7305500488d2092f4e94e7657ec1c5c6e5f831c6
git -c user.name="build" -c user.email="build@invalid" am <REPO>/xshell-gateway/patches/*.patch
cargo build --release --locked
sudo install -m 755 target/release/sybild /usr/local/bin/sybild
```

The first `cargo build` installs Rust 1.98.0 from `rust-toolchain.toml`. Known issue: `tests/upgrade.rs` can time out on Linux (section 10). Run `cargo test --no-fail-fast` if you want to see the full list.

### 5.6 Configs and workspace

Fill in this deployment's values once, then render the examples with them and install the result:

```sh
OWNER_NAME='Your Name'                 # the owner's display name
USER_ID='yourname'                     # the owner's sybild user name: lower case, a-z 0-9 _ -
AGENT_NAME='your-agent'                # the agent's display name (as set with EC settings; letters, digits, - and _ only)
MODEL_ID='your-model-id'               # the model id your LLM server serves
OWNER_HEX='<OWNER_IDENTITY_HEX>'       # 64 hex characters, from /eldr setup
RELAY='wss://your-relay-host'          # your Eldr relay
SUBST="s/<OWNER_NAME>/$OWNER_NAME/g; s/<USER_ID>/$USER_ID/g; s/<AGENT_NAME>/$AGENT_NAME/g; s/<MODEL_ID>/$MODEL_ID/g; s/REPLACE_WITH_OWNER_IDENTITY_HEX/$OWNER_HEX/g; s#wss://relay.lerants.com#$RELAY#g"

sed "$SUBST" <REPO>/sandbox/guest/config/sybild.toml.example > ~/sybild.toml
sed "$SUBST" <REPO>/sandbox/guest/config/xshell.toml > ~/xshell.toml
sudo install -m 640 -o root -g eldr-agent ~/sybild.toml /etc/eldr-agent/sybild.toml
sudo install -m 640 -o root -g eldr-agent ~/xshell.toml /etc/eldr-agent/xshell.toml
sudo install -d -o eldr-agent -g eldr-agent -m 700 /var/lib/eldr-agent/workspace
for f in SOUL.md IDENTITY.md AGENTS.md; do
  sed "$SUBST" <REPO>/sandbox/guest/config/workspace/$f | sudo tee /var/lib/eldr-agent/workspace/$f >/dev/null
done
sudo chown -R eldr-agent:eldr-agent /var/lib/eldr-agent/workspace
```

Check that no placeholder is left:

```sh
sudo grep -n '<OWNER_NAME>\|<AGENT_NAME>\|<MODEL_ID>\|REPLACE_WITH\|relay.lerants.com' /etc/eldr-agent/sybild.toml /etc/eldr-agent/xshell.toml /var/lib/eldr-agent/workspace/*.md; echo "grep-rc=$?"
```

Expect only `grep-rc=1` (no match). The `# allowed_threads` comment is not a placeholder match, and you enable it in step 6.6. Then check the config:

```sh
sudo -u eldr-agent sybild check --config /etc/eldr-agent/sybild.toml; echo CHECK-RC=$?
```

Expect `SOUL.md: found`, `IDENTITY.md: found`, `AGENTS.md: found`, `project folder: /srv/eldr-project (found)`, `users: 1`, and `CHECK-RC=0`.

### 5.7 Relay watchdog

`eldr-chat` can lose its relay connection and stay up without it. A one-minute timer restarts the agent after two misses in a row, at most once every 10 minutes. It leaves a stopped unit alone.

```sh
sudo install -m 755 <REPO>/hermes-plugin/bin/eldr-relay-watchdog /usr/local/bin/eldr-relay-watchdog
sudo install -m 644 <REPO>/sandbox/guest/eldr-relay-watchdog.service <REPO>/sandbox/guest/eldr-relay-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now eldr-relay-watchdog.timer
```

## 6. Pairing: seat, agent and a group

### 6.0 Install the seat (Hermes VM)

```sh
mkdir -p ~/.hermes/plugins && cp -r <REPO>/hermes-plugin/eldr ~/.hermes/plugins/eldr
install -D -m 700 <REPO>/hermes-plugin/bin/eldr-seat-listen ~/.hermes/eldr/bin/eldr-seat-listen
install -m 700 <REPO>/hermes-plugin/tools/eldrcmd.py ~/.hermes/eldr/bin/eldrcmd.py
install -d -m 700 ~/.hermes/eldr ~/.hermes/eldr/bin ~/.hermes/eldr/outbox
install -m 700 <REPO>/hermes-plugin/bin/eldr-relay-watchdog ~/.hermes/eldr/bin/eldr-relay-watchdog
install -D -m 700 <REPO>/hermes-plugin/bin/eldr_notify.py ~/.hermes/scripts/eldr_notify.py
mkdir -p ~/.config/systemd/user
install -m 644 <REPO>/hermes-plugin/systemd/eldr-seat* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now eldr-seat-watchdog.timer
# eldr-chat (section 2), for this user:
install -D -m 755 <your-eldr-chat-build> ~/.local/bin/eldr-chat
```

Check the plugin's tests (the installed scripts are in other folders than in the repo, so name them):

```sh
cd ~/.hermes/plugins/eldr && ELDR_SEAT_LISTENER=$HOME/.hermes/eldr/bin/eldr-seat-listen ELDR_NOTIFY=$HOME/.hermes/scripts/eldr_notify.py python3 -B -m unittest discover -s tests -p 'test_*.py'
```

Expect `OK` and 112 tests run. Then enable the plugin in `~/.hermes/config.yaml`, under `plugins: enabled:`, add `- eldr`. Restart the Hermes gateway service (its unit name depends on your install).

For alerts about requests and invites, create a Hermes cron job named `eldr-message-alert` that runs `eldr_notify.py` every 2 minutes (`*/2 * * * *`) in no-agent mode, delivered to the owner's chat (`hermes cron create --help`). It prints nothing when there is nothing new, and accepts nobody unless section 6.7 is changed.

### 6.1 Create the seat

In the seat (Hermes chat):

```
/eldr setup <OWNER_NAME>
```

The reply shows the owner's `identity:` (`<OWNER_IDENTITY_HEX>`) and `pairing link:` (a `pqrc:add?...` link). Keep both. The seat's listener (`eldr-seat`) starts after setup.

### 6.2 Add the owner to the agent (agent side)

The agent must know the owner's identity before it accepts messages from them. Stop the relay agent if it is running (it is not, until section 7), and run:

```sh
EC add '<OWNER_PAIRING_LINK>' --name <OWNER_NAME> --expect-identity <OWNER_IDENTITY_HEX>
EC agent-mode on --owner <OWNER_IDENTITY_HEX>
```

`--expect-identity` makes `add` fail if the link belongs to someone else. `agent-mode on --owner` tells the agent which identity is its owner.

### 6.3 Pair the agent to the seat (seat side)

Print the agent's link on the agent side with `EC whoami`, and in the seat run:

```
/eldr pair-agent <AGENT_PAIRING_LINK> --name <AGENT_NAME>
```

The reply confirms `Paired agent <AGENT_NAME>` and the sponsorship. `pair-agent` sponsors the agent for 7 days (section 9).

### 6.4 Add the other members

Get the other person's card (`/eldr card` on their seat) and add it in your seat:

```
/eldr add <CARD_TEXT> --name <CONTACT_NAME>
```

`add` prints a safety code for each contact. Compare it with that person by voice or Signal before you trust them.

### 6.5 Create the group, have every member accept, then create the thread

Order matters. A thread announced before a member accepts the group is filed under the creator's one-to-one conversation on that member. Then an AI member's replies never reach the rest of the group. So: create the group, have every member accept it, and only then create the thread.

Do not use `/eldr thread` for this. It creates the group and the thread in one step, which is the order the warning forbids. The seat has no group-only command, so create the group with `eldr-chat` directly, with the seat's listener paused:

```sh
systemctl --user stop eldr-seat
ELDR_CHAT_PASSPHRASE_FILE=$HOME/.hermes/eldr/seat.passphrase $HOME/.local/bin/eldr-chat --json --state $HOME/.hermes/eldr/seat group create "<GROUP TITLE>" <CONTACT_NAME> <AGENT_NAME>
systemctl --user start eldr-seat
```

The output has a `groupID` (`<GROUP_ID>`). Then each member accepts:

- Other members: in their seat, `/eldr invites`, then `/eldr accept <GROUP_ID>`. The reply says the group has no thread yet, which is correct at this point.
- The agent: stop the relay agent (if it is running), then `EC group invites` and `EC group accept <GROUP_ID>`.

Check that every member has the group (`/eldr status` on each seat, and `EC group invites` should list nothing pending). Only then create the thread, with the seat's listener paused again:

```sh
systemctl --user stop eldr-seat
ELDR_CHAT_PASSPHRASE_FILE=$HOME/.hermes/eldr/seat.passphrase $HOME/.local/bin/eldr-chat --json --state $HOME/.hermes/eldr/seat thread create <GROUP_ID> "<THREAD TITLE>"
ELDR_CHAT_PASSPHRASE_FILE=$HOME/.hermes/eldr/seat.passphrase $HOME/.local/bin/eldr-chat --json --state $HOME/.hermes/eldr/seat thread guard <THREAD_ID> 12
systemctl --user start eldr-seat
```

Then, in the seat, select the thread: `/eldr use-thread <THREAD_ID>`. Members who accepted the group before the thread existed do the same in their seats.

### 6.6 Restrict the agent to the thread

On the guest, uncomment the line in `/etc/eldr-agent/sybild.toml`, under `[eldr]`, and set the thread id:

```toml
allowed_threads = ["<THREAD_ID>"]
```

Check it with `sudo -u eldr-agent sybild check --config /etc/eldr-agent/sybild.toml`. An empty list admits messages from any thread, so skip this step only if you accept that.

### 6.7 Who may write: accept, decline, block

`AGENTS.md` §6 lists every gate and its default. These are the commands.

**The seat.** A stranger's message waits as a request until the owner accepts it. The alert gives the line to send:

```
/eldr approve <npub> --name <CONTACT_NAME>
```

`/eldr` has no command to refuse or block, so use `eldr-chat` with the listener paused:

```sh
SEAT() { ELDR_CHAT_PASSPHRASE_FILE=$HOME/.hermes/eldr/seat.passphrase $HOME/.local/bin/eldr-chat --json --state $HOME/.hermes/eldr/seat "$@"; }
systemctl --user stop eldr-seat
SEAT requests                          # who is waiting
SEAT decline <NPUB>                    # refuse a request
SEAT contact block <CONTACT_NAME>      # drop a contact's messages (they aren't told); undo with unblock
systemctl --user start eldr-seat
```

**Accept everyone (not recommended).** Any stranger can then put text in front of the owner. Set the variable on the Hermes gateway unit, which runs the cron job, and restart it:

```sh
systemctl --user edit <HERMES_GATEWAY_UNIT>      # add:  [Service]
                                                 #       Environment=ELDR_AUTO_APPROVE=1
systemctl --user restart <HERMES_GATEWAY_UNIT>
```

To go back, delete the line and restart. People accepted meanwhile stay contacts, named `peer-` plus the end of their npub. Block the ones you don't want.

**The agent.** It never accepts anyone by itself, and it ignores 1:1 messages from everyone but the owner. People reach it only through a thread in `allowed_threads`. To add or remove a thread, edit that line (section 6.6), run `sybild check`, and restart `eldr-relay-agent`. Keep at least one id in the list: an empty list admits every thread.

## 7. Lock and start

Lock the VM network and start the agent services:

```sh
# on the host
echo locked > $D/mode && sudo systemctl restart eldr-sandbox
# in the guest, after the VM is back (about 35 s)
sudo /usr/local/sbin/eldr-hosts locked
sudo systemctl start eldr-model-fwd eldr-relay-agent
```

Verify:

```sh
~/eldr-sandbox/ssh.sh 'systemctl is-active eldr-model-fwd eldr-relay-agent'    # active, active
~/eldr-sandbox/ssh.sh 'curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $(sudo sed -n "s/^ELDR_PROXY_TOKEN=//p" /etc/eldr-agent/proxy.env)" http://127.0.0.1:18899/v1/models'    # 200
~/eldr-sandbox/ssh.sh 'sudo journalctl -u eldr-relay-agent -n 30 --no-pager'  # no errors; the listener is running
```

The `curl` line sends the token from the guest's own file and prints only the status code.

## 8. First test

In the seat, post a task to the agent. This needs `/srv/eldr-project/README.md` from section 5.1:

```
/eldr task List the project files, then read README.md and tell me what it says in one sentence.
```

Wait about a minute, then read the feed:

```
/eldr feed 5
```

Expected: a line like `HH:MM <AGENT_NAME> [AI]: ...` with a one-sentence answer that quotes the README. The agent calls `project_list`, then `project_read`, then answers.

Check the proxy on the host. Three upstream requests are expected for one task (the turn that asks for `project_list`, the turn that asks for `project_read`, and the final answer):

```sh
journalctl --user -u eldr-llm-proxy --since '-10 min' --no-pager | grep -c '"path":"/v1/chat/completions"'     # 3
journalctl --user -u eldr-llm-proxy --since '-10 min' --no-pager | grep '"path":"/v1/chat/completions"' | grep -c '"status":200'   # 3
```

If the agent does not answer, check the three things in order: the relay agent's log, the proxy's log, and the model's reply (test 5 in section 3.3).

## 9. Operating it

Seat commands (`/eldr`):

| Command | What it does |
|---|---|
| `setup [name]` | create the seat, enable the listener |
| `pair-agent <link\|npub> [--name <AGENT_NAME>]` | add the agent and sponsor it for 7 days (listener paused) |
| `card` | print the card to paste to a contact |
| `add <card\|link\|npub> [--name n]` | add a contact and print safety codes |
| `thread <title> [member ...]` | group and thread in one step (see section 6.5 for when not to use it) |
| `approve <npub> --name <who>` | accept a stranger's request and print the safety code |
| `send <name\|npub> <message>` | message a contact and open the chat for them |
| `open`, `close`, `here`, `channels`, `name` | manage the app chats, one per Eldr conversation (plugin README) |
| `auto [<thread>] off\|decide\|always` | when the agent answers in a thread |
| `invites`, `accept <group>` | list and accept group invites; `accept` selects the group's only thread |
| `use-thread <thread-id>` | choose the thread to post to |
| `say <text>`, `task <text>` | post as the owner, or as `@<agent> <text>` |
| `pause`, `resume` | tell the agent to stop, or to continue |
| `revoke`, `renew` | revoke the agent's sponsorship, or sponsor it for 7 more days (listener paused) |
| `feed [n]` | the last n peer messages (default 20, max 200) |
| `status` | seat, listener, thread, sponsorship and contacts |

Sponsorship: each `pair-agent` or `renew` grants at most 7 days (`SPONSOR_DAYS = 7`). Renew before it lapses. `revoke` ends it at once.

Stopping the agent cleanly:

```sh
~/eldr-sandbox/ssh.sh 'sudo systemctl stop eldr-relay-agent'
```

Running `eldr-chat` by hand against the agent's state needs the relay agent stopped first. One process per state directory is allowed, and `sybild` holds it while it runs. The seat does the same: `eldr-seat` is paused around the commands that read or write its state.

Logs:

| What | Where |
|---|---|
| seat listener | `systemctl --user status eldr-seat`; `journalctl --user -u eldr-seat -n 50`; `~/.hermes/eldr/feed.jsonl` (last 1000 lines kept) |
| proxy (one JSON line per request, no bodies or keys) | `journalctl --user -u eldr-llm-proxy` on the host |
| relay agent | `sudo journalctl -u eldr-relay-agent` in the guest |
| forward | `sudo journalctl -u eldr-model-fwd` in the guest |
| VM | `$D/console.log` on the host |

To update the VM, go back to provision mode. Disable the agent first: it is enabled at boot, and would otherwise start on the open network.

```sh
~/eldr-sandbox/ssh.sh 'sudo systemctl disable --now eldr-relay-agent && sudo /usr/local/sbin/eldr-hosts provision'
echo provision > $D/mode && sudo systemctl restart eldr-sandbox
# ... update ...
echo locked > $D/mode && sudo systemctl restart eldr-sandbox
~/eldr-sandbox/ssh.sh 'sudo /usr/local/sbin/eldr-hosts locked && sudo systemctl enable --now eldr-relay-agent'
```

Then repeat the checks in sections 4.6 and 7. Stop the VM with `sudo systemctl stop eldr-sandbox`.

## 10. Known issues

- **eldr-gtk type-check failure.** On Swift 6.2.4 (Linux, x86_64 and aarch64), `Sources/eldr-gtk/main.swift:361` does not type-check in reasonable time, so `swift test` in `Packages/EldrLinux` does not build and no test runs. `eldr-chat` builds. Fix upstream (split the long string expression) or use a newer toolchain.
- **`eldr-chat` can lose the relay and not reconnect.** systemd still reports `active`. The watchdogs (sections 5.7 and 6.0) restart it. By hand: `ss -Htn state established dst 10.0.2.101:443` in the guest should print a connection.
- **`tests/upgrade.rs` times out on Linux.** `conversations_carry_on_from_an_older_build` fails with `no reply: Timeout` after 30 s in a Linux x86_64 release build. It also fails on the unpatched base commit `7305500`, so it is not caused by these patches. It passes in the macOS debug build. The deployment starts from fresh state, so the upgrade path is not exercised.
- **XShell turn limits.** The per-turn limits are still at the defaults of the upstream code, which are generous. Tighten them before you expose the agent to more than one trusted sender.
- **Auditing is off.** `[audit]` in `xshell.toml` is commented out. It needs the `xshell-auditd` service running first, and with `required = true` every action is refused while it is absent.
- **Keystore is passphrase-only** in a VM without a TPM or a FIDO2 key. The passphrase sits next to the state. `eldr-chat keystore status` warns about this.
- **The relay host is pinned in four places.** `relay.lerants.com` (Eldr's default) appears in `run.sh`, `hosts.locked`, `sybild.toml.example` and the `eldr-hosts` script's grep. To switch relays, change all four, to the same host.
- **Model-dependent tests.** The proxy's tests 5 and 7 depend on the model's behaviour, not on the proxy (section 3.3).
