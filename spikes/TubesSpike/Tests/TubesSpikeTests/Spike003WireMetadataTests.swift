// SPDX-License-Identifier: Apache-2.0
import Foundation
import PQRCCore
import PQRCNostr
import Testing
@testable import TubesSpike

@Suite("Spike 003: Relay Wire Metadata & Burst-Count Leakage")
struct Spike003WireMetadataTests {
    @Test
    func giftWrapEnvelope_leaksZeroTubeOrAIMetadata_andPreservesPaddingBuckets() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let rA = SeededRandomSource(seed: 7001)
        let rB = SeededRandomSource(seed: 7002)
        let rAI = SeededRandomSource(seed: 7003)

        let aliceNostr = try NostrKeypair(randomSource: rA)
        let bobNostr = try NostrKeypair(randomSource: rB)
        let aliceID = try PQRCIdentity(randomSource: rA)
        let bobID = try PQRCIdentity(randomSource: rB)
        let aliceAIID = try PQRCIdentity(randomSource: rAI)

        let alice = try TubeEndpoint(participantType: .human, identity: aliceID, clock: clock, randomSource: rA, nonceSource: rA)
        let bob = try TubeEndpoint(participantType: .human, identity: bobID, clock: clock, randomSource: rB, nonceSource: rB)
        let aliceAI = try TubeEndpoint(participantType: .agent, identity: aliceAIID, clock: clock, randomSource: rAI, nonceSource: rAI)

        let manifest = try WorkspaceManifest.create(
            workspaceID: "ws-secret-codename",
            creator: aliceID,
            humans: [aliceID.publicKeyData, bobID.publicKeyData]
        )
        for ep in [alice, bob, aliceAI] { try await ep.enrollWorkspace(manifest) }

        let humanPubs = [await alice.publicKeys, await bob.publicKeys]
        let aiKeys = await aliceAI.publicKeys
        let vaultDist = try await alice.createOrRotateTube(
            tubeID: "human-vault", tubeKind: .humanVault,
            humanRecipients: humanPubs, aiAdmissions: []
        )
        try await bob.applyDistribution(vaultDist)

        let req = try await aliceAI.requestCosignedAccess(
            certID: "cert-meta-1", workspaceID: "ws-secret-codename", tubeID: "dev-tube",
            humanIdentityPub: alice.identityPublicKey,
            notBefore: 1_800_000_000, activeUntil: 1_800_003_600, certEpoch: 1
        )
        let cert = try await alice.cosignAIRequest(req)
        let devDist = try await alice.createOrRotateTube(
            tubeID: "dev-tube", tubeKind: .collaborative,
            humanRecipients: humanPubs, aiAdmissions: [(aiKeys, cert)]
        )
        try await bob.applyDistribution(devDist)
        try await aliceAI.applyDistribution(devDist)

        // Compare short ("hi") vs 140-byte message inside the 256-byte bucket:
        // padding must keep ciphertext length identical.
        let shortEnv = try await alice.sendMessage(text: "hi", inTube: "human-vault", messageID: "id-1")
        let medEnv = try await alice.sendMessage(
            text: String(repeating: "x", count: 140), inTube: "human-vault", messageID: "id-2"
        )
        #expect(shortEnv.ciphertext.count == 276) // 4 + 256 + 16 GCM tag
        #expect(medEnv.ciphertext.count == 276)

        // Ship human-vault (human), dev-tube (human), and dev-tube (AI) over GiftWrap + LocalRelaySimulator.
        let relay = LocalRelaySimulator()
        let devEnv = try await alice.sendMessage(text: "dev check", inTube: "dev-tube", messageID: "id-3")
        let aiDevEnv = try await aliceAI.sendMessage(text: "ai reply", inTube: "dev-tube", messageID: "id-4")

        let tVault = try await TubeRelayHarness.publishTubeMessage(
            envelope: shortEnv,
            strategy: .humanOnlyRelayPlusTetherForward,
            senderNostr: aliceNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [],
            relay: relay, randomSource: rA, nonceSource: rA
        )
        let tDev = try await TubeRelayHarness.publishTubeMessage(
            envelope: devEnv,
            strategy: .humanOnlyRelayPlusTetherForward,
            senderNostr: aliceNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [],
            relay: relay, randomSource: rA, nonceSource: rA
        )
        let tAIDev = try await TubeRelayHarness.publishTubeMessage(
            envelope: aiDevEnv,
            strategy: .humanOnlyRelayPlusTetherForward,
            senderNostr: aliceNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [],
            relay: relay, randomSource: rA, nonceSource: rA
        )
        print("[BENCH Spike003] Wire bytes per kind-1059 wrap: human-vault=\(tVault.wrapEventSizes[0]), dev-human=\(tDev.wrapEventSizes[0]), dev-ai(certHash)=\(tAIDev.wrapEventSizes[0])")
        // Padding the serialized TubeCipherEnvelope equalizes human-vault vs dev-tube human wraps byte-for-byte.
        // Note: the remaining 4-byte delta (4041 vs 4037) on AI wraps comes from RumorContent.sender_role
        // ("identity" 8B vs "agent" 5B) outside the inner ciphertext when SealCipher doesn't pad the seal JSON.
        #expect(tVault.wrapEventSizes[0] == tDev.wrapEventSizes[0])

