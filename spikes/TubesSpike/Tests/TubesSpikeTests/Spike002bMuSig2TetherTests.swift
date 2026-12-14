// SPDX-License-Identifier: Apache-2.0
import Crypto
import Foundation
import P256K
import PQRCCore
import PQRCNostr
import Testing
@testable import TubesSpike

@Suite("Spike 002b: BIP-327 MuSig2 2-of-2 Tethered Nostr Signing")
struct Spike002bMuSig2TetherTests {
    private func randomSecpKey(_ seed: UInt64) throws -> Data {
        let rng = SeededRandomSource(seed: seed)
        return try NostrKeypair(randomSource: rng).privateKeyData
    }

    @Test
    func muSig2Aggregate_producesStandardBIP340Event_acceptedByStockRelay() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let hPriv = try randomSecpKey(9001)
        let aPriv = try randomSecpKey(9002)

        let human = try HumanMuSigCosigner(privateKeyData: hPriv, clock: clock)
        let ai = try AIMuSigParticipant(privateKeyData: aPriv)
        let agg = try MuSigTether.aggregateKey(
            humanCompressedPub: human.compressedPublicKeyData(),
            aiCompressedPub: ai.compressedPublicKeyData()
        )

        let policy = MuSigTetherPolicy(
            allowedKinds: [9, 13, 1059],
            allowedRecipientPTags: nil,
            activeUntil: 1_800_003_600
        )

        // AI proposes a kind-9 chat event; human cosigns after verifying policy.
        let unsigned = NostrEvent(
            pubkey: agg.xonlyHex,
            createdAt: clock.now(),
            kind: 9,
            tags: [["h", "ws-eldr"]],
            content: "encrypted-tube-ref"
        )
        let signed = try await ai.signEventWithCosigner(
            unsigned, aggregate: agg, humanCosigner: human, policy: policy
        )

        #expect(signed.pubkey == agg.xonlyHex)
        #expect(NostrKeypair.verify(signed))

