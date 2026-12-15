# Mímir: Segmented Collaboration Tubes and Co-Signed Human–Agent Keys

**Draft White Paper v0.1, Eldr Network**  
*December 2026*

---

## Abstract

Shared workspaces now put multiple humans and multiple AI agents inside the same conversation. Most messaging systems protect private threads in that setting with an honor-system filter: the client decrypts every message, then runs application logic to decide what text gets passed into a model prompt. Similarly, an AI agent holding its own standalone messaging or Nostr keypair can create side rooms, contact outsiders, or act after its owner meant to revoke it unless peers rely on soft client checks.

Mímir replaces policy filtering with cryptographic blindness and replaces unconstrained agent keys with human–agent co-signing. Built exclusively from primitives already vetted in Eldr (`ML-KEM-768`, `X25519`, `Ed25519`, `AES-256-GCM`, `HKDF-SHA256`, and `secp256k1` BIP-327 `MuSig2`), Mímir splits a single workspace into independent encrypted "tubes." Invited humans automatically receive hybrid post-quantum keys for every tube in the workspace, while AI endpoints receive keys only for collaborative tubes where a human has co-signed their admission. Human-only tubes (`human_vault`) carry zero wrapped AI keys, so an excluded or compromised agent lacks the decryption keys even with full access to raw packets on the relay.

On the authority side, dual-signed post-quantum certificates govern encrypted workspaces, and live 2-of-2 `MuSig2` keys tether agents on public Nostr and Buzz relays. Together, they make it mathematically impossible for an agent to speak, escalate permissions, or spin up rogue rooms without its human's co-signature.

We implemented the design as an executable Swift 6 prototype against Eldr's core and Nostr libraries, verified 19 adversarial and metadata tests, measured key-wrap scaling from 2 to 25 endpoints, and built and tested the full mitigated cover-traffic delivery mode (Strategy C) eliminating both burst-count leakage and outer size deltas.

---

## 1. The problem: trust by policy vs. trust by math

Suppose Alice and Bob share a workspace with two coding agents, Alice-AI and Bob-AI. In one thread, Alice and Bob talk through payroll, M&A terms, or an active security incident. In another thread, they work alongside both agents on a code refactor.

In most chat tools today, that separation is cosmetic. One shared group key or plaintext log covers the room, and an `if` check decides which messages get fed into the LLM. The AI never lacked access to the private discussion. It simply promised not to look. Any filtering bug, prompt injection hidden in pasted text, bridge log dump, or compromised companion daemon turns private human messages into exposed context.

The sending path has the same structural flaw. When an agent holds its own messaging or Nostr keypair, nothing at the protocol layer stops a compromised or runaway agent from opening a side chat, sending messages to strangers, or continuing to post after its owner intended to shut it down. Other users have to trust that the agent's local software honored its rules.

A sound architecture for multi-human, multi-AI collaboration needs three guarantees:

1. **Humans see the whole workspace.** Anyone invited to or creating the workspace receives keys for every tube inside it, so no participant can open a secret backchannel that excludes invited humans.
2. **AIs are cryptographically blind to un-admitted tubes.** Unadmitted agents hold zero key material for restricted tubes, and compromised agents lose access to both past messages (forward secrecy) and post-revocation traffic.
3. **No rogue AIs.** Every agent is cryptographically tethered to a workspace human and cannot speak, join a tube, or create a chat without its owner's co-signature.

---

## 2. System model and threat model

A workspace holds a human roster (`H_1 ... H_m`) established by a creator-signed manifest, paired with tethered AI endpoints (`A_1 ... A_k`) running in separate keyholder processes, companion machines, or remote worker nodes.

Every human and every AI endpoint generates and stores its own keys locally: an `Ed25519` signing key, an `X25519` key-agreement key, an `ML-KEM-768` post-quantum encapsulation key, and optionally a `secp256k1` Nostr key. An AI endpoint never touches its owner's root identity or Nostr private keys.

We test the design against four threat classes:

