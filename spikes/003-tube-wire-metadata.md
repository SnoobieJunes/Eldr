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

### 2. Trap Caught & Fixed: Per-Message Cert Bloat & Outer Seal Padding
- **Initial measurement (before fixes):**
  - Embedding the full `CosignedKeyCert` on every `TubeCipherEnvelope` would add ~2.4 KB to every AI message (because of the 1,184 B ML-KEM pubkey + signatures), making AI wraps trivially distinguishable by size.
  - Even after replacing inline certs with a 32-byte `certHash` (`sha256(cert.preimage)`), unpadded JSON inside `RumorContent.ciphertext` leaked **140 bytes** on the wire (`human-vault = 3253 B`, `dev-human = 3245 B`, `dev-ai = 3385 B`) via the outer `SealCipher` ChaChaPoly stream cipher!
- **After inner `Padding.pad` only (`padOuterSeal: false`):**
  - `human-vault` wrap size = `4041 B`, `dev-tube` (human) = `4041 B`, `dev-tube` (AI) = `4037 B` (residual 4-byte delta from `RumorContent.sender_role`: `"identity"` 8 B vs `"agent"` 5 B).
- **After adding opt-in outer seal padding (`padOuterSeal: true` -> 256 B JSON alignment before `SealCipher`):**
  - `human-vault` = **`4181 B`**
  - `dev-tube` (human) = **`4181 B`**
  - `dev-tube` (AI) = **`4181 B`**
  - Opaque cover chaff = **`4181 B`** (**0-byte delta across every message type**, 100% decodable by stock `GiftWrap.unwrap`, zero impact on frozen v1 vectors!).

### 3. Burst-Count Metadata Leak (`Direct Relay Fan-Out` vs `Human-Only Relay` vs `Mitigated Cover-Padded Strategy C`)
Tested across `Spike003` (`2 Humans + 2 Remote AIs`, 5 msgs/tube) and `Spike004` (`coverPaddedDirectFanOut` with `EphemeralKeyManager` `kind: 10422` + `padOuterSeal: true` + offline sponsor):

| Delivery Strategy | `human-vault` wraps/msg | `dev-tube` wraps/msg | Relay Observer Classification Accuracy |
|---|---|---|---|
| **Strategy A: `directRelayFanOut`** (relay wraps to Humans + admitted AIs) | `[2, 2, 2, 2, 2]` | `[4, 4, 4, 4, 4]` | **100%** (burst count directly reveals AI participation & AI count) |
| **Strategy B: `humanOnlyRelayPlusTetherForward`** (relay wraps ONLY to Humans; owner forwards `dev-tube` locally) | `[2, 2, 2, 2, 2]` | `[2, 2, 2, 2, 2]` | **0% structural signal** (requires owner's phone online to forward) |
| **Strategy C (Mitigated Target): `coverPaddedDirectFanOut`** (`kind: 10422` rotating `p`-tags + `4181 B` outer seal padding + any-human offline revocation) | `4` (`[4181, 4181, 4181, 4181]`) | `4` (`[4181, 4181, 4181, 4181]`, human & AI identical!) | **0% structural signal** AND **supports async AI work while sponsor is offline** |

### Recommendation for Eldr (`SnoobieJunes/Eldr#54`)
Ship **Strategy C with all built-in mitigations** as the target product transport for Eldr workspaces:
- **Offline-human async support:** Pre-approved remote AIs pull `dev-tube` directly from relays while the sponsoring human is offline, while `human_vault` uses identical `4181 B` chaff wraps.
- **Rotating `kind: 10422` receiving keys (`EphemeralKeyManager`):** Prevents passive relay observers from tracking static AI pubkeys across bursts/workspaces (with per-workspace Nostr keys on anchor relays).
- **Short cert TTLs + any-human emergency revocation:** Any invited human can revoke a rogue AI and rotate `dev-tube` to `epoch + 1` even while the AI's sponsor is offline (`Spike001`).
- Keep **Strategy B** available as an optional zero-chaff optimization when an AI runs strictly tethered to an online phone/Mac.