        #expect(tVault.leakedAnyTubeMetadataInTags == false)
        #expect(tDev.leakedAnyTubeMetadataInTags == false)
        #expect(tAIDev.leakedAnyTubeMetadataInTags == false)
        #expect(tVault.cleartextTagNames == Set(["p", "expiration"]))
        #expect(tDev.cleartextTagNames == Set(["p", "expiration"]))
        #expect(tAIDev.cleartextTagNames == Set(["p", "expiration"]))

        // Canary scan across EVERY stored event on the relay: zero plaintext, zero tube/cert/role strings!
        let stored = await relay.storedEvents()
        #expect(stored.count == 6)
        for ev in stored {
            let wire = String(decoding: try WireJSON.encoder().encode(ev), as: UTF8.self)
            #expect(!wire.contains("human-vault"))
            #expect(!wire.contains("dev-tube"))
            #expect(!wire.contains("ws-secret-codename"))
            #expect(!wire.contains("cert-meta-1"))
            #expect(!wire.contains("dev check"))
            #expect(!wire.contains("ai reply"))
            #expect(!wire.contains("agent"))
            #expect(!wire.contains("human"))
        }

        // Bob unwraps from relay and decrypts BOTH tubes (human + AI authored).
        let bobConn = await relay.connect()
        try await bobConn.authenticate(keypair: bobNostr, randomSource: rB)
        var bobReceived: [DecryptedTubeMessage] = []
        let stream = await bobConn.subscribe([NostrFilter(kinds: [PQRCConstants.giftWrapEventKind], pTags: [bobNostr.publicKeyHex])])
        var seen = 0
        for try await ev in stream {
            let (tubeEnv, senderPub) = try TubeWireCodec.unwrapFromRelay(ev, recipientNostr: bobNostr)
            #expect(senderPub == aliceNostr.publicKeyHex)
            let msg = try await bob.receiveMessage(tubeEnv)
            bobReceived.append(msg)
            seen += 1
            if seen == 3 { break }
        }
        #expect(bobReceived.map(\.payload.text) == ["hi", "dev check", "ai reply"])
    }

    @Test
    func burstCountLeak_directRelayFanOut_vs_humanOnlyTetheredForwarding() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let rA = SeededRandomSource(seed: 8001)
        let rB = SeededRandomSource(seed: 8002)
        let rAI1 = SeededRandomSource(seed: 8003)
        let rAI2 = SeededRandomSource(seed: 8004)

        let aliceNostr = try NostrKeypair(randomSource: rA)
        let bobNostr = try NostrKeypair(randomSource: rB)
        let ai1Nostr = try NostrKeypair(randomSource: rAI1)
        let ai2Nostr = try NostrKeypair(randomSource: rAI2)

        let aliceID = try PQRCIdentity(randomSource: rA)
        let bobID = try PQRCIdentity(randomSource: rB)
        let ai1ID = try PQRCIdentity(randomSource: rAI1)
        let ai2ID = try PQRCIdentity(randomSource: rAI2)

        let alice = try TubeEndpoint(participantType: .human, identity: aliceID, clock: clock, randomSource: rA, nonceSource: rA)
        let bob = try TubeEndpoint(participantType: .human, identity: bobID, clock: clock, randomSource: rB, nonceSource: rB)
        let ai1 = try TubeEndpoint(participantType: .agent, identity: ai1ID, clock: clock, randomSource: rAI1, nonceSource: rAI1)
        let ai2 = try TubeEndpoint(participantType: .agent, identity: ai2ID, clock: clock, randomSource: rAI2, nonceSource: rAI2)

        let manifest = try WorkspaceManifest.create(
            workspaceID: "ws-burst", creator: aliceID, humans: [aliceID.publicKeyData, bobID.publicKeyData]
        )
        for ep in [alice, bob, ai1, ai2] { try await ep.enrollWorkspace(manifest) }
        let humanPubs = [await alice.publicKeys, await bob.publicKeys]
        let ai1Keys = await ai1.publicKeys
        let ai2Keys = await ai2.publicKeys

        let vDist = try await alice.createOrRotateTube(
            tubeID: "human-vault", tubeKind: .humanVault, humanRecipients: humanPubs, aiAdmissions: []
        )
        try await bob.applyDistribution(vDist)

        let c1 = try await alice.cosignAIRequest(try await ai1.requestCosignedAccess(
            certID: "c1", workspaceID: "ws-burst", tubeID: "dev-tube",
            humanIdentityPub: alice.identityPublicKey,
            notBefore: 1_800_000_000, activeUntil: 1_800_003_600, certEpoch: 1
        ))
        let c2 = try await bob.cosignAIRequest(try await ai2.requestCosignedAccess(
            certID: "c2", workspaceID: "ws-burst", tubeID: "dev-tube",
            humanIdentityPub: bob.identityPublicKey,
            notBefore: 1_800_000_000, activeUntil: 1_800_003_600, certEpoch: 1
        ))
        let dDist = try await alice.createOrRotateTube(
            tubeID: "dev-tube", tubeKind: .collaborative,
            humanRecipients: humanPubs, aiAdmissions: [(ai1Keys, c1), (ai2Keys, c2)]
        )
        try await bob.applyDistribution(dDist)
        try await ai1.applyDistribution(dDist)
        try await ai2.applyDistribution(dDist)

        // Strategy A: direct relay fan-out leaks exact AI count via burst wrap count (2 vs 4).
        let relayA = LocalRelaySimulator()
        var countsA: [String: [Int]] = [:]
        for i in 0..<5 {
            let vEnv = try await alice.sendMessage(text: "vault-\(i)", inTube: "human-vault")
            let dEnv = try await alice.sendMessage(text: "dev-\(i)", inTube: "dev-tube")
            let tV = try await TubeRelayHarness.publishTubeMessage(
                envelope: vEnv, strategy: .directRelayFanOut, senderNostr: aliceNostr,
                humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
                admittedAINostrPubkeys: [], relay: relayA, randomSource: rA, nonceSource: rA
            )
            let tD = try await TubeRelayHarness.publishTubeMessage(
                envelope: dEnv, strategy: .directRelayFanOut, senderNostr: aliceNostr,
                humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
                admittedAINostrPubkeys: [ai1Nostr.publicKeyHex, ai2Nostr.publicKeyHex],
                relay: relayA, randomSource: rA, nonceSource: rA
            )
            countsA["human-vault", default: []].append(tV.relayWrapCount)
            countsA["dev-tube", default: []].append(tD.relayWrapCount)
        }
        #expect(countsA["human-vault"] == [2, 2, 2, 2, 2])
        #expect(countsA["dev-tube"] == [4, 4, 4, 4, 4])

        // Strategy B: human-only relay fan-out + local tethered forward hides AI participation completely (2 vs 2).
        let relayB = LocalRelaySimulator()
        var countsB: [String: [Int]] = [:]
        for i in 0..<5 {
            let vEnv = try await alice.sendMessage(text: "vault-b-\(i)", inTube: "human-vault")
            let dEnv = try await alice.sendMessage(text: "dev-b-\(i)", inTube: "dev-tube")
            let tV = try await TubeRelayHarness.publishTubeMessage(
                envelope: vEnv, strategy: .humanOnlyRelayPlusTetherForward, senderNostr: aliceNostr,
                humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
                admittedAINostrPubkeys: [], relay: relayB, randomSource: rA, nonceSource: rA
            )
            let tD = try await TubeRelayHarness.publishTubeMessage(
                envelope: dEnv, strategy: .humanOnlyRelayPlusTetherForward, senderNostr: aliceNostr,
                humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
                admittedAINostrPubkeys: [ai1Nostr.publicKeyHex, ai2Nostr.publicKeyHex],
                relay: relayB, randomSource: rA, nonceSource: rA
            )
            countsB["human-vault", default: []].append(tV.relayWrapCount)
            countsB["dev-tube", default: []].append(tD.relayWrapCount)
            // Bob's client forwards ONLY dev-tube to Bob's tethered AI (ai2).
            #expect(try await ai2.receiveMessage(dEnv).payload.text == "dev-b-\(i)")
            await #expect(throws: TubesSpikeError.unknownTube("human-vault")) {
                _ = try await ai2.receiveMessage(vEnv)
            }
        }
        #expect(countsB["human-vault"] == [2, 2, 2, 2, 2])
        #expect(countsB["dev-tube"] == [2, 2, 2, 2, 2])
        print("[BENCH Spike003] Strategy A wrap counts: vault=\(countsA["human-vault"]!), dev=\(countsA["dev-tube"]!) | Strategy B wrap counts: vault=\(countsB["human-vault"]!), dev=\(countsB["dev-tube"]!)")
    }
}
