// SPDX-License-Identifier: Apache-2.0
import Foundation
import PQRCCore
import Testing
@testable import TubesSpike

@Suite("Spike 001: Cryptographic Tube Segmentation")
struct Spike001TubeSegmentationTests {
    private struct Rig {
        let clock: FixedClock
        let alice: TubeEndpoint
        let bob: TubeEndpoint
        let aliceAI: TubeEndpoint
        let bobAI: TubeEndpoint
        let manifest: WorkspaceManifest
        let humanPubs: [TubeEndpointPublicKeys]

        static func make() async throws -> Rig {
            let clock = FixedClock(now: 1_800_000_000)
            let rAlice = SeededRandomSource(seed: 101)
            let rBob = SeededRandomSource(seed: 202)
            let rAliceAI = SeededRandomSource(seed: 303)
            let rBobAI = SeededRandomSource(seed: 404)

            let aliceID = try PQRCIdentity(randomSource: rAlice)
            let bobID = try PQRCIdentity(randomSource: rBob)
            let aliceAIID = try PQRCIdentity(randomSource: rAliceAI)
            let bobAIID = try PQRCIdentity(randomSource: rBobAI)

            let alice = try TubeEndpoint(
                participantType: .human, identity: aliceID, clock: clock,
                randomSource: rAlice, nonceSource: rAlice
            )
            let bob = try TubeEndpoint(
                participantType: .human, identity: bobID, clock: clock,
                randomSource: rBob, nonceSource: rBob
            )
            let aliceAI = try TubeEndpoint(
                participantType: .agent, identity: aliceAIID, clock: clock,
                randomSource: rAliceAI, nonceSource: rAliceAI
            )
            let bobAI = try TubeEndpoint(
                participantType: .agent, identity: bobAIID, clock: clock,
                randomSource: rBobAI, nonceSource: rBobAI
            )

            let manifest = try WorkspaceManifest.create(
                workspaceID: "ws-eldr-core",
                creator: aliceID,
                humans: [aliceID.publicKeyData, bobID.publicKeyData]
            )
            for ep in [alice, bob, aliceAI, bobAI] {
                try await ep.enrollWorkspace(manifest)
            }
            let aKeys = await alice.publicKeys
            let bKeys = await bob.publicKeys
            return Rig(
                clock: clock, alice: alice, bob: bob, aliceAI: aliceAI, bobAI: bobAI,
                manifest: manifest, humanPubs: [aKeys, bKeys]
            )
        }
    }

    @Test
    func singleWorkspace_humansSeeAllTubes_aiReadsOnlyAdmittedTube() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys
        let bobAIKeys = await rig.bobAI.publicKeys

        // 1. Human-only vault tube (zero AI wraps).
        let vaultDist = try await rig.alice.createOrRotateTube(
            tubeID: "human-vault",
            tubeKind: .humanVault,
            humanRecipients: rig.humanPubs,
            aiAdmissions: []
        )
        #expect(vaultDist.wrappedKeys.count == 2)
        try await rig.bob.applyDistribution(vaultDist)