1. **Honest-but-curious relays:** Observe every Nostr `kind: 1059` gift wrap, routing `p` tag, payload size, fuzzed timestamp, and publish burst count.
2. **Compromised or rogue AI endpoints:** Control their own private keys, see all public relay traffic, and try to decrypt private tubes, spoof human authorship, turn read-only grants into writes or room creations, or replay older epochs.
3. **Revoked or outside endpoints:** Held a valid certificate in a previous epoch or sit outside the workspace altogether.
4. **Co-located and human-insider limits (outside key cryptography):** An in-process model running inside the same OS sandbox RAM as the human UI (such as Apple `FoundationModels` inside EldrChat on iOS), and an invited human copying plaintext off their screen into a separate AI manually. Section 7 explains where cryptographic isolation stops on those two boundaries.

---

## 3. Segmented cryptographic tubes

Rather than encrypting an entire workspace under one group key, Mímir splits a single user-facing workspace into separate cryptographic tubes: a mandatory human-only vault (`human_vault`) alongside scoped collaborative tubes.

![Mímir Architecture: A Series of Cryptographic Tubes](diagrams/01-tubes-architecture.png)
*(Vector SVG: [`01-tubes-architecture.svg`](diagrams/01-tubes-architecture.svg))*

```mermaid
flowchart LR
    subgraph Legacy["Status Quo: Software Filter"]
        L1["Single Group Key / Transcript"] --> L2["Client Decrypts All Messages"]
        L2 --> L3{"Software Filter<br/>(if aiContext)"}
        L3 -->|"Bug / Injection / Node Dump"| L4["AI Reads Private Human Chat"]
    end

    subgraph Mimir["Mímir: Segmented PQ Tubes"]
        H1["Alice (Human Root)"]
        H2["Bob (Human Root)"]
        T0["Tube 0: human_vault<br/>Keys: H1, H2 only"]
        T1["Tube 1: dev-tube<br/>Keys: H1, H2, Alice-AI"]
        T2["Tube 2: ops-tube<br/>Keys: H1, H2, Bob-AI"]
        A1["Alice-AI Endpoint"]
        A2["Bob-AI Endpoint"]

        H1 & H2 --> T0 & T1 & T2
        T1 --> A1
        T2 --> A2
        T0 -. "No Key Material" .-x A1
        T0 -. "No Key Material" .-x A2
    end
```

### 3.1 Distributing tube keys

Only a verified human in the workspace roster can create a tube or rotate its epoch key. When Alice creates a tube or changes who is inside it, her device and every receiving human verify three rules before accepting the new state:

- **Human distributor:** The tube distribution is signed by a verified human in the workspace manifest. Any distribution authored by an AI key is rejected.
- **Human completeness:** Every human in the workspace appears in the recipient list. No human or AI can create a hidden tube inside the workspace that locks out another invited human.
- **Vault isolation:** A `human_vault` tube permits zero AI members and zero AI key wraps. Collaborative tubes admit an AI only when it holds a valid, unrevoked, unexpired co-signed certificate bound to that exact workspace and tube.

For each epoch `e`, the distributor generates a fresh 32-byte random `epoch_secret` and wraps it individually for every admitted member `R` using **hybrid post-quantum encapsulation**: an ephemeral `X25519` key agreement combined with an `ML-KEM-768` encapsulation. Both shared secrets pass into `HKDF-SHA256` (scoped to the workspace ID, tube ID, epoch number, and recipient key) to derive a one-time `AES-256-GCM` wrapping key. An attacker trying to unwrap `epoch_secret` has to break both `X25519` and `ML-KEM-768`. An AI outside that tube never receives a wrapped copy on the wire or in storage.

### 3.2 Forward secrecy inside shared tubes

If a tube member kept `epoch_secret` sitting in memory, compromising an AI node at message 50 would decrypt messages 0 through 49.

