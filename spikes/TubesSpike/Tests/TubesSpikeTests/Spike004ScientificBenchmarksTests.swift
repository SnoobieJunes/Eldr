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

        let relay = LocalRelaySimulator()
        let vEnv = try await alice.sendMessage(text: "secret vault", inTube: "human-vault")
        let dEnv = try await alice.sendMessage(text: "dev message", inTube: "dev-tube")

        let allAIs = [ai1Nostr.publicKeyHex, ai2Nostr.publicKeyHex]
        let tVault = try await TubeRelayHarness.publishWithCoverFanOut(
            envelope: vEnv, senderNostr: aliceNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [],
            allWorkspaceAINostrPubkeys: allAIs,
            relay: relay, randomSource: rA, nonceSource: rA
        )
        let tDev = try await TubeRelayHarness.publishWithCoverFanOut(
            envelope: dEnv, senderNostr: aliceNostr,
            humanNostrPubkeys: [aliceNostr.publicKeyHex, bobNostr.publicKeyHex],
            admittedAINostrPubkeys: [ai1Nostr.publicKeyHex],
            allWorkspaceAINostrPubkeys: allAIs,
            relay: relay, randomSource: rA, nonceSource: rA
        )

        // Relay observes constant 4 wraps and identical 4041 B size for human-vault and dev-tube cover wraps!
        #expect(tVault.relayWrapCount == 4)
        #expect(tDev.relayWrapCount == 4)
        #expect(tVault.wrapEventSizes == [4041, 4041, 4041, 4041])
        #expect(tDev.wrapEventSizes == [4041, 4041, 4041, 4041])

        // Non-admitted ai2 receives ONLY opaque chaff for human-vault and cannot decode any TubeCipherEnvelope.
        let ai2Conn = await relay.connect()
        try await ai2Conn.authenticate(keypair: ai2Nostr, randomSource: rAI2)
        let stream = await ai2Conn.subscribe([NostrFilter(kinds: [PQRCConstants.giftWrapEventKind], pTags: [ai2Nostr.publicKeyHex])])
        var coverReceived = 0
        for try await ev in stream {
            #expect(throws: Error.self) {
                _ = try TubeWireCodec.unwrapFromRelay(ev, recipientNostr: ai2Nostr)
            }
            coverReceived += 1
            if coverReceived == 2 { break }
        }
        #expect(coverReceived == 2)
        print("[BENCH Spike004 Strategy C] human-vault sizes=\(tVault.wrapEventSizes), dev-tube sizes=\(tDev.wrapEventSizes)")
    }
}
