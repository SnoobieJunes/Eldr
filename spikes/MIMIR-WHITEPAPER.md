# Mímir: Cryptographically Segmented Collaboration Tubes with Co-Signed Human–Agent Keys

**Draft White Paper v0.1 — Experimental Architecture & Feasibility Proof for the Eldr Network**  
*December 2026*

---

## Abstract

Multi-human, multi-AI collaborative workspaces face a structural trust paradox: humans must be able to share all workspace discussions without blind spots, while AI agents must be *cryptographically prevented* from reading private segments or acting autonomously outside their owner's explicit authority. Conventional messaging systems address this via application-layer filtering ("the AI client promises to ignore messages without an AI tag") and bearer-style agent tokens, leaving confidential discussions exposed to software bugs, prompt injection, compromised agent nodes, and rogue AI channel creation.

We present **Mímir**, a cryptographic workspace architecture built strictly from post-quantum and Nostr-native primitives already vetted in Eldr (`ML-KEM-768`, `X25519`, `Ed25519`, `AES-256-GCM`, `HKDF-SHA256`, and `secp256k1` BIP-327 `MuSig2`). Mímir partitions a single logical workspace into cryptographically isolated **"tubes"**—a mandatory human-only vault (`human_vault`) alongside scoped collaborative tubes—while binding every AI identity to its sponsoring human via **two-way co-signed keys**. Humans automatically receive hybrid post-quantum epoch keys for every tube in the workspace, whereas AI endpoints mathematically possess zero key material for non-admitted tubes, retain forward secrecy via immediate epoch-secret zeroization and one-way sender chains, and cannot speak, escalate privileges, or create chats without valid human co-signatures. We implement the complete protocol as an executable Swift 6 spike (`TubesSpike`) against Eldr's `PQRCCore` and `PQRCNostr` packages, verify 17 adversarial security and wire-metadata tests, measure scaling from 2 to 25 endpoints, and demonstrate relay burst-count indistinguishability.

---

## 1. Introduction

Software collaboration increasingly places multiple humans and multiple autonomous AI agents inside a single shared workspace. Existing architectures fail to protect privacy and agency along two axes:

1. **Software-filtered privacy is not privacy.** When humans and AI agents share a single group decryption key or read from a single unsegmented message stream, restricting what an AI "sees" relies entirely on client-side filtering logic executed *after* plaintext decryption. Any misconfigured context policy, bridge dump, remote node compromise (`eldr-node` / companion daemon), or prompt-injection bug exposes sensitive human messages to the AI.
2. **Autonomous agent keys enable rogue behavior.** If an AI holds an independent messaging or Nostr signing key with broad authorization, a compromised or misaligned agent can create side channels, message third parties, or act after its owner meant to cut it off—and verification often reduces to soft receiver heuristics rather than cryptographic impossibility.

What is needed is a communication architecture where:
- **Humans hold complete visibility** over the workspace they created or were invited to (no hidden side-tubes excluding workspace humans);
- **AI blindness is enforced cryptographically**, not by honor-system filtering—an un-admitted AI lacks the keys to decrypt restricted tubes even if given every raw packet on the wire;
- **AI agency is cryptographically co-signed**, preventing an AI from speaking, creating chats/tubes, or impersonating humans without its tethered human's explicit cryptographic consent.

Mímir achieves these properties using a **series of segmented cryptographic tubes** combined with **dual-layer co-signed keys** (asynchronous post-quantum capability certificates for end-to-end encrypted tubes, and optional live 2-of-2 BIP-327 `MuSig2` signatures for public Nostr relay actions).

---

## 2. System Model & Formal Adversaries