To preserve forward secrecy, every member expands `epoch_secret` into one initial chain key per admitted sender immediately after unwrapping (`HKDF-SHA256(epoch_secret, info = workspace || tube || epoch || sender_pubkey)`), then **zeroizes `epoch_secret` from heap memory right away**. Whenever a member sends message `n`, its sender chain steps one-way through `HMAC-SHA256`:

1. `msg_key = HMAC-SHA256(chain_key, 0x01)` derives a single-use 32-byte encryption key and 12-byte nonce via `HKDF-SHA256`.
2. `next_chain_key = HMAC-SHA256(chain_key, 0x02)` overwrites the prior chain key before returning.

Receivers erase each `msg_key` immediately after decryption (caching skipped keys up to 1,000 messages for out-of-order delivery). Every message payload is padded to Eldr's fixed buckets (`256`, `1,024`, `4,096`, `16,384`, `65,536` bytes) prior to `AES-256-GCM` encryption, and every packet carries an `Ed25519` signature from its sender binding the associated data, ciphertext, and certificate hash. Because of that signature, an AI sitting inside a shared collaborative tube cannot impersonate a human participant.

### 3.3 Clock-free revocation and post-quantum healing

Following Eldr's strict ban on wall-clock timers inside key schedules, tube epochs rotate solely on membership events or message counts:

- When an AI is added or revoked, a workspace human rotates the tube to `epoch + 1`, excludes the revoked AI from the new hybrid PQ wrap, and records its certificate ID on the revocation list. Excluded endpoints wipe their stale tube state and cannot decrypt new traffic, while older epochs cannot be replayed.
- When cumulative traffic in an epoch hits 50 messages, humans trigger a message-driven PQ rekey to heal against key compromise.

Timestamps never enter any key derivation step. They act strictly as authorization bounds checked at send and receive time and as fuzzed metadata on outer envelopes.

---

## 4. Cryptographically co-signed keys

Tubes limit what an AI can read. Co-signed keys limit how an AI connects to its owner and whether it can act at all. Because Eldr's encrypted workspaces and public Buzz or Nostr relays verify signatures differently, Mímir uses two complementary layers.

![Two-Layer Co-Signed Authority: No Rogue AI](diagrams/02-cosigned-authority.png)
*(Vector SVG: [`02-cosigned-authority.svg`](diagrams/02-cosigned-authority.svg))*

```mermaid
sequenceDiagram
    autonumber
    participant AI as AI Endpoint (Isolated)
    participant Human as Human Sponsor (Phone)
    participant Peers as Workspace Peers / Stock Relay

    rect rgb(12, 32, 48)
        Note over AI,Peers: Layer A — Private PQRC Workspaces (Async Co-Signed Cert)
        AI->>Human: Key Request (A_sig, A_dh, A_kem, tube, caps, expiry) signed by A_sig
        Note over Human: Rejects wildcard tubes and createTube bit
        Human->>AI: Dual-signed CosignedKeyCert + Wrapped Tube Epoch Key
        AI->>Peers: Tube message signed by A_sig + 32B certHash
        Note over Peers: Verifies dual sigs, exact tube match, write permission
    end

    rect rgb(38, 28, 12)
        Note over AI,Peers: Layer B — Public Buzz / Nostr Relays (Live 2-of-2 MuSig2)
        AI->>Human: Proposed Nostr event + AI public nonce
        Note over Human: Policy gate checks kind, recipient p-tags, activeUntil
        Human->>AI: Human public nonce + partial sig (single-use SecureNonce)
        AI->>Peers: Standard BIP-340 event signed under P_tether
        Note over Peers: Stock relay accepts 2-of-2; rejects solo AI event ("invalid: bad sig")
    end
```

### 4.1 Layer A: Dual-signed PQ certificates (private workspaces)

An AI endpoint generates its own signing, DH, and `ML-KEM-768` keys locally and signs a scoped certificate request binding an exact certificate ID, workspace ID, non-empty tube ID, permission bitmask (`read`, `write`, `create_tube`), validity window, and revocation counter.

Every variable field in the signed preimage is **length-prefixed** (`4-byte length || bytes`) so delimiter shifts like `("ws|a", "b")` vs. `("ws", "a|b")` can never collide, and empty wildcard tube IDs are rejected.