        // Ensure AIs are cryptographically excluded from human-vault even if handed the distribution.
        await #expect(throws: TubesSpikeError.self) {
            try await rig.aliceAI.applyDistribution(vaultDist)
        }
        await #expect(throws: TubesSpikeError.self) {
            try await rig.bobAI.applyDistribution(vaultDist)
        }
        #expect(await rig.aliceAI.hasTubeKey("human-vault") == false)
        #expect(await rig.bobAI.hasTubeKey("human-vault") == false)

        // 2. Collaborative tube admitting Alice-AI (cosigned by Alice) — Bob-AI is NOT admitted.
        let reqAliceAI = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-alice-dev-1",
            workspaceID: "ws-eldr-core",
            tubeID: "dev-tube",
            humanIdentityPub: rig.alice.identityPublicKey,
            permissions: .readWrite,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_003_600,
            certEpoch: 1
        )
        let certAliceAI = try await rig.alice.cosignAIRequest(reqAliceAI)
        let devDist = try await rig.alice.createOrRotateTube(
            tubeID: "dev-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(aliceAIKeys, certAliceAI)]
        )
        try await rig.bob.applyDistribution(devDist)
        try await rig.aliceAI.applyDistribution(devDist)
        await #expect(throws: TubesSpikeError.self) {
            try await rig.bobAI.applyDistribution(devDist)
        }

        // 3. Bob opens ops-tube admitting Bob-AI — Alice still receives it automatically!
        let reqBobAI = try await rig.bobAI.requestCosignedAccess(
            certID: "cert-bob-ops-1",
            workspaceID: "ws-eldr-core",
            tubeID: "ops-tube",
            humanIdentityPub: rig.bob.identityPublicKey,
            permissions: .readWrite,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_003_600,
            certEpoch: 1
        )
        let certBobAI = try await rig.bob.cosignAIRequest(reqBobAI)
        let opsDist = try await rig.bob.createOrRotateTube(
            tubeID: "ops-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(bobAIKeys, certBobAI)]
        )
        try await rig.alice.applyDistribution(opsDist)
        try await rig.bobAI.applyDistribution(opsDist)
        await #expect(throws: TubesSpikeError.self) {
            try await rig.aliceAI.applyDistribution(opsDist)
        }

        // Send messages across all 3 tubes.
        let vaultMsg = try await rig.alice.sendMessage(text: "Payroll & legal stay off AI", inTube: "human-vault")
        let devHumanMsg = try await rig.bob.sendMessage(text: "Refactor DoubleRatchet actor", inTube: "dev-tube")
        let devAIMsg = try await rig.aliceAI.sendMessage(text: "Patch ready for review", inTube: "dev-tube")
        let opsMsg = try await rig.bobAI.sendMessage(text: "Relay health green", inTube: "ops-tube")

        // Humans see ALL messages across ALL tubes.
        #expect(try await rig.bob.receiveMessage(vaultMsg).payload.text == "Payroll & legal stay off AI")
        #expect(try await rig.alice.receiveMessage(devHumanMsg).payload.text == "Refactor DoubleRatchet actor")
        let aDecDevAI = try await rig.alice.receiveMessage(devAIMsg)
        let bDecDevAI = try await rig.bob.receiveMessage(devAIMsg)
        #expect(aDecDevAI.participantType == .agent)
        #expect(aDecDevAI.certID == "cert-alice-dev-1")
        #expect(bDecDevAI.payload.text == "Patch ready for review")
        #expect(try await rig.alice.receiveMessage(opsMsg).payload.text == "Relay health green")

        // Alice-AI reads dev-tube ONLY, cryptographically fails on human-vault & ops-tube.
        #expect(try await rig.aliceAI.receiveMessage(devHumanMsg).payload.text == "Refactor DoubleRatchet actor")
        await #expect(throws: TubesSpikeError.unknownTube("human-vault")) {
            _ = try await rig.aliceAI.receiveMessage(vaultMsg)
        }
        await #expect(throws: TubesSpikeError.unknownTube("ops-tube")) {
            _ = try await rig.aliceAI.receiveMessage(opsMsg)
        }

        // Bob-AI reads ops-tube ONLY, cryptographically fails on human-vault & dev-tube.
        await #expect(throws: TubesSpikeError.unknownTube("human-vault")) {
            _ = try await rig.bobAI.receiveMessage(vaultMsg)
        }
        await #expect(throws: TubesSpikeError.unknownTube("dev-tube")) {
            _ = try await rig.bobAI.receiveMessage(devHumanMsg)
        }
    }

    @Test
    func revokingAI_rotatesEpochViaMLKEM_andLocksOutFutureMessages() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys

        let req = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-revoke-1",
            workspaceID: "ws-eldr-core",
            tubeID: "dev-tube",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_003_600,
            certEpoch: 1
        )
        let cert = try await rig.alice.cosignAIRequest(req)
        let epoch1 = try await rig.alice.createOrRotateTube(
            tubeID: "dev-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(aliceAIKeys, cert)]
        )
        try await rig.bob.applyDistribution(epoch1)
        try await rig.aliceAI.applyDistribution(epoch1)

        let msg1 = try await rig.alice.sendMessage(text: "Epoch 1 active", inTube: "dev-tube")
        #expect(try await rig.aliceAI.receiveMessage(msg1).payload.text == "Epoch 1 active")

        // Alice revokes Alice-AI and rotates dev-tube to epoch 2 (humans only).
        let epoch2 = try await rig.alice.createOrRotateTube(
            tubeID: "dev-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [],
            revokingCertIDs: ["cert-revoke-1"]
        )
        try await rig.bob.applyDistribution(epoch2)
        await #expect(throws: TubesSpikeError.self) {
            try await rig.aliceAI.applyDistribution(epoch2)
        }
        // Exclusion wiped stale epoch key on AI endpoint too.
        #expect(await rig.aliceAI.hasTubeKey("dev-tube") == false)

        let msg2 = try await rig.bob.sendMessage(text: "Epoch 2 secret", inTube: "dev-tube")
        #expect(try await rig.alice.receiveMessage(msg2).payload.text == "Epoch 2 secret")
        await #expect(throws: TubesSpikeError.unknownTube("dev-tube")) {
            _ = try await rig.aliceAI.receiveMessage(msg2)
        }

        // Replay of epoch 1 containing the now-revoked cert fails fail-closed (.certRevoked).
        await #expect(throws: TubesSpikeError.certRevoked) {
            try await rig.bob.applyDistribution(epoch1)
        }

        // Clean epoch 2 -> epoch 3, then replay epoch 2: fails with .unknownEpoch(2).
        let epoch3 = try await rig.alice.createOrRotateTube(
            tubeID: "dev-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: []
        )
        try await rig.bob.applyDistribution(epoch3)
        await #expect(throws: TubesSpikeError.unknownEpoch(2)) {
            try await rig.bob.applyDistribution(epoch2)
        }
    }

    @Test
    func emergencyAnyHumanRevocation_whileSponsoringHumanIsOffline_locksOutRogueAI() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys

        // Alice sponsors Alice-AI for a 1-hour window in dev-tube, then goes completely offline.
        let req = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-offline-sponsor",
            workspaceID: "ws-eldr-core",
            tubeID: "dev-tube",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_003_600,
            certEpoch: 1
        )
        let cert = try await rig.alice.cosignAIRequest(req)
        let epoch1 = try await rig.alice.createOrRotateTube(
            tubeID: "dev-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(aliceAIKeys, cert)]
        )
        try await rig.bob.applyDistribution(epoch1)
        try await rig.aliceAI.applyDistribution(epoch1)

        // Alice is now offline. Bob spots Alice-AI misbehaving and performs an emergency rotation
        // excluding Alice-AI without needing Alice online.
        let epoch2 = try await rig.bob.createOrRotateTube(
            tubeID: "dev-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [],
            revokingCertIDs: ["cert-offline-sponsor"]
        )
        await #expect(throws: TubesSpikeError.self) {
            try await rig.aliceAI.applyDistribution(epoch2)
        }
        #expect(await rig.aliceAI.hasTubeKey("dev-tube") == false)

        // Bob's post-revocation message is unreadable to Alice-AI, and Alice catches up when back online.
        let bobSecret = try await rig.bob.sendMessage(text: "Cut Alice-AI while Alice offline", inTube: "dev-tube")
        await #expect(throws: TubesSpikeError.unknownTube("dev-tube")) {
            _ = try await rig.aliceAI.receiveMessage(bobSecret)
        }
        try await rig.alice.applyDistribution(epoch2)
        #expect(try await rig.alice.receiveMessage(bobSecret).payload.text == "Cut Alice-AI while Alice offline")
    }

    @Test
    func forwardSecrecy_capturedAIStateAtMessage10_cannotDecryptMessages0To9() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys

        let req = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-fs-1",
            workspaceID: "ws-eldr-core",
            tubeID: "fs-tube",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_003_600,
            certEpoch: 1
        )
        let cert = try await rig.alice.cosignAIRequest(req)
        let dist = try await rig.alice.createOrRotateTube(
            tubeID: "fs-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(aliceAIKeys, cert)]
        )
        try await rig.bob.applyDistribution(dist)
        try await rig.aliceAI.applyDistribution(dist)

        var envelopes: [TubeCipherEnvelope] = []
        for i in 0..<12 {
            let env = try await rig.alice.sendMessage(text: "msg-\(i)", inTube: "fs-tube")
            envelopes.append(env)
        }
        for i in 0..<10 {
            _ = try await rig.aliceAI.receiveMessage(envelopes[i])
        }

        // Attacker dumps Alice-AI's memory after message 9 (at chain position 10).
        let captured = try #require(await rig.aliceAI.snapshotForAdversarialTest(tubeID: "fs-tube"))
        #expect(captured.skippedKeysCount == 0)

        // Messages 0..9 cannot be decrypted from the captured snapshot!
        for i in 0..<10 {
            #expect(throws: TubesSpikeError.duplicateOrReplayedMessage) {
                _ = try TubeEndpoint.attemptDecryptWithCapturedSnapshot(envelopes[i], snapshot: captured)
            }
        }
        // Messages 10..11 forward from the snapshot still decrypt (sanity check that snapshot is real).
        #expect(try TubeEndpoint.attemptDecryptWithCapturedSnapshot(envelopes[10], snapshot: captured).text == "msg-10")
    }

    @Test
    func outOfOrderMessages_andMessageDriven50Rekey_andHumanOmittingCheck() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys

        // Omitting Bob from a workspace tube fails closed.
        let aliceOnly = [await rig.alice.publicKeys]
        await #expect(throws: TubesSpikeError.humanOmittedFromWorkspaceTube) {
            _ = try await rig.alice.createOrRotateTube(
                tubeID: "secret-split",
                tubeKind: .humanVault,
                humanRecipients: aliceOnly,
                aiAdmissions: []
            )
        }

        // Attempting to put AI inside humanVault fails closed.
        let req = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-ooo",
            workspaceID: "ws-eldr-core",
            tubeID: "human-vault",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_010_000,
            certEpoch: 1
        )
        let vaultCert = try await rig.alice.cosignAIRequest(req)
        await #expect(throws: TubesSpikeError.aiNotAllowedInHumanVault) {
            _ = try await rig.alice.createOrRotateTube(
                tubeID: "human-vault",
                tubeKind: .humanVault,
                humanRecipients: rig.humanPubs,
                aiAdmissions: [(aliceAIKeys, vaultCert)]
            )
        }

        // Out-of-order + single-use skipped key deletion + 50-message PQ rekey signal.
        let reqCollab = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-collab-50",
            workspaceID: "ws-eldr-core",
            tubeID: "burst-tube",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_010_000,
            certEpoch: 1
        )
        let certCollab = try await rig.alice.cosignAIRequest(reqCollab)
        let dist = try await rig.alice.createOrRotateTube(
            tubeID: "burst-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(aliceAIKeys, certCollab)]
        )
        try await rig.bob.applyDistribution(dist)
        try await rig.aliceAI.applyDistribution(dist)

        let m0 = try await rig.alice.sendMessage(text: "zero", inTube: "burst-tube")
        let m1 = try await rig.alice.sendMessage(text: "one", inTube: "burst-tube")
        let m2 = try await rig.alice.sendMessage(text: "two", inTube: "burst-tube")
        let m3 = try await rig.alice.sendMessage(text: "three", inTube: "burst-tube")

        // Deliver out of order: 3, 1, 0, 2.
        #expect(try await rig.bob.receiveMessage(m3).payload.text == "three")
        #expect(try await rig.bob.receiveMessage(m1).payload.text == "one")
        #expect(try await rig.bob.receiveMessage(m0).payload.text == "zero")
        #expect(try await rig.bob.receiveMessage(m2).payload.text == "two")

        // Replay of m1 is rejected because skipped key was deleted on single use.
        await #expect(throws: TubesSpikeError.duplicateOrReplayedMessage) {
            _ = try await rig.bob.receiveMessage(m1)
        }

        // Send 46 more messages to hit PQ_REKEY_INTERVAL = 50 (message-driven, zero timers!).
        for i in 4..<50 {
            let env = try await rig.alice.sendMessage(text: "m-\(i)", inTube: "burst-tube")
            _ = try await rig.bob.receiveMessage(env)
        }
        #expect(await rig.alice.needsMessageDrivenRekey(for: "burst-tube") == true)
        #expect(await rig.bob.needsMessageDrivenRekey(for: "burst-tube") == true)

        // Advancing clock arbitrarily does NOT alter key schedule or break human decryption.
        rig.clock.advance(by: 60 * 60 * 24 * 5)
        let m50 = try await rig.alice.sendMessage(text: "after-clock-jump", inTube: "burst-tube")
        #expect(try await rig.bob.receiveMessage(m50).payload.text == "after-clock-jump")
    }

    @Test
    func humanVault_cannotBeDowngradedToCollaborative_andUnlistedWrappedKeyRejected() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys

        let vaultDist = try await rig.alice.createOrRotateTube(
            tubeID: "human-vault",
            tubeKind: .humanVault,
            humanRecipients: rig.humanPubs,
            aiAdmissions: []
        )
        try await rig.bob.applyDistribution(vaultDist)

        // Attack 1: attempt to downgrade existing `human-vault` tubeID to .collaborative.
        let req = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-downgrade",
            workspaceID: "ws-eldr-core",
            tubeID: "human-vault",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_003_600,
            certEpoch: 1
        )
        let cert = try await rig.alice.cosignAIRequest(req)
        await #expect(throws: TubesSpikeError.aiNotAllowedInHumanVault) {
            _ = try await rig.alice.createOrRotateTube(
                tubeID: "human-vault",
                tubeKind: .collaborative,
                humanRecipients: rig.humanPubs,
                aiAdmissions: [(aliceAIKeys, cert)]
            )
        }

        // Attack 2: distributor constructs a .humanVault distribution with an extra unlisted AI wrap.
        let spoofWrap = WrappedEpochKey(
            recipientIdentityPub: aliceAIKeys.identityPub,
            ephemeralDHPub: Data(repeating: 0x01, count: 32),
            kemCiphertext: Data(repeating: 0x02, count: 1088),
            nonce: Data(repeating: 0x03, count: 12),
            ciphertextAndTag: Data(repeating: 0x04, count: 48)
        )
        let badDist = TubeEpochDistribution(
            workspaceID: "ws-eldr-core",
            tubeID: "human-vault-2",
            tubeKind: .humanVault,
            epoch: 1,
            distributorIdentityPub: vaultDist.distributorIdentityPub,
            members: vaultDist.members,
            wrappedKeys: vaultDist.wrappedKeys + [spoofWrap],
            revokedCertIDs: [],
            distributorSignature: vaultDist.distributorSignature
        )
        // Even if signed by Alice, Bob rejects unlisted wrappedKeys mismatch.
        let bobFakeSigned = TubeEpochDistribution(
            workspaceID: badDist.workspaceID,
            tubeID: badDist.tubeID,
            tubeKind: badDist.tubeKind,
            epoch: badDist.epoch,
            distributorIdentityPub: badDist.distributorIdentityPub,
            members: badDist.members,
            wrappedKeys: badDist.wrappedKeys,
            revokedCertIDs: badDist.revokedCertIDs,
            distributorSignature: try PQRCIdentity(randomSource: SeededRandomSource(seed: 101)).sign(
                TubeEpochDistribution.preimage(
                    workspaceID: badDist.workspaceID,
                    tubeID: badDist.tubeID,
                    tubeKind: badDist.tubeKind,
                    epoch: badDist.epoch,
                    distributorIdentityPub: badDist.distributorIdentityPub,
                    members: badDist.members,
                    wrappedKeys: badDist.wrappedKeys,
                    revokedCertIDs: badDist.revokedCertIDs
                )
            )
        )
        await #expect(throws: TubesSpikeError.malformedInput("wrappedKeys do not match exact admitted members")) {
            try await rig.bob.applyDistribution(bobFakeSigned)
        }
    }

    @Test
    func benchmark_epochWrapAnd100Messages() async throws {
        let rig = try await Rig.make()
        let aliceAIKeys = await rig.aliceAI.publicKeys
        let req = try await rig.aliceAI.requestCosignedAccess(
            certID: "cert-bench",
            workspaceID: "ws-eldr-core",
            tubeID: "bench-tube",
            humanIdentityPub: rig.alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_010_000,
            certEpoch: 1
        )
        let cert = try await rig.alice.cosignAIRequest(req)

        let t0 = ContinuousClock.now
        let dist = try await rig.alice.createOrRotateTube(
            tubeID: "bench-tube",
            tubeKind: .collaborative,
            humanRecipients: rig.humanPubs,
            aiAdmissions: [(aliceAIKeys, cert)]
        )
        try await rig.bob.applyDistribution(dist)
        try await rig.aliceAI.applyDistribution(dist)
        let tWrap = t0.duration(to: .now)

        let tMsg0 = ContinuousClock.now
        for i in 0..<100 {
            let env = try await rig.alice.sendMessage(text: "bench-\(i)", inTube: "bench-tube")
            _ = try await rig.bob.receiveMessage(env)
            _ = try await rig.aliceAI.receiveMessage(env)
        }
        let tMsgs = tMsg0.duration(to: .now)
        let distBytes = try WireJSON.encoder().encode(dist).count
        print("[BENCH Spike001] 3-member ML-KEM-768+X25519 epoch wrap+unwrap=\(tWrap), distBytes=\(distBytes), 100 msgs(enc+2xdec)=\(tMsgs)")
        #expect(distBytes > 0)
    }
}