        // Publish to stock LocalRelaySimulator (zero custom MuSig relay logic needed!).
        let relay = LocalRelaySimulator()
        let conn = await relay.connect()
        let ack = try await conn.publish(signed)
        #expect(ack.accepted == true)
        #expect(await relay.storedEventCount == 1)
    }

    @Test
    func rogueAISoloSign_failsBIP340Verification_andStockRelayRejects() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let hPriv = try randomSecpKey(9101)
        let aPriv = try randomSecpKey(9102)

        let human = try HumanMuSigCosigner(privateKeyData: hPriv, clock: clock)
        let ai = try AIMuSigParticipant(privateKeyData: aPriv)
        let agg = try MuSigTether.aggregateKey(
            humanCompressedPub: human.compressedPublicKeyData(),
            aiCompressedPub: ai.compressedPublicKeyData()
        )

        let rogueGroupCreate = NostrEvent(
            pubkey: agg.xonlyHex,
            createdAt: clock.now(),
            kind: 9007,
            tags: [["h", "rogue-room"]],
            content: ""
        )
        let rogueSigned = try await ai.attemptRogueSoloSign(rogueGroupCreate, aggregate: agg)
        #expect(NostrKeypair.verify(rogueSigned) == false)

        // Symmetric check: human alone ALSO cannot frame the tethered key without AI participation.
        let humanSolo = try await human.attemptHumanSoloSign(rogueGroupCreate, aggregate: agg)
        #expect(NostrKeypair.verify(humanSolo) == false)

        let relay = LocalRelaySimulator()
        let conn = await relay.connect()
        let ack = try await conn.publish(rogueSigned)
        #expect(ack.accepted == false)
        #expect(await relay.storedEventCount == 0)
    }

    @Test
    func humanPolicyGate_blocksGroupCreate_unauthorizedRecipient_andPostSignTamper() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let hPriv = try randomSecpKey(9201)
        let aPriv = try randomSecpKey(9202)
        let allowedBobHex = try NostrKeypair(randomSource: SeededRandomSource(seed: 9203)).publicKeyHex
        let rogueStrangerHex = try NostrKeypair(randomSource: SeededRandomSource(seed: 9204)).publicKeyHex

        let human = try HumanMuSigCosigner(privateKeyData: hPriv, clock: clock)
        let ai = try AIMuSigParticipant(privateKeyData: aPriv)
        let agg = try MuSigTether.aggregateKey(
            humanCompressedPub: human.compressedPublicKeyData(),
            aiCompressedPub: ai.compressedPublicKeyData()
        )

        let policy = MuSigTetherPolicy(
            allowedKinds: [9, 1059],
            allowedRecipientPTags: [allowedBobHex],
            activeUntil: 1_800_003_600
        )

        // 1. Rogue kind:9007 group creation blocked before nonce/partial sig generation.
        let groupCreate = NostrEvent(pubkey: agg.xonlyHex, createdAt: clock.now(), kind: 9007, tags: [], content: "")
        await #expect(throws: TubesSpikeError.policyRejected("kind 9007 forbidden for AI")) {
            _ = try await ai.signEventWithCosigner(groupCreate, aggregate: agg, humanCosigner: human, policy: policy)
        }

        // 2. Rogue DM p-tagged to unauthorized stranger blocked.
        let rogueDM = NostrEvent(
            pubkey: agg.xonlyHex, createdAt: clock.now(), kind: 1059,
            tags: [["p", rogueStrangerHex]], content: "leak"
        )
        await #expect(throws: TubesSpikeError.policyRejected("recipient \(rogueStrangerHex) not allowed")) {
            _ = try await ai.signEventWithCosigner(rogueDM, aggregate: agg, humanCosigner: human, policy: policy)
        }

        // 3. Authorized p-tag succeeds.
        let okDM = NostrEvent(
            pubkey: agg.xonlyHex, createdAt: clock.now(), kind: 1059,
            tags: [["p", allowedBobHex]], content: "sealed"
        )
        var signedOK = try await ai.signEventWithCosigner(okDM, aggregate: agg, humanCosigner: human, policy: policy)
        #expect(NostrKeypair.verify(signedOK))

        // 4. Mutating content after human cosigned invalidates signature.
        signedOK.content = "tampered"
        signedOK.id = signedOK.computedID()
        #expect(NostrKeypair.verify(signedOK) == false)

        // 5. Expiry stops AI signing immediately without revocation propagation!
        clock.set(1_800_003_601)
        await #expect(throws: TubesSpikeError.certExpired) {
            _ = try await ai.signEventWithCosigner(okDM, aggregate: agg, humanCosigner: human, policy: policy)
        }
    }

    @Test
    func benchmark_muSig2RoundTrip_vsEd25519CertVerify() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let hPriv = try randomSecpKey(9301)
        let aPriv = try randomSecpKey(9302)
        let human = try HumanMuSigCosigner(privateKeyData: hPriv, clock: clock)
        let ai = try AIMuSigParticipant(privateKeyData: aPriv)
        let agg = try MuSigTether.aggregateKey(
            humanCompressedPub: human.compressedPublicKeyData(),
            aiCompressedPub: ai.compressedPublicKeyData()
        )
        let policy = MuSigTetherPolicy(allowedKinds: [9], activeUntil: 1_800_003_600)

        let t0 = ContinuousClock.now
        for i in 0..<50 {
            let ev = NostrEvent(pubkey: agg.xonlyHex, createdAt: clock.now(), kind: 9, tags: [], content: "m-\(i)")
            let signed = try await ai.signEventWithCosigner(ev, aggregate: agg, humanCosigner: human, policy: policy)
            #expect(NostrKeypair.verify(signed))
        }
        let tMuSig = t0.duration(to: .now)

        // Compare against Ed25519 CosignedKeyCert verification x50
        let rA = SeededRandomSource(seed: 9401)
        let rAI = SeededRandomSource(seed: 9402)
        let hEd = try PQRCIdentity(randomSource: rA)
        let aiEd = try PQRCIdentity(randomSource: rAI)
        let aiDH = try Curve25519.KeyAgreement.PrivateKey(rawRepresentation: rAI.bytes(32))
        let aiKEM = try MLKEM768.PrivateKey(seedRepresentation: rAI.bytes(64), publicKey: nil)
        let req = try CosignedKeyCert.buildRequest(
            certID: "b1", workspaceID: "ws", tubeID: "t1",
            humanIdentityPub: hEd.publicKeyData, aiIdentity: aiEd,
            aiDHPub: aiDH.publicKey.rawRepresentation, aiKEMPub: aiKEM.publicKey.rawRepresentation,
            notBefore: 1_800_000_000, activeUntil: 1_800_003_600, certEpoch: 1
        )
        let cert = try CosignedKeyCert.cosign(request: req, humanIdentity: hEd)
        let humans: Set<Data> = [hEd.publicKeyData]
        let t1 = ContinuousClock.now
        for _ in 0..<50 {
            _ = try CosignedCertVerifier.verify(
                cert, expectedWorkspaceID: "ws", expectedTubeID: "t1",
                workspaceHumans: humans, now: clock.now()
            )
        }
        let tCert = t1.duration(to: .now)
        print("[BENCH Spike002] 50x MuSig2 2-of-2 roundtrips=\(tMuSig), 50x Ed25519 CosignedCert verify=\(tCert)")
    }
}