The sponsoring human inspects the request, refuses `create_tube` by default, and adds the second `Ed25519` signature. Neither side can forge the other's participation: the human cannot swap the AI's public keys after the AI signs, and the AI cannot escalate a read-only grant into write or room-creation privileges. Workspace peers check both signatures before wrapping keys or rendering a message. Even if a compromised read-only AI fabricates a valid ciphertext and signs it, receiving humans drop it immediately.

### 4.2 Layer B: Live 2-of-2 MuSig2 on Buzz and public Nostr relays

Public or federated Nostr servers such as Buzz relays do not run Eldr's custom PQRC protocol. They validate standard `NIP-01` events carrying 32-byte x-only `secp256k1` pubkeys and 64-byte `BIP-340` Schnorr signatures. If a Buzz bot holds a standalone Nostr keypair, a compromised agent process can publish `kind: 9` messages or `kind: 9007` channel creations straight to the relay on its own.

To stop rogue relay actions with zero server patches, a workspace human derives a per-workspace `secp256k1` subkey (`H_ws`) and combines it with the AI's Nostr key (`A_nostr`) via **BIP-327 MuSig2** into a single 32-byte x-only pubkey, `P_tether`. On the wire, `P_tether` looks identical to any ordinary Nostr user pubkey, yet neither party holds the combined signing scalar alone.

