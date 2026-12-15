// SPDX-License-Identifier: Apache-2.0
import Foundation
import PQRCCore
import PQRCNostr
import Testing
@testable import TubesSpike

@Suite("Spike 004: Scientific Scaling & Cover-Traffic Benchmarks")
struct Spike004ScientificBenchmarksTests {
    @Test
    func scalingSweep_epochDistributionSizeAndLatency_acrossParticipantCounts() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let memberCounts = [2, 3, 5, 10, 15, 25]

        var rows: [String] = []
        for total in memberCounts {
            // Split roughly half humans, half cosigned AIs (at least 1 human).
            let humanCount = max(1, (total + 1) / 2)
            let aiCount = total - humanCount

            var humans: [TubeEndpoint] = []
            var humanIDs: [PQRCIdentity] = []
            for i in 0..<humanCount {
                let rng = SeededRandomSource(seed: UInt64(10_000 + total * 100 + i))
                let id = try PQRCIdentity(randomSource: rng)
                humanIDs.append(id)
                humans.append(
                    try TubeEndpoint(
                        participantType: .human, identity: id, clock: clock,
                        randomSource: rng, nonceSource: rng
                    )
                )
            }

            var ais: [TubeEndpoint] = []
            for j in 0..<aiCount {
                let rng = SeededRandomSource(seed: UInt64(20_000 + total * 100 + j))
                let id = try PQRCIdentity(randomSource: rng)
                ais.append(
                    try TubeEndpoint(
                        participantType: .agent, identity: id, clock: clock,
                        randomSource: rng, nonceSource: rng
                    )
                )
            }

            let manifest = try WorkspaceManifest.create(
                workspaceID: "ws-scale-\(total)",
                creator: humanIDs[0],
                humans: humanIDs.map(\.publicKeyData)
            )
            for ep in humans + ais {
                try await ep.enrollWorkspace(manifest)
            }

            var humanPubs: [TubeEndpointPublicKeys] = []
            for h in humans {
                humanPubs.append(await h.publicKeys)
            }

            var aiAdmissions: [(keys: TubeEndpointPublicKeys, cert: CosignedKeyCert)] = []
            for (idx, ai) in ais.enumerated() {
                let owner = humans[idx % humans.count]
                let req = try await ai.requestCosignedAccess(
                    certID: "scale-cert-\(total)-\(idx)",
                    workspaceID: "ws-scale-\(total)",
                    tubeID: "scale-tube",
                    humanIdentityPub: owner.identityPublicKey,
                    notBefore: 1_800_000_000,
                    activeUntil: 1_800_003_600,
                    certEpoch: 1
                )
                let cert = try await owner.cosignAIRequest(req)
                aiAdmissions.append((await ai.publicKeys, cert))
            }

            let tWrap0 = ContinuousClock.now
            let dist = try await humans[0].createOrRotateTube(
                tubeID: "scale-tube",
                tubeKind: .collaborative,
                humanRecipients: humanPubs,
                aiAdmissions: aiAdmissions
            )
            let wrapDur = tWrap0.duration(to: .now)

            let tUnwrap0 = ContinuousClock.now
            if humans.count > 1 {
                try await humans[1].applyDistribution(dist)
            } else if let firstAI = ais.first {
                try await firstAI.applyDistribution(dist)
            }
            let singleUnwrapDur = tUnwrap0.duration(to: .now)

            let distJSON = try WireJSON.encoder().encode(dist)
            let chunkNeeded = distJSON.count > PQRCConstants.inlineSizeLimit
            rows.append(
                "N=\(total) (H=\(humanCount),AI=\(aiCount)): wrap=\(wrapDur), oneUnwrap=\(singleUnwrapDur), distBytes=\(distJSON.count), exceeds64KiB=\(chunkNeeded)"
            )
            #expect(dist.wrappedKeys.count == total)
        }
        print("[BENCH Spike004 Scaling]\n  " + rows.joined(separator: "\n  "))
    }

    @Test
    func strategyC_coverPaddedDirectFanOut_hidesTubeChoice_onPublicRelay() async throws {
        let clock = FixedClock(now: 1_800_000_000)
        let rA = SeededRandomSource(seed: 55_001)
        let rB = SeededRandomSource(seed: 55_002)
        let rAI1 = SeededRandomSource(seed: 55_003)
        let rAI2 = SeededRandomSource(seed: 55_004)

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
            workspaceID: "ws-cover", creator: aliceID, humans: [aliceID.publicKeyData, bobID.publicKeyData]
        )
        for ep in [alice, bob, ai1, ai2] { try await ep.enrollWorkspace(manifest) }
        let humanPubs = [await alice.publicKeys, await bob.publicKeys]

        let vDist = try await alice.createOrRotateTube(
            tubeID: "human-vault", tubeKind: .humanVault, humanRecipients: humanPubs, aiAdmissions: []
        )
        try await bob.applyDistribution(vDist)

        let c1 = try await alice.cosignAIRequest(try await ai1.requestCosignedAccess(
            certID: "cov-1", workspaceID: "ws-cover", tubeID: "dev-tube",
            humanIdentityPub: alice.identityPublicKey,
            notBefore: 1_800_000_000, activeUntil: 1_800_003_600, certEpoch: 1
        ))
        let dDist = try await alice.createOrRotateTube(
            tubeID: "dev-tube", tubeKind: .collaborative,
            humanRecipients: humanPubs, aiAdmissions: [(await ai1.publicKeys, c1)]
        )
        try await bob.applyDistribution(dDist)
        try await ai1.applyDistribution(dDist)

        // Strategy C with all mitigations enabled (`padOuterSeal: true` + EphemeralKeyManager `kind: 10422`):
        // 1. Offline-human async work: Alice approves ai1 and goes offline; Bob messages dev-tube & human-vault.
        // 2. Rotating `kind: 10422` receiving p-tags hide static AI & human pubkeys on public relays.
        // 3. `padOuterSeal: true` eliminates the 4-byte `sender_role` delta so EVERY wrap is identical to the byte!
        let aliceEphemeral = EphemeralKeyManager(identity: aliceID, randomSource: rA)
        let bobEphemeral = EphemeralKeyManager(identity: bobID, randomSource: rB)
        let ai1Ephemeral = EphemeralKeyManager(identity: ai1ID, randomSource: rAI1)
        let ai2Ephemeral = EphemeralKeyManager(identity: ai2ID, randomSource: rAI2)

        let pTagsEpoch1: [String: String] = [
            aliceNostr.publicKeyHex: try await aliceEphemeral.currentPTag(for: aliceID.publicKeyData.hexString),
            bobNostr.publicKeyHex: try await bobEphemeral.currentPTag(for: bobID.publicKeyData.hexString),
            ai1Nostr.publicKeyHex: try await ai1Ephemeral.currentPTag(for: ai1ID.publicKeyData.hexString),
            ai2Nostr.publicKeyHex: try await ai2Ephemeral.currentPTag(for: ai2ID.publicKeyData.hexString),
        ]
        // Confirm ephemeral p-tags are NOT long-term Nostr pubkeys.
        #expect(!pTagsEpoch1.values.contains(ai1Nostr.publicKeyHex))
        #expect(!pTagsEpoch1.values.contains(ai2Nostr.publicKeyHex))

        // Public relay (anchorGating: false) serving kind: 1059 by rotating kind: 10422 p-tag.
        let relay = LocalRelaySimulator(anchorGating: false)
        let vEnv = try await bob.sendMessage(text: "secret vault while alice offline", inTube: "human-vault")
        let dEnv = try await bob.sendMessage(text: "dev task while alice offline", inTube: "dev-tube")

        let allAIs = [ai1Nostr.publicKeyHex, ai2Nostr.publicKeyHex]
        let tVault = try await TubeRelayHarness.publishWithCoverFanOut(
            envelope: vEnv, senderNostr: bobNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [],
            allWorkspaceAINostrPubkeys: allAIs,
            receivingPTagsByIdentity: pTagsEpoch1,
            padOuterSeal: true,
            relay: relay, randomSource: rB, nonceSource: rB
        )
        let tDev = try await TubeRelayHarness.publishWithCoverFanOut(
            envelope: dEnv, senderNostr: bobNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [ai1Nostr.publicKeyHex],
            allWorkspaceAINostrPubkeys: allAIs,
            receivingPTagsByIdentity: pTagsEpoch1,
            padOuterSeal: true,
            relay: relay, randomSource: rB, nonceSource: rB
        )

        // Relay observes constant 4 wraps and exact identical byte size across human_vault, dev-human, and chaff!
        #expect(tVault.relayWrapCount == 4)
        #expect(tDev.relayWrapCount == 4)
        #expect(Set(tVault.wrapEventSizes).count == 1)
        #expect(tVault.wrapEventSizes == tDev.wrapEventSizes)

        // Alice-AI works asynchronously while Alice is completely offline: fetches via its rotating 10422 p-tag,
        // discards human_vault chaff, decrypts dev-tube, and posts an AI reply back to dev-tube!
        let ai1Accepted = await ai1Ephemeral.allAcceptedPTags()
        let ai1Conn = await relay.connect()
        let ai1Stream = await ai1Conn.subscribe([NostrFilter(kinds: [PQRCConstants.giftWrapEventKind], pTags: Array(ai1Accepted))])
        var ai1DevMessages: [DecryptedTubeMessage] = []
        var ai1EventsSeen = 0
        for try await ev in ai1Stream {
            if let (tubeEnv, _) = try? TubeWireCodec.unwrapFromRelay(
                ev, recipientNostr: ai1Nostr, acceptsReceivingPTag: { ai1Accepted.contains($0) }
            ) {
                ai1DevMessages.append(try await ai1.receiveMessage(tubeEnv))
            }
            ai1EventsSeen += 1
            if ai1EventsSeen == 2 { break }
        }
        #expect(ai1DevMessages.map(\.payload.text) == ["dev task while alice offline"])

        // Rotate AI1's kind: 10422 ephemeral p-tag before Alice-AI replies (or for next turn).
        let ai1NextBundle = try await ai1Ephemeral.rotate(for: ai1ID.publicKeyData.hexString)
        #expect(ai1NextBundle.pTag != pTagsEpoch1[ai1Nostr.publicKeyHex])

        // Alice-AI replies to dev-tube via Strategy C with padOuterSeal: true.
        // Note: AI wrap matches EXACT SAME byte size as human_vault & dev-human (0-byte delta!).
        let aiReplyEnv = try await ai1.sendMessage(text: "async patch ready while Alice offline", inTube: "dev-tube")
        let tAIReply = try await TubeRelayHarness.publishWithCoverFanOut(
            envelope: aiReplyEnv, senderNostr: ai1Nostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [ai1Nostr.publicKeyHex],
            allWorkspaceAINostrPubkeys: allAIs,
            receivingPTagsByIdentity: pTagsEpoch1,
            padOuterSeal: true,
            relay: relay, randomSource: rAI1, nonceSource: rAI1
        )
        #expect(tAIReply.wrapEventSizes == tVault.wrapEventSizes)

        // When Alice reconnects later, she pulls all 3 messages (vault + dev + async AI reply) seamlessly.
        let aliceAccepted = await aliceEphemeral.allAcceptedPTags()
        let aliceConn = await relay.connect()
        let aliceStream = await aliceConn.subscribe([NostrFilter(kinds: [PQRCConstants.giftWrapEventKind], pTags: Array(aliceAccepted))])
        var aliceRead: [String] = []
        for try await ev in aliceStream {
            let (tubeEnv, _) = try TubeWireCodec.unwrapFromRelay(
                ev, recipientNostr: aliceNostr, acceptsReceivingPTag: { aliceAccepted.contains($0) }
            )
            aliceRead.append(try await alice.receiveMessage(tubeEnv).payload.text)
            if aliceRead.count == 3 { break }
        }
        #expect(aliceRead == [
            "secret vault while alice offline",
            "dev task while alice offline",
            "async patch ready while Alice offline",
        ])

        // Non-admitted ai2 receives ONLY opaque chaff for all bursts and cannot decode any TubeCipherEnvelope.
        let ai2Accepted = await ai2Ephemeral.allAcceptedPTags()
        let ai2Conn = await relay.connect()
        let stream = await ai2Conn.subscribe([NostrFilter(kinds: [PQRCConstants.giftWrapEventKind], pTags: Array(ai2Accepted))])
        var coverReceived = 0
        for try await ev in stream {
            #expect(throws: Error.self) {
                _ = try TubeWireCodec.unwrapFromRelay(
                    ev, recipientNostr: ai2Nostr, acceptsReceivingPTag: { ai2Accepted.contains($0) }
                )
            }
            coverReceived += 1
            if coverReceived == 3 { break }
        }
        #expect(coverReceived == 3)
        print("[BENCH Spike004 Strategy C Mitigated] vault=\(tVault.wrapEventSizes), dev-human=\(tDev.wrapEventSizes), dev-ai=\(tAIReply.wrapEventSizes), rotated10422=true")
    }
}