Let a Workspace $W$ consist of a verified human roster $\mathcal{H} = \{H_1, \dots, H_m\}$ established by a creator-signed `WorkspaceManifest`, and a set of tethered AI endpoints $\mathcal{A} = \{A_1, \dots, A_k\}$ executing on isolated keyholder runtimes (e.g., companion hosts, `eldr-node`, remote workers, or sandboxed agent processes). Each principal $P \in \mathcal{H} \cup \mathcal{A}$ owns an independent long-term signing key $P_{\text{sig}}$ (Ed25519), an X25519 key-agreement key $P_{\text{dh}}$, an `ML-KEM-768` encapsulation key $P_{\text{kem}}$, and optionally a `secp256k1` Nostr key $P_{\text{nostr}}$. Crucially, an AI endpoint **never holds** any human private key $H_{\text{id}}$ or $H_{\text{nostr}}$.

We consider four adversaries:

- **$\mathcal{A}_1$ (Passive / Honest-but-Curious Nostr Relay):** Observes all `kind: 1059` gift wraps, tags, timestamps, event sizes, and publish bursts.
- **$\mathcal{A}_2$ (Compromised or Rogue AI Endpoint $A_j \in \mathcal{A}$):** Possesses its own private keys $(A_{\text{sig}}, A_{\text{dh}}, A_{\text{kem}}, A_{\text{nostr}})$, receives all public relay events, and may attempt to decrypt non-admitted tubes, spoof `.human` authorship, escalate `.readOnly` privileges to `.write` or `.createTube`, replay stale epoch distributions, or mint rogue chats.
- **$\mathcal{A}_3$ (Revoked AI / External Principal):** Held a valid co-signed certificate at epoch $e$ that was subsequently revoked or expired before epoch $e+1$.
- **$\mathcal{A}_4$ (Bounded Physical / Same-Sandbox Adversary):** Models co-located same-process inference on a single device (where an app's own RAM already holds unwrapped human plaintexts) and a malicious human insider $H_i \in \mathcal{H}$ manually copying plaintext out-of-band.

### Security Goals (Properties P1–P5)
- **P1 (Cryptographic Tube Confidentiality):** For any tube $T$ to which AI $A_j$ is not admitted in epoch $e$, $A_j$ has negligible advantage in distinguishing ciphertexts in $T$ under IND-CCA2 security of `ML-KEM-768`, `X25519`, and `AES-256-GCM`.
- **P2 (Human-Complete Workspace Visibility):** Every valid `TubeEpochDistribution` for any tube $T \in W$ satisfies $\mathcal{H} \subseteq \text{Recipients}(T)$; no participant can create a valid tube inside $W$ that omits an invited human.
- **P3 (Co-Signed Non-Rogue Authority):** No AI can speak in a tube, create a tube/chat, or emit a relay-accepted event from a tethered identity without its human's cryptographic co-signature over a canonical scope binding. Conversely, a human cannot forge an AI's co-signature on a certificate or frame a `MuSig2`-tethered key solo.
- **P4 (Forward Secrecy & Clock-Free PQ-PCS):** Compromise of $A_j$'s live ratchet state at counter $n$ reveals no prior messages $0 \dots n-1$ in that epoch; revocation or reaching `PQ_REKEY_INTERVAL` ($50$ messages) rotates keys via hybrid `X25519 + ML-KEM-768` with **zero wall-clock inputs** in any KDF.
- **P5 (Wire Metadata Indistinguishability):** Public relays observe neither tube identifiers nor plaintext/cert metadata, and under human-only fan-out or cover-padded fan-out cannot distinguish `human_vault` messages from `collaborative` AI messages by envelope count or payload size.

---

## 3. Segmented Cryptographic "Tubes"

Instead of encrypting a workspace under one shared group key, Mímir partitions $W$ into independent **tubes** sharing one user-facing conversation:

```
Workspace W (Humans H = {Alice, Bob})
 ├── Tube 0: human_vault   [Wrapped to: Alice, Bob]               (Zero AI keys)
 ├── Tube 1: dev-tube      [Wrapped to: Alice, Bob, Alice-AI]     (Cosigned Cert #1)
 └── Tube 2: ops-tube      [Wrapped to: Alice, Bob, Bob-AI]       (Cosigned Cert #2)
```

### 3.1 Tube Admission & Epoch Key Distribution
Only a verified human $H_i \in \mathcal{H}$ may issue a `TubeEpochDistribution` for $(W, T, e)$. Before constructing wrapped keys, the distributor—and independently every verifier on receipt—enforces:
1. `distributor` $\in \mathcal{H}$ with a valid Ed25519 signature over the canonical length-prefixed distribution payload (`aiCannotCreateTube` otherwise);
2. Every $H \in \mathcal{H}$ appears in `members` (`humanOmittedFromWorkspaceTube` otherwise);
3. If `tubeKind == .humanVault`, zero AI members and zero AI certificates are allowed (`aiNotAllowedInHumanVault` otherwise);
4. Every AI member in a `.collaborative` tube holds a verified, unrevoked, unexpired `CosignedKeyCert` bound specifically to $(W, T)$.

For epoch $e$, the distributor draws a 32-byte random `epochSecret` and wraps it independently to each admitted recipient $R$ using **hybrid post-quantum encapsulation** (`X25519` ephemeral key exchange concatenated with `ML-KEM-768` encapsulation):

$$K_{\text{wrap}}(R) = \text{HKDF-SHA256}\Big(\text{ikm} = \text{SS}_{\text{X25519}} \,\|\, \text{SS}_{\text{ML-KEM-768}},\; \text{salt} = \text{"pqrc-tube-wrap-v1"},\; \text{info} = \text{len}(W, T, e, R_{\text{pub}})\Big)$$

$$\text{ct}_{\text{wrap}}(R) = \text{AES-256-GCM}_{K_{\text{wrap}}(R)}\big(\text{epochSecret},\; \text{AD} = \text{len}(W, T, e, H_{\text{dist}}, R_{\text{pub}})\big)$$

Any AI not admitted to $(T, e)$ simply receives **no `WrappedEpochKey`**—neither on the wire nor in local agent storage.

### 3.2 Forward Secrecy Inside Multi-Party Tubes
A naive group epoch key loses forward secrecy if retained in memory. In Mímir, upon unwrapping `epochSecret`, every recipient immediately derives one initial symmetric chain key per admitted sender $S$:

$$ck_{S,0} = \text{HKDF-SHA256}\Big(\text{epochSecret},\; \text{salt} = \text{"pqrc-tube-chain-v1"},\; \text{info} = \text{len}(W, T, e, S_{\text{pub}})\Big)$$

and **immediately zeroizes `epochSecret`** from heap memory. Each message $n = 0, 1, \dots$ from sender $S$ steps the chain one-way:

$$mk_n = \text{HMAC-SHA256}(ck_{S,n}, \texttt{0x01}), \qquad ck_{S,n+1} = \text{HMAC-SHA256}(ck_{S,n}, \texttt{0x02})$$

$$(K_{\text{enc}}, N) = \text{HKDF-SHA256}(mk_n, \text{salt} = \text{"pqrc-tube-msg-v1"}, \text{info} = \text{"pqrc-tube-msgkeys"}, 44\text{ B})$$

Plaintext is padded to Eldr's fixed buckets $\{256, 1024, 4096, 16384, 65536\}$ before `AES-256-GCM` encryption, and $mk_n$ is erased after single use (out-of-order delivery caches skipped keys up to $\text{MAX\_SKIP} = 1000$). Every `TubeCipherEnvelope` is signed by the sender's Ed25519 key over `AD || ciphertext || certHash` so an AI possessing $K_{\text{epoch}}$ in a shared tube **cannot forge** a `.human` message.

### 3.3 Revocation & Clock-Free Post-Compromise Security
When an AI is revoked or a tube reaches `PQ_REKEY_INTERVAL = 50` messages, a workspace human rotates the tube to `epoch = e + 1` excluding the revoked AI's keys and adding its `certID` to `revokedCertIDs`. Recipients applying `e + 1` reject any replay of `e` (`.certRevoked` or `.unknownEpoch`), while excluded AIs wipe stale epoch state and cannot decrypt any subsequent traffic. Consistent with Eldr's key-schedule invariants, **no wall-clock value ever enters any HKDF or HMAC derivation**; timestamps serve strictly as AEAD-bound authorization gates and fuzzed wire metadata.

---

## 4. Cryptographically Co-Signed Keys

Tubes restrict *what an AI can read*; co-signed keys restrict *how an AI is tethered and whether it can act*. We evaluate two complementary mechanisms.

### 4.1 Layer A: Dual-Signed PQ Capability Certificates (`CosignedKeyCert`)
An AI endpoint generates $(A_{\text{sig}}, A_{\text{dh}}, A_{\text{kem}})$ locally and signs a `CosignedKeyRequest` committing to an explicit `(certID, workspaceID, tubeID, permissions, notBefore, activeUntil, certEpoch)`. A sponsoring human $H_i \in \mathcal{H}$ inspects the request, refuses `.createTube` by policy, and adds $H_{\text{sig}}$ over the **exact same injective length-prefixed canonical preimage**:

$$\text{preimage} = \text{"pqrc-cosign-cert-v1"} \,\|\, \text{len}(\text{version}) \,\|\, \text{len}(\text{certID}) \,\|\, \text{len}(W) \,\|\, \text{len}(T) \,\|\, \text{len}(H_{\text{pub}}) \,\|\, \text{len}(A_{\text{pub}}) \,\|\, \dots$$

Length-prefixing every field eliminates delimiter-collision scope transplants (e.g., `("ws|a", "b")` vs `("ws", "a|b")`), and empty wildcard tube strings are rejected (`wildcardTubeForbidden`). Verifiers require **both** valid Ed25519 signatures before trusting any key, decrypting an AI message, or honoring a `.write` claim. A `.readOnly` AI can decrypt collaborative tube messages yet fails fail-closed on both local send and remote verification even if it fabricates a signed ciphertext envelope.

### 4.2 Layer B: Live 2-of-2 Threshold Nostr Keys (`BIP-327 MuSig2`)
For public or relay-mediated Nostr actions (e.g., NIP-29 channel creation `kind: 9007`, group messages `kind: 9`, NIP-42 AUTH `kind: 22242`), certificates alone are enforced only by aware peers unless relays understand custom credentials. By aggregating a per-workspace human `secp256k1` subkey $H_{\text{ws}}$ and the AI's key $A_{\text{nostr}}$ via **BIP-327 MuSig2**:

$$P_{\text{tether}} = \text{MuSig2.Aggregate}([H_{\text{ws}}, A_{\text{nostr}}])$$

the resulting 32-byte x-only public key $P_{\text{tether}}$ is indistinguishable on the wire from a standard BIP-340 Nostr pubkey. To sign any event $E$, the AI sends $(E, \text{pubnonce}_A)$ to its human co-signer, whose `MuSigTetherPolicy` inspects `E.kind`, recipient `p` tags, and `activeUntil` *before* generating a single-use `~Copyable` `SecureNonce` and returning a partial signature.

**Key architectural finding (`SealCipher` incompatibility):** Because neither party possesses the aggregate private scalar $x_H + x_A$, a `MuSig2` key cannot perform single-key `secp256k1` ECDH required by NIP-44 / `SealCipher` (`kind: 13` seals). Consequently, Mímir cleanly assigns **`MuSig2` ($P_{\text{tether}}$)** to relay-enforced public/channel/AUTH signing (where stock relays reject rogue solo AI events with zero relay patches), and **`CosignedKeyCert` + PQ Tube Envelopes** to E2EE gift-wrapped messaging.

---

## 5. Wire Transport & Relay Metadata Indistinguishability

Carrying `TubeCipherEnvelope` inside `NIP-59` (`kind: 1059` gift wraps with `["p", recipient]` and NIP-40 `["expiration", ...]`) hides all tube IDs, cert IDs, and message plaintext from relays. However, our empirical wire probe uncovered three subtle leakage channels and eliminated two of them:

1. **Per-message certificate bloat (eliminated):** Including the full ~2.4 KB `CosignedKeyCert` (due to the 1,184 B `ML-KEM-768` public key) in every AI message makes AI authorship trivially distinguishable by wrap byte length. Moving full certs to `TubeEpochDistribution` and carrying only a 32-byte `certHash` shrinks the raw delta; wrapping serialized `TubeCipherEnvelope` payloads in `PQRCCore.Padding` equalizes `human_vault` and collaborative human wraps to **exact 4,041 bytes** on the wire.
2. **Residual 4-byte `sender_role` delta (documented for NIP amendment):** Inside Eldr's unpadded `SealCipher` layer (`GiftWrap.seal`), `RumorContent.sender_role` encodes `"identity"` (8 B) vs `"agent"` (5 B), producing an exact 4-byte base64 difference on outer `kind: 1059` wraps (`4,041 B` vs `4,037 B`). Padding the serialized inner rumor event in `GiftWrap.seal` closes this final 4-byte leak.
3. **Burst-count leakage across fan-out strategies:**

| Delivery Strategy | Public Relay Wraps/Msg (`2H + 2AI` Workspace) | Observer Tube Classification | Best For |
|---|---|---|---|
| **A: `directRelayFanOut`** | `human_vault`: `2`, `dev-tube`: `4` | **100%** (burst count reveals AI) | Baseline (leaks AI presence) |
| **B: `humanOnlyRelayPlusTetherForward`** | `human_vault`: `2`, `dev-tube`: `2` | **0% structural distinction** | Default (tethered AIs via human gateway) |
| **C: `coverPaddedDirectFanOut`** | `human_vault`: `4`, `dev-tube`: `4` (`4,041 B` uniform) | **0% structural distinction** | Unattended remote/cloud AIs |

Under **Strategy B** (recommended default), public relays deliver wraps **only to workspace humans**; each human's device forwards only admitted collaborative envelopes to its own tethered AIs. Under **Strategy C** (for unattended cloud AIs), non-admitted AIs receive `1024`-bucket-padded random chaff wraps indistinguishable from real traffic.

---

## 6. Empirical Verification & Scaling Evaluation

All experiments were executed deterministically in Swift 6.4 (`Xcode 27.1`, `arm64e-apple-macos14.0`, `swift-crypto 4.5.0`, `swift-secp256k1 0.23.2`) via `swift test --package-path spikes/TubesSpike` against Eldr's live `PQRCCore` and `PQRCNostr` implementations (`17/17` tests passing in `0.300s`).

### 6.1 Measured Primitive & Ceremony Costs
- **3-member (`2H + 1AI`) `ML-KEM-768 + X25519` epoch wrap + unwrap:** `4.20–8.15 ms` (`12,896 B` JSON distribution)
- **100 ratcheted tube messages (`encrypt + 2x decrypt`):** `52.03 ms` (`~0.52 ms` per message round)
- **Ed25519 `CosignedKeyCert` verification (`50x`):** `5.46 ms` total (`~0.11 ms` / verify)
- **BIP-327 `MuSig2` 2-of-2 Nostr signing ceremony (`50x`):** `242.58 ms` total (`~4.85 ms` / roundtrip, incl. BIP-340 verification)

### 6.2 Epoch Distribution Scaling Sweep ($N = 2 \dots 25$ Endpoints)

| Total Endpoints ($H + AI$) | Hybrid PQ Wrap Time | Single Member Unwrap | Distribution Size (Bytes) | Exceeds 64 KiB Inline Limit (`SPEC §11`) |
|---|---|---|---|---|
| $N = 2$ ($1\text{H}, 1\text{AI}$) | `1.67 ms` | `0.64 ms` | `9,431 B` | No |
| $N = 3$ ($2\text{H}, 1\text{AI}$) | `1.91 ms` | `0.73 ms` | `12,896 B` | No |
| $N = 5$ ($3\text{H}, 2\text{AI}$) | `3.02 ms` | `0.88 ms` | `22,006 B` | No |
| $N = 10$ ($5\text{H}, 5\text{AI}$) | `5.96 ms` | `1.47 ms` | `45,882 B` | No |
| $N = 15$ ($8\text{H}, 7\text{AI}$) | `9.40 ms` | `1.85 ms` | `67,571 B` | **Yes** (2 chunks) |
| $N = 25$ ($13\text{H}, 12\text{AI}$) | `21.01 ms` | `3.33 ms` | `113,133 B` | **Yes** (2 chunks) |

Even at 25 endpoints, full post-quantum key rotation finishes in ~21 ms; workspaces of 15+ endpoints trigger Eldr's existing `MessageChunker` (`SPEC §11`).

### 6.3 Adversarial Falsification Summary
Every security claim was tested by active attack simulations in `TubesSpikeTests`:
- `human_vault` decryption by admitted/unadmitted AIs → **Blocked** (`wrappedKeys` absent + `.unknownTube`).
- Cross-tube reading (`Alice-AI` reading `ops-tube`) → **Blocked**.
- AI memory dump after message 9 decrypting messages 0–9 → **Blocked** (`epochSecret` wiped; `duplicateOrReplayedMessage`).
- Revoked AI reading epoch 2 or replaying epoch 1 distribution → **Blocked** (`.permissionDenied` / `.certRevoked` / `.unknownEpoch`).
- AI solo `TubeCreate`, `.createTube` capability escalation, `.readOnly` crafted send, or `.human` role spoofing → **Blocked**.
- Scope transplant & delimiter collision `("ws|a", "b")` vs `("ws", "a|b")` → **Blocked**.
- `MuSig2` solo AI `kind: 9007` channel create / human solo framing / post-cosign tamper / policy-blocked DM → **Rejected** by both `NostrKeypair.verify` and stock `LocalRelaySimulator`.

---

## 7. Honest Limitations & Scope Boundaries

1. **Co-located single-process LLMs ($\mathcal{A}_4$):** Cryptography enforces hard isolation across separate keyholder processes, nodes (`eldr-node`, `Huginn`), and devices. An in-process on-device model (`FoundationModels` running in the same iOS memory space as decrypted human chats) relies on process-boundary isolation until executed in a separate worker/enclave.
2. **Malicious human insider ($\mathcal{A}_4$):** Because humans legitimately read every tube in $W$, cryptography cannot prevent an invited human from manually transcribing `human_vault` text into a separate AI out-of-band.
3. **Quantum horizon of `MuSig2`:** `secp256k1` Schnorr protects *live authorization* against classical forgery; long-term content confidentiality remains strictly protected by `ML-KEM-768 + X25519` inside PQRC tubes.

---

## 8. Conclusion

Mímir demonstrates that multi-human, multi-AI workspaces do not require sacrificing end-to-end privacy to convenience or relying on unverified AI compliance. By segmenting a workspace into hybrid post-quantum tubes, tethering AI identities via dual-signed capability certificates and optional 2-of-2 `MuSig2` relay keys, and delivering envelopes through human-only or cover-padded `kind: 1059` wraps, Eldr can enforce mathematically that AIs see only what they are authorized to read—and can neither chat nor spawn rooms without their human's cryptographic co-signature.

---

## References
1. Eldr Protocol Specification (`docs/pqrc-SPEC-v1_1.md`), Wire Format (`docs/NIP-XX-pqrc.md`), & Threat Model (`docs/THREAT_MODEL.md`).
2. S. Nakamoto, *Bitcoin: A Peer-to-Peer Electronic Cash System* (2008).
3. T. Ruffing et al., *BIP-327: MuSig2 for BIP340-Compatible Multi-Signatures*.
4. K. Krawczyk, *PQXDH & The Double Ratchet Algorithm* (Signal Specifications).
5. NIST FIPS 203, *Module-Lattice-Based Key-Encapsulation Mechanism Standard (ML-KEM)*.
6. Nostr NIP-59 (*Gift Wrap*) & NIP-44 / `pqrc-seal-v1`.
