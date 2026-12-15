# Eldr Spike: Cryptographically Cosigned Keys & Segmented "Tubes"

**Status:** Feasibility Spike Complete (all 4 sub-spikes + scaling suite **PROVEN**; zero production packages modified).  
**White Paper:** [`spikes/MIMIR-WHITEPAPER.md`](MIMIR-WHITEPAPER.md) (blog-ready edition with Mermaid + high-res PNG/SVG diagrams under [`spikes/diagrams/`](diagrams/)).  
**Tracked Issues:** [`SnoobieJunes/Eldr#54`](https://github.com/SnoobieJunes/Eldr/issues/54) (burst-count leak + v2 seal padding), [`SnoobieJunes/Eldr#55`](https://github.com/SnoobieJunes/Eldr/issues/55) (MuSig2 for Buzz relays).  
**Code:** [`spikes/TubesSpike/`](TubesSpike/) (`swift test` against real `PQRCCore` + `PQRCNostr` + `swift-crypto 4.5.0` + `swift-secp256k1 0.23.2`).

## Run the spike suite

```bash
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
swift test --package-path spikes/TubesSpike
```

Latest run: **18/18 tests across 5 suites passed in 0.295s**.

---

## Verdict Matrix

| # | Question | Verdict | Key Measurement / Proof | Report |
|---|---|---|---|---|
| **001** | Can one workspace segment into cryptographic **tubes** so humans decrypt everything while AIs only decrypt explicitly admitted tubes (with FS & PQ revocation)? | **PROVEN** (for separate keyholder endpoints) | 3-member ML-KEM-768+X25519 epoch wrap+unwrap = **3.9–8.2 ms** (`12,896 B`); 100 msgs = **49–58 ms**; captured AI memory at msg 10 cannot decrypt msgs 0–9; any-human emergency revoke locks out AI while sponsor offline. | [001-tube-crypto-segmentation.md](001-tube-crypto-segmentation.md) |
| **002a** | Can dual-signed scoped **PQ certificates** (`CosignedKeyCert`) stop rogue AI chats, tube creation, capability escalation, and scope transplants? | **PROVEN** | `~0.10 ms` per verification (`4.73 ms` / 50x); AI cannot speak in `.readOnly` tube, cannot create tubes, cannot spoof `.human`, cannot transplant scopes. | [002-cosigned-keys.md](002-cosigned-keys.md) |
| **002b** | Can **`P256K.MuSig` (BIP-327 MuSig2)** tether an AI's Nostr key 2-of-2 so stock relays reject any solo AI event (like channel creation)? | **PROVEN** (with ECDH caveat) | `4.73 ms` per 2-round ceremony (`236.3 ms` / 50x); stock `LocalRelaySimulator` accepts 2-of-2 BIP-340 event and rejects AI/human solo events (`invalid: bad sig`). | [002-cosigned-keys.md](002-cosigned-keys.md) |
| **003** | Do segmented tubes & cosigned keys leak workspace structure or AI participation to Nostr relays? | **PROVEN / MITIGATED** | **Mitigated Strategy C** (`kind: 10422` rotating `p`-tags + outer seal padding) produces **0% burst signal** and **exact `4,181 B` parity** across `human-vault`, `dev-human`, `dev-ai`, and chaff — while letting AIs work when sponsor is offline. | [003-tube-wire-metadata.md](003-tube-wire-metadata.md) |
| **004** | How do epoch distribution latency and byte sizes scale up to 25 workspace endpoints? | **PROVEN** | `N=2` (`1.79 ms`, `9.4 KB`) → `N=10` (`5.94 ms`, `45.9 KB`) → `N=15` (`8.71 ms`, `67.6 KB`, crosses 64 KiB `SPEC §11` chunking threshold) → `N=25` (`19.60 ms`, `113.1 KB`). | [MIMIR-WHITEPAPER.md](MIMIR-WHITEPAPER.md) |

---

## Recommended Production Architecture (Layered Defense)

Use **001 + 002a + Mitigated Strategy C (`003`) as the PQRC core layer**, and **002b (`MuSig2`) for Buzz/public Nostr relays**:

1. **Inside EldrChat / Huginn / `eldr-node` (PQRC E2EE Workspace Tubes):**
   - Represent each Workspace as a human-signed `WorkspaceManifest` plus multiple independent **Tubes** (`human_vault` + scoped `collaborative` tubes).
   - Humans in the workspace automatically receive hybrid `X25519 + ML-KEM-768` epoch wraps for **every** tube created in that workspace (no hidden backchannels excluding invited humans).
   - Separate AI endpoints (`eldr-node`, `Huginn`, remote/cloud agents, other users' AIs) generate their own `(A_sig, A_dh, A_kem)` and can ONLY enter a collaborative tube via a human+AI **`CosignedKeyCert`** (002a).
   - `human_vault` NEVER wraps keys for any AI key (`aiNotAllowedInHumanVault`) — AIs literally lack the decryption key.
2. **Delivery over Nostr (Mitigated Strategy C — `SnoobieJunes/Eldr#54`):**
   - Emit constant `|H| + |A_ws|` uniform `4,181 B` `kind: 1059` wraps (using opt-in outer seal padding + opaque cover chaff for non-admitted AIs) so pre-approved AIs continue working while their sponsoring human is offline.
   - Pair with `EphemeralKeyManager` (`kind: 10422`) rotating `p`-tags (and short cert TTLs + any-human offline-sponsor revocation) — keeping Strategy B available as an optional zero-chaff mode for local tether links.
3. **Relay-Facing / Buzz / Public Nostr Actions (`002b` MuSig2 — `SnoobieJunes/Eldr#55`):**
   - Where an AI interacts directly on public/NIP-29/Buzz relays using a Nostr identity (`P_tether = MuSig2(H_ws_nostr, A_nostr)`), **2-of-2 MuSig2** makes solo rogue channel creation (`kind: 9007`) or unapproved DMs mathematically impossible even on third-party relays.
   - **Do NOT** attempt to use a `MuSig2` aggregate key as a `SealCipher` ECDH key — keep `SealCipher` / PQRC E2EE keys single-holder and keep `MuSig2` for Nostr Schnorr signatures.

## Honest Security Boundaries (`THREAT_MODEL` alignment)
- **In-process on-device AI (`FoundationModels` inside iOS app RAM):** Because iOS runs one app in one sandbox, an in-process LLM shares process memory with decrypted human chats. Cryptographic impossibility holds rigorously across **separate endpoints/processes** (`eldr-node`, `Huginn`, remote agents, isolated worker processes, peers' AIs).
- **Insider human copy-paste:** An invited human can see all messages in the workspace and manually paste text elsewhere; tubes prevent **protocol/system/AI-level** unauthorized reading and rogue AI participation, not a malicious human insider's eyeballs.
- **No new crypto dependencies:** Everything runs on Eldr's existing `swift-crypto >= 4.3.1` and `21-DOT-DEV/swift-secp256k1` (`0.23.2`), strictly conforming to `SPEC §2`.
