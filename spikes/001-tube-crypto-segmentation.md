# Spike 001 — Cryptographic Tube Segmentation (`tube-crypto-segmentation`)

## Question
Can a single logical Eldr Workspace / group chat be partitioned into independent cryptographic **"tubes"** such that:
1. All invited humans automatically decrypt every tube in the workspace,
2. AI endpoints mathematically lack decryption keys for `human_vault` and any un-admitted tube (not merely software-filtered post-decryption),
3. Forward Secrecy (FS) and post-revocation Post-Compromise Security (PQ-PCS) hold without timers in the key schedule?

## Implementation Tested
- `spikes/TubesSpike/Sources/TubesSpike/TubeCrypto.swift`
- `spikes/TubesSpike/Tests/TubesSpikeTests/Spike001TubeSegmentationTests.swift`

### Key Schedule Design (SPEC §2 & Invariants 1–3 Compliant)
- **Tube Kinds:**
  - `.humanVault`: permits ONLY `workspaceHumans`. Rejects any AI admission (`aiNotAllowedInHumanVault`).
  - `.collaborative`: admits ALL `workspaceHumans` (rejects omitting any workspace human via `humanOmittedFromWorkspaceTube`) plus AIs presenting a valid `CosignedKeyCert` for that exact `(workspaceID, tubeID)`.
- **Hybrid PQ Epoch Key Distribution (`TubeEpochDistribution`):**
  - On tube creation or membership change (AI add/revoke) or every `PQ_REKEY_INTERVAL = 50` messages, a human distributor draws fresh `epochSecret` (32 B), wraps it per admitted member via **both** ephemeral `X25519` and `ML-KEM-768` + `HKDF-SHA256` + `AES-256-GCM`, and signs the distribution with `H_id`.
  - On unwrap, every participant derives initial per-sender symmetric chain keys `ck_{S, 0}` via `HKDF-SHA256` and **immediately zeroizes `epochSecret`**.
- **Per-Message Ratcheting & Authenticity:**
  - Each sender advances `mk = HMAC(ck, 0x01)`, `ck' = HMAC(ck, 0x02)` (single-use `mk`, wiped on decrypt; out-of-order bounded by `MAX_SKIP = 1000`).
  - Plaintexts pad via `PQRCCore.Padding` (`{256..65536}` buckets).
  - Every envelope carries an Ed25519 `senderSignature` over canonical length-prefixed `AD || ciphertext || certHash` so admitted tube members cannot impersonate one another (an AI cannot forge a human message inside a shared tube).
  - No `Clock` value ever enters any KDF.

## Results & Measured Numbers

| Metric / Assertion | Observed Result |
|---|---|
| Test suite (`Spike001TubeSegmentationTests`) | **5/5 tests passed** (`0.061s`) |
| 3-member (`2 humans + 1 AI`) `ML-KEM-768 + X25519` epoch wrap + unwraps | **4.20 ms** |
| Serialized `TubeEpochDistribution` size (3 members, JSON) | **12,896 bytes** (~4.3 KB per member due to 1,184 B ML-KEM ek + 1,088 B ciphertext) |
| 100 messages (`encrypt + 2x decrypt` across human + AI) | **52.03 ms** (~0.52 ms/msg total) |
| Human reads `human-vault`, `dev-tube`, `ops-tube` | **Pass** — Bob & Alice decrypt all 3 tubes |
| `Alice-AI` attempts to apply `human-vault` / `ops-tube` or decrypt raw envelopes | **Blocked** (`permissionDenied` on distribution; `unknownTube` on raw envelope; `wrappedKeys` count = 2, zero AI key wraps exist) |
| AI revocation (`epoch 1 -> epoch 2` via `ML-KEM-768 + X25519`) | **Pass** — `Alice-AI` stale epoch state is wiped; epoch 2 messages fail decryption; epoch 1 replay fails `.certRevoked`; clean epoch 2 replay after epoch 3 fails `.unknownEpoch(2)` |
| Forward Secrecy (memory snapshot captured from `Alice-AI` after msg 9) | **Pass** — msgs `0..9` fail decryption from captured snapshot (`duplicateOrReplayedMessage`), msg `10+` decrypts |
| Out-of-order delivery (`3, 1, 0, 2`) + replay of `1` | **Pass** — all 4 decrypt once; replay fails (`duplicateOrReplayedMessage`) |
| Message-driven 50-message PQ rekey signal + 5-day clock jump | **Pass** — `needsMessageDrivenRekey == true` at message 50; clock jump leaves key schedule intact |

## Traps & Findings
1. **`epochSecret` must be wiped immediately after expanding `ck_{S, 0}`:** If an endpoint kept `epochSecret` cached across messages, compromising that AI at message 10 would allow recomputing `mk_0..mk_9`. Deriving all initial sender chains up-front and zeroizing `epochSecret` (while bumping `epoch += 1` whenever a new member joins) preserves true FS inside a multi-party tube.
2. **Distribution size scales linearly (`~4.3 KB` / member):** A 15-member workspace epoch rotation is ~64 KB and will require Eldr's existing `SPEC §11` relay chunking (`MessageChunker`) above ~15 members.
3. **Physical process boundary:** When an AI lives on `eldr-node`, `Huginn`, a remote agent, or an isolated process without `H_id`, cryptographic isolation is complete. For an in-process iOS `FoundationModels` call inside the same app memory that already holds unlocked human chats, isolation remains software-enforced unless inference runs out-of-process.