Whenever the AI wants to publish an event, it sends the draft event and its public nonce to its human co-signer. A policy gate verifies the event `kind`, recipient `p` tags, and expiry **before** creating a single-use `SecureNonce` (marked non-copyable in Swift so nonce memory is destroyed on use, preventing MuSig2's secret-key leak on nonce reuse). If the AI tries to create a rogue channel (`kind: 9007`) or message an unauthorized pubkey, the human withholds its partial signature, and stock relays reject the AI's solo event with `invalid: bad sig`. Cutting off a compromised agent takes zero revocation propagation: the human simply stops co-signing.

**Why both layers are necessary:** `MuSig2` cannot perform NIP-44 or Eldr `SealCipher` (`kind: 13`) encryption because ECDH requires one party to hold a full private scalar, and neither side owns the aggregate scalar in 2-of-2 MuSig2. Keeping `MuSig2` on public/channel/AUTH events for Buzz relays while using dual-signed PQ certificates inside E2EE gift wraps plays to each mechanism's strength.

---

## 5. Wire metadata and the burst-count leak

Encryption hides what people wrote, not how many envelopes left the phone or how large each envelope was. Testing segmented tubes over Eldr's `NIP-59` gift wrap (`kind: 1059` events carrying only `p` and `expiration` tags) uncovered three metadata signals.

![Relay Wire Metadata: Fixing the Burst-Count Leak](diagrams/03-wire-metadata.png)
*(Vector SVG: [`03-wire-metadata.svg`](diagrams/03-wire-metadata.svg))*

```mermaid
flowchart TB
    Msg["New Workspace Message"] --> A & B & C

    subgraph A["Strategy A: Direct Relay Fan-Out"]
        A1["human_vault → 2 wraps"]
        A2["dev-tube → 4 wraps"]
        A3["Leak: Relay detects AI tubes 100% by burst count"]
    end

    subgraph B["Strategy B: Human-Only Relay + Tether Forward"]
        B1["human_vault → 2 relay wraps"]
        B2["dev-tube → 2 relay wraps + local owner tether"]
        B3["Result: 0% burst signal on relay"]
    end

    subgraph C["Strategy C: Cover-Padded Fan-Out (Target Default)"]
        C1["human_vault → 2 real + 2 chaff wraps (4,181 B each)"]
        C2["dev-tube → 3 real + 1 chaff wrap (4,181 B each)"]
        C3["Mitigations: kind:10422 rotating p-tags + outer seal padding + any-human revoke"]
    end
```

### 5.1 Three concrete findings

1. **Per-message certificate bloat (fixed):** Embedding the full 2.4 KB `CosignedKeyCert` (due to the 1,184-byte `ML-KEM-768` public key) inside every AI message makes AI messages trivial to spot by wrap size. Moving full certificates to tube admission, referencing only a 32-byte `certHash` per message, and bucket-padding the serialized tube envelope removes the 140-byte residual gap and locks `human_vault` and collaborative human wraps to an identical 4,041 bytes.
2. **Residual 4-byte `sender_role` delta (fixed in Strategy C with outer seal padding):** Inside Eldr's `GiftWrap.seal`, `sender_role` encodes as `"identity"` (8 bytes) for humans and `"agent"` (5 bytes) for AIs outside the padded inner ciphertext. Because `SealCipher` uses unpadded stream encryption, that 3-byte JSON difference created a 4-byte base64 difference on outer `kind: 1059` wraps (`4,041 B` vs. `4,037 B`). Padding the serialized rumor JSON to the next 256-byte boundary before `SealCipher` closes that gap cleanly while staying decodable by stock `GiftWrap.unwrap` and keeping frozen v1 test vectors untouched: `human_vault`, `dev-human`, `dev-ai`, and opaque chaff wraps all serialize to an **exact 4,181 bytes**.
3. **Burst-count leakage and offline async AI work (fixed by Mitigated Strategy C):** Under direct relay fan-out (Strategy A), a 2-human, 2-AI workspace emits 2 gift wraps for a `human_vault` message and 4 wraps for a `dev-tube` message, letting a passive relay classify private human chats vs. AI-admitted tubes with 100% accuracy.

Under **Strategy C (Cover-padded direct fan-out)**, which is the primary target for production Eldr workspaces, every workspace message emits `|H| + |A_ws|` uniform `4,181 B` wraps directly to every human and workspace AI endpoint. Non-admitted AIs (and all AIs during `human_vault` bursts) receive indistinguishable padded chaff wraps that they silently discard.

Why Strategy C wins for a full product, and how its four tradeoffs are mitigated up front:

- **Offline-human async collaboration:** Because wraps land directly on the relay for the AI's endpoint, a sponsoring human can co-sign a `CosignedKeyCert`, close their phone, and get on a flight while their remote or cloud AI keeps reading and replying inside its admitted tube. (Strategy B, human-only relay forwarding, requires the owner's device to stay awake as a bridge, though it remains a zero-chaff option for local companion links.)
- **Mitigation 1 (Unlinkable AI routing via `kind: 10422`):** Rather than exposing static AI `npub`s across bursts or workspaces, AIs subscribe via Eldr's rotating `kind: 10422` ephemeral receiving `p`-tags (with per-workspace Nostr keys on anchor-gated relays). Note that `kind: 10422` is strictly a **routing-tag privacy control**, not a post-quantum primitive: content confidentiality is already post-quantum via `ML-KEM-768 + X25519`.
- **Mitigation 2 (Exact byte parity via outer seal padding):** Every real human wrap, real AI wrap, and cover chaff wrap lands at exactly `4,181 B`.
- **Mitigation 3 (Any-human emergency revocation while sponsor is offline):** Because Strategy C keeps a pre-approved AI reachable while its sponsor is offline, a single human's device cannot cut it off by disconnecting. Every invited human in the workspace therefore holds authority to trigger an emergency `TubeRekey` (`epoch + 1`) revoking a misbehaving AI immediately without waiting for the sponsor to come back online (verified directly in tests). Default `CosignedKeyCert` windows stay short (15–60 minutes).
- **Mitigation 4 (Timing correlation and chunk amplification):** Even with identical wrap counts and `4,181 B` envelopes, AIs reply to `dev-tube` prompts and stay silent after `human_vault` bursts, and >64 KB chunked pastes multiply cover wraps across chunks. Both are explicit cost/traffic-analysis properties documented in Section 7.

---

## 6. Empirical verification and scaling

