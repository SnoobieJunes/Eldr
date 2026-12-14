# Spike 002 — Cryptographically Cosigned Keys (`002a` vs `002b`)

## Question
How should human + AI key cosigning cryptographically guarantee that **an AI is tethered to its human and cannot chat, escalate privileges, or create a chat/tube without its human's cosignature**?

We built and benchmarked **both** candidate designs using only Eldr's existing cryptographic primitives:
- **002a (`CosignedKeyCert`):** Dual-signed scoped Ed25519 + X25519 + ML-KEM-768 certificates inside `PQRCCore`.
- **002b (`P256K.MuSig`):** BIP-327 2-of-2 threshold Schnorr key aggregation on `secp256k1` inside `PQRCNostr` (`swift-secp256k1 0.23.2`).

## Implementation Tested
- `spikes/TubesSpike/Sources/TubesSpike/CanonicalEncoding.swift`
- `spikes/TubesSpike/Sources/TubesSpike/CosignedKeyCert.swift`
- `spikes/TubesSpike/Sources/TubesSpike/MuSigTether.swift`
- `spikes/TubesSpike/Tests/TubesSpikeTests/Spike002aCosignedCertTests.swift`
- `spikes/TubesSpike/Tests/TubesSpikeTests/Spike002bMuSig2TetherTests.swift`

---

## Head-to-Head Comparison

| Property | 002a: `CosignedKeyCert` (`PQRCCore`) | 002b: `P256K.MuSig` 2-of-2 (`PQRCNostr`) |
|---|---|---|
| **Cryptographic Primitive** | Ed25519 dual-sig + X25519 + ML-KEM-768 | BIP-327 MuSig2 over `secp256k1` (BIP-340 Schnorr) |
| **Quantum Resistance** | Signatures classical Ed25519; tube key exchange **hybrid PQ (`ML-KEM-768`)** | Classical `secp256k1` (for Nostr event auth only, never content confidentiality) |
| **Measured Latency** | **0.095 ms / verify** (`4.76 ms` for 50 verifications) | **4.70 ms / 2-round ceremony** (`234.96 ms` for 50 roundtrips) |
| **Offline Autonomous Window** | **Yes** — AI can act inside `(tubeID, [notBefore, activeUntil])` once cosigned | **No** — requires live 2-round exchange with human device per Nostr event |
| **Revocation Speed** | Requires epoch rotation (`TubeRekey`) + peer propagation | **Instantaneous** — human stops co-signing, zero propagation needed |
| **Stock Nostr Relay Enforcement** | Enforced by verified Eldr peers (relay doesn't see inner certs) | **Enforced by ANY stock Nostr/Buzz relay** (`NostrKeypair.verify` passes/fails natively) |
| **Blocks Rogue AI Chat Creation** | **Yes** — AI requests with `.createTube` fail cosign; `createOrRotateTube` requires `workspaceHumans` sig | **Yes** — `HumanMuSigCosigner` blocks `kind: 9007` before nonce gen; solo AI sig fails BIP-340 verify |
| **Mutual Non-Framing** | Human cannot forge AI's `aiSignature` or swap AI keys after CSR | Neither AI nor Human can produce a valid BIP-340 sig for `P_tether` solo |
| **NIP-59 `SealCipher` Compatibility** | Native (works inside PQRC rumors/tubes) | **Incompatible for `kind: 13` ECDH** (no single-holder private scalar!) |

---

## Crucial Discovery from Spike 002b (`MuSig2` + `SealCipher`)
1. **`P256K.MuSig` compiles cleanly in Swift 6.4 (`Xcode 27.1`) with zero new deps:** `swift-secp256k1 0.23.2` already linked by `PQRCNostr` exposes `P256K.MuSig.aggregate`, `Nonce.generate`, `partialSignature`, and `aggregateSignatures`, using `~Copyable` `SecureNonce` types that zeroize C nonce memory on use (defending against BIP-327's catastrophic nonce-reuse key-leak hazard).
2. **`MuSig2` cannot directly drive `SealCipher` ECDH (`kind: 13`):** `GiftWrap.seal` computes `secp256k1 ECDH(senderPriv, peerPub)`. In 2-of-2 MuSig2, neither human nor AI holds the aggregate scalar $x_H + x_A$, so `P_tether` cannot perform single-key `SealCipher` ECDH.
   - **Clean split:** Use **`P_tether` (`MuSig2`)** for relay-facing / channel / NIP-29 / NIP-42 AUTH Nostr events (`kind: 1, 9, 9007, 22242`), and **`CosignedKeyCert` (`002a`) + PQ Tube Envelopes (`001`)** for E2EE workspace tubes and NIP-59 gift wraps.

## Security Assertions Proven in Tests
- **002a (`5/5` tests passed, `0.021s`):**
  - Neither AI CSR alone nor stranger/AI self-cosigning verifies; swapping `aiDHPub`/`aiKEMPub` after AI signed fails `invalidAICosignature`.
  - `.createTube` escalation fails at cosign (`aiCannotCreateTube`); raw `createOrRotateTube` by AI fails; flipping `.readOnly` bits breaks signature verification.
  - `.readOnly` AI decrypts messages but fails local send AND fails Bob's receiver validation even with a hand-crafted signed envelope (`permissionDenied`).
  - AI spoofing `participantType = .human` fails (`unauthorizedHumanSigner`).
  - Wildcard `tubeID = ""` forbidden; length-prefixed canonical preimage prevents `("ws|a", "b")` vs `("ws", "a|b")` delimiter collisions; expired certs fail closed.
- **002b (`4/4` tests passed, `0.245s`):**
  - Aggregate `P_tether` signs `kind: 9` event accepted by `LocalRelaySimulator`.
  - AI solo signature (`kind: 9007`) fails `NostrKeypair.verify` and is rejected by stock `LocalRelaySimulator` (`invalid: bad sig`).
  - Human solo signature also fails `NostrKeypair.verify` (mutual non-impersonation).
  - `HumanMuSigCosigner` policy blocks `kind: 9007` and unauthorized `p`-tag DMs before generating nonces; post-cosign event mutation breaks BIP-340 verify; advancing clock past `activeUntil` halts signing with zero revocation propagation.
