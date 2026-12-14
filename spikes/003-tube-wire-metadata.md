# Spike 003 — Relay Wire Metadata & Burst-Count Leakage (`tube-wire-metadata`)

## Question
When segmented workspace tubes (`human_vault` vs `dev-tube`) travel inside `NIP-59` gift wraps (`PQRCNostr.GiftWrap`) over `LocalRelaySimulator`, what metadata leaks to a hostile relay observer — and can we eliminate it without breaking `SPEC §0` / `SPEC §12`?

## Implementation Tested
- `spikes/TubesSpike/Sources/TubesSpike/TubeWireTransport.swift`
- `spikes/TubesSpike/Tests/TubesSpikeTests/Spike003WireMetadataTests.swift`

---

## Findings & Exact Measurements

### 1. Cleartext Nostr Tags & Content Scan (`0%` Cleartext Leakage)
- Every stored `kind: 1059` event on `LocalRelaySimulator` carries **only** `["p", recipient]` and `["expiration", created_at + 7d]`.
- Canary scans across all serialized wire events confirm **zero** occurrences of `tubeID`, `workspaceID`, `certID`, `"agent"`, `"human"`, or message plaintext.
- Inner `Padding.pad` maps `"hi"` and a 140-byte message identically to `276` ciphertext bytes (`4 + 256 + 16` GCM tag).

### 2. Trap Caught & Fixed: Per-Message Cert Bloat & Outer Envelope Padding
- **Initial measurement (before fix):**
  - Embedding the full `CosignedKeyCert` on every `TubeCipherEnvelope` would add ~2.4 KB to every AI message (because of the 1,184 B ML-KEM pubkey + signatures), making AI wraps trivially distinguishable by size.
  - Even after replacing inline certs with a 32-byte `certHash` (`sha256(cert.preimage)`), unpadded JSON inside `RumorContent.ciphertext` leaked **140 bytes** on the wire (`human-vault = 3253 B`, `dev-human = 3245 B`, `dev-ai = 3385 B`) via the outer `SealCipher` ChaChaPoly stream cipher!
- **After adding `Padding.pad` to the serialized `TubeCipherEnvelope` (`TubeWireCodec`):**
  - `human-vault` wrap size = **`4041 B`**
  - `dev-tube` (human msg) wrap size = **`4041 B`** (**exact byte parity!**)
  - `dev-tube` (AI msg) wrap size = **`4037 B`** (**4-byte residual delta**)
- **Root cause of the 4-byte residual delta (`4041` vs `4037`):**
  - `RumorContent.sender_role` is `"identity"` (8 bytes) for humans vs `"agent"` (5 bytes) for AI (a 3-byte JSON delta → 4 base64 bytes) *outside* `ciphertext`, and `PQRCNostr.SealCipher` does not pad the serialized `NostrEvent` rumor JSON itself.
  - *Actionable fix for production NIP:* Either pad the serialized rumor JSON inside `GiftWrap.seal` (`SealCipher`) to a small bucket (e.g., next multiple of 64/256 bytes) or carry a fixed-length field so `"identity"` vs `"agent"` never leaks 4 bytes to relays on `kind: 1059` wraps.

### 3. Burst-Count Metadata Leak (`Direct Relay Fan-Out` vs `Human-Only Relay` vs `Cover-Padded Fan-Out`)
Tested across `Spike003` (`2 Humans + 2 Remote AIs`, 5 msgs/tube) and `Spike004` (`coverPaddedDirectFanOut`):

| Delivery Strategy | `human-vault` wraps/msg | `dev-tube` wraps/msg | Relay Observer Classification Accuracy |
|---|---|---|---|
| **Strategy A: `directRelayFanOut`** (relay wraps to Humans + admitted AIs) | `[2, 2, 2, 2, 2]` | `[4, 4, 4, 4, 4]` | **100%** (burst count directly reveals AI participation & AI count) |
| **Strategy B: `humanOnlyRelayPlusTetherForward`** (relay wraps ONLY to Humans; owner forwards `dev-tube` locally) | `[2, 2, 2, 2, 2]` | `[2, 2, 2, 2, 2]` | **0% structural signal** (identical wrap count, identical tags, identical `4041 B` human wrap size) |
| **Strategy C: `coverPaddedDirectFanOut`** (relay wraps to all Humans + all workspace AIs with `4041 B` opaque chaff to non-admitted AIs) | `4` (`[4041, 4041, 4041, 4041]`) | `4` (`[4041, 4041, 4041, 4041]`) | **0% structural signal** (works even for unattended remote AIs when human is offline) |

### Recommendation for Eldr
Adopt **Strategy B (`humanOnlyRelayPlusTetherForward`)** as the default transport for workspace tubes:
- Public relays only ever deliver `kind: 1059` wraps to workspace humans (hiding both AI pubkeys and AI participation count).
- Each human's own client (iPhone / Mac) forwards only admitted AI-tube envelopes to its tethered `eldr-node` / `Huginn` — and even if a bug attempted to forward `human-vault`, the AI endpoint still cryptographically fails decryption (`unknownTube`) because zero `human-vault` keys were ever wrapped to any AI key.
- If a remote/cloud AI must be addressed *without* its human online (unattended Strategy A mode), clearly surface the wrap-count metadata tradeoff in `THREAT_MODEL.md` (or optionally emit constant $N_H + N_{AI}$ cover wraps).