All experiments ran deterministically in Swift 6.4 (`Xcode 27.1`, Apple Silicon `arm64e`) against Eldr's `PQRCCore` (`104/104` existing tests green) and `PQRCNostr` (`179/179` unit tests green) packages. All 19 spike tests across 5 suites pass in `0.404s`.

### 6.1 Ceremony and ratchet throughput

| Operation | Measured Time | Payload / Notes |
|---|---|---|
| 3-member (`2H + 1AI`) `ML-KEM-768 + X25519` epoch wrap + unwrap | `4.51–8.15 ms` | `12,896 B` JSON distribution |
| 100 ratcheted tube messages (`1x encrypt + 2x decrypt`) | `52.03–57.88 ms` | `~0.52–0.58 ms` per round |
| `CosignedKeyCert` dual Ed25519 verify (`50x`) | `4.54–5.46 ms` total | `~0.09–0.11 ms` per verify |
| BIP-327 `MuSig2` 2-of-2 roundtrip + BIP-340 verify (`50x`) | `233.90–242.58 ms` total | `~4.68–4.85 ms` per event |

### 6.2 Epoch distribution scaling (2 to 25 endpoints)

| Total Endpoints (`H + AI`) | Epoch Wrap Time | Single Unwrap Time | Distribution Size | Exceeds 64 KiB Inline Limit |
|---|---|---|---|---|
| `2` (`1H, 1AI`) | `1.67–4.62 ms` | `0.64–0.68 ms` | `9,431 B` | No |
| `3` (`2H, 1AI`) | `1.91–3.06 ms` | `0.73–0.81 ms` | `12,896 B` | No |
| `5` (`3H, 2AI`) | `2.99–3.02 ms` | `0.88–1.00 ms` | `22,006 B` | No |
| `10` (`5H, 5AI`) | `5.96–6.34 ms` | `1.45–1.47 ms` | `45,882 B` | No |
| `15` (`8H, 7AI`) | `9.24–9.40 ms` | `1.73–1.85 ms` | `67,571 B` | **Yes** (2 chunks) |
| `25` (`13H, 12AI`) | `19.83–21.01 ms` | `2.98–3.33 ms` | `113,133 B` | **Yes** (2 chunks) |

At 25 endpoints, full post-quantum key distribution still finishes in ~21 ms. Distribution payloads cross Eldr's 64 KiB inline limit around 14–15 endpoints and roll cleanly onto Eldr's existing relay chunking path.

### 6.3 Adversarial checks verified

Every security claim was exercised by active attack tests in the suite:

- Unadmitted AIs fail to unwrap or decrypt `human_vault` and peer tubes (`Bob-AI` fails on `dev-tube`; `Alice-AI` fails on `ops-tube`).
- Memory snapshots captured from an AI after message 9 fail to decrypt messages 0 through 9 (`epoch_secret` wiped; one-way chains enforced).
- Revoking an AI rotates the epoch via fresh `ML-KEM-768` encapsulations, deletes stale state on the revoked AI, and rejects replayed earlier epochs. Any workspace human can perform this revocation even while the AI's sponsoring human is offline.
- Under Mitigated Strategy C with rotating `kind: 10422` `p`-tags and padded outer seals, an admitted AI decrypts and replies asynchronously while its human is offline, non-admitted AIs discard chaff, and every emitted wrap measures an exact `4,181 B`.
- Read-only AIs decrypt their admitted tube but fail both locally and at receiving peers if they craft and sign a ciphertext envelope, request `create_tube`, or claim a `.human` role.
- Stock `LocalRelaySimulator` accepts 2-of-2 `MuSig2` events and rejects solo AI `kind: 9007` channel creations and solo human framing with `invalid: bad sig`.

---

## 7. Honest boundaries and limits

1. **In-process on-device inference (iOS app RAM):** Key isolation is mathematically airtight when an AI runs on a separate endpoint, daemon, companion Mac, or isolated worker process (`eldr-node`, Huginn, Buzz bot, remote agent). When Apple `FoundationModels` runs inside the same iOS process memory that already renders decrypted human chats, iOS places the whole app in one sandbox; separating those calls stays software-enforced unless local inference moves to an isolated OS extension or worker process.
2. **Malicious human insiders:** Because invited humans hold keys to every tube in the workspace, cryptography cannot stop a human from reading `human_vault` on screen and copying text into an un-tethered model manually.
3. **What is post-quantum today vs. classical:** Message confidentiality inside Eldr and Mímir tubes is already post-quantum (`ML-KEM-768 + X25519` + `AES-256-GCM`). Where classical cryptography remains today is strictly **signatures and Nostr outer framing**: `Ed25519` signs certificates and tube packets (pending OS/Apple `CryptoKit` post-quantum signature support such as ML-DSA), and `secp256k1` (`BIP-340` / `MuSig2` / `SealCipher` ECDH) handles Nostr relay identity and gift-wrap envelopes. By contrast, `kind: 10422` ephemeral keys are a **routing-tag privacy rotation**, not a PQ layer.
4. **Relay timing and chunk bursts:** Even under Strategy C, an observer can correlate whether an AI replies shortly after a burst, and >64 KB multi-chunk messages amplify cover wraps per chunk. Client IP visibility and WebSocket keepalive cadence remain documented bounds in Eldr's Threat Model (`docs/THREAT_MODEL.md` §2).

---

## 8. Path into Eldr

1. **Phase 1 (Private PQRC workspaces):** Build segmented workspace tubes, dual-signed `CosignedKeyCert` admission, and Strategy C with its full mitigation stack (`kind: 10422` rotating routing tags, outer seal padding, short default cert TTLs, and any-human emergency revocation) into `PQRCCore` and `PQRCNostr` (`SnoobieJunes/Eldr#54`), with Strategy B as an optional zero-chaff optimization for local companion links.
2. **Phase 2 (Public Nostr and Buzz relays):** Tether `eldr-buzz-agent` and `BuzzGateway` public identities via 2-of-2 BIP-327 `MuSig2` co-signing (`SnoobieJunes/Eldr#55`) so stock Buzz relays reject solo rogue AI messages and channel creation natively.

---

## References

1. Eldr Protocol Specification (`docs/pqrc-SPEC-v1_1.md`), Wire Format (`docs/NIP-XX-pqrc.md`), & Threat Model (`docs/THREAT_MODEL.md`).
2. S. Nakamoto, *Bitcoin: A Peer-to-Peer Electronic Cash System* (2008).
3. T. Ruffing et al., *BIP-327: MuSig2 for BIP340-Compatible Multi-Signatures*.
4. Signal Specifications: *PQXDH* & *The Double Ratchet Algorithm*.
5. NIST FIPS 203, *Module-Lattice-Based Key-Encapsulation Mechanism Standard (ML-KEM)*.
6. Nostr NIP-59 (*Gift Wrap*) & `pqrc-seal-v1`.

---

## Appendix: Reference spike file map

| Concept | Prototype Implementation | Verification Suite |
|---|---|---|
| Length-prefixed canonical encoding & typed errors | `spikes/TubesSpike/Sources/TubesSpike/CanonicalEncoding.swift` | All suites |
| Dual-signed `CosignedKeyCert` & verifier | `spikes/TubesSpike/Sources/TubesSpike/CosignedKeyCert.swift` | `Spike002aCosignedCertTests.swift` |
| Segmented tubes, hybrid PQ wraps & FS ratchets | `spikes/TubesSpike/Sources/TubesSpike/TubeCrypto.swift` | `Spike001TubeSegmentationTests.swift` |
| 2-of-2 `P256K.MuSig` co-signer & policy gate | `spikes/TubesSpike/Sources/TubesSpike/MuSigTether.swift` | `Spike002bMuSig2TetherTests.swift` |
| Gift-wrap delivery Strategies A, B, and C | `spikes/TubesSpike/Sources/TubesSpike/TubeWireTransport.swift` | `Spike003WireMetadataTests.swift`, `Spike004ScientificBenchmarksTests.swift` |
