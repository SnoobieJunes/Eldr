// SPDX-License-Identifier: Apache-2.0
import Crypto
import Foundation
import PQRCCore
import Testing
@testable import TubesSpike

@Suite("Spike 002a: Dual-Signed Scoped CosignedKeyCert")
struct Spike002aCosignedCertTests {
    private func makeActors() async throws -> (
        clock: FixedClock,
        alice: TubeEndpoint,
        bob: TubeEndpoint,
        stranger: TubeEndpoint,
        aliceAI: TubeEndpoint,
        workspaceHumans: Set<Data>
    ) {
        let clock = FixedClock(now: 1_800_000_000)
        let rA = SeededRandomSource(seed: 11)
        let rB = SeededRandomSource(seed: 22)
        let rS = SeededRandomSource(seed: 33)
        let rAI = SeededRandomSource(seed: 44)

        let aID = try PQRCIdentity(randomSource: rA)
        let bID = try PQRCIdentity(randomSource: rB)
        let sID = try PQRCIdentity(randomSource: rS)
        let aiID = try PQRCIdentity(randomSource: rAI)

        let alice = try TubeEndpoint(participantType: .human, identity: aID, clock: clock, randomSource: rA, nonceSource: rA)
        let bob = try TubeEndpoint(participantType: .human, identity: bID, clock: clock, randomSource: rB, nonceSource: rB)
        let stranger = try TubeEndpoint(participantType: .human, identity: sID, clock: clock, randomSource: rS, nonceSource: rS)
        let aliceAI = try TubeEndpoint(participantType: .agent, identity: aiID, clock: clock, randomSource: rAI, nonceSource: rAI)

        let manifest = try WorkspaceManifest.create(
            workspaceID: "ws-cosign",
            creator: aID,
            humans: [aID.publicKeyData, bID.publicKeyData]
        )
        for ep in [alice, bob, aliceAI] {
            try await ep.enrollWorkspace(manifest)
        }
        return (clock, alice, bob, stranger, aliceAI, Set([aID.publicKeyData, bID.publicKeyData]))
    }

    @Test
    func dualSignatureRequired_neitherHumanNorAIAloneCanMintValidCert() async throws {
        let (clock, alice, _, stranger, aliceAI, humans) = try await makeActors()
        let aiKeys = await aliceAI.publicKeys

        let req = try await aliceAI.requestCosignedAccess(
            certID: "cert-1",
            workspaceID: "ws-cosign",
            tubeID: "dev-tube",
            humanIdentityPub: alice.identityPublicKey,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_001_000,
            certEpoch: 1
        )

        // Stranger outside workspace cannot cosign for Alice.
        await #expect(throws: TubesSpikeError.unauthorizedHumanSigner) {
            _ = try await stranger.cosignAIRequest(req)
        }

        // An AI cannot cosign its own request!
        await #expect(throws: TubesSpikeError.unauthorizedHumanSigner) {
            _ = try await aliceAI.cosignAIRequest(req)
        }

        // Valid dual-signed cert passes.
        let validCert = try await alice.cosignAIRequest(req)
        _ = try CosignedCertVerifier.verify(
            validCert,
            expectedWorkspaceID: "ws-cosign",
            expectedTubeID: "dev-tube",
            workspaceHumans: humans,
            now: clock.now()
        )

        // Forged cert where humanSignature is actually AI's signature fails.
        let forgedHumanSig = CosignedKeyCert(
            certID: validCert.certID,
            workspaceID: validCert.workspaceID,
            tubeID: validCert.tubeID,
            humanIdentityPub: validCert.humanIdentityPub,
            aiIdentityPub: validCert.aiIdentityPub,
            aiDHPub: validCert.aiDHPub,
            aiKEMPub: validCert.aiKEMPub,
            permissions: validCert.permissions,
            notBefore: validCert.notBefore,
            activeUntil: validCert.activeUntil,
            certEpoch: validCert.certEpoch,
            aiSignature: validCert.aiSignature,
            humanSignature: validCert.aiSignature
        )
        #expect(throws: TubesSpikeError.invalidHumanCosignature) {
            _ = try CosignedCertVerifier.verify(
                forgedHumanSig,
                expectedWorkspaceID: "ws-cosign",
                expectedTubeID: "dev-tube",
                workspaceHumans: humans,
                now: clock.now()
            )
        }

        // Swapping AI's DH/KEM key after AI signed fails AI cosignature check.
        let swappedKey = Data(repeating: 0xAB, count: 32)
        let swappedReq = CosignedKeyRequest(
            certID: req.certID,
            workspaceID: req.workspaceID,
            tubeID: req.tubeID,
            humanIdentityPub: req.humanIdentityPub,
            aiIdentityPub: req.aiIdentityPub,
            aiDHPub: swappedKey,
            aiKEMPub: aiKeys.kemPub,
            permissions: req.permissions,
            notBefore: req.notBefore,
            activeUntil: req.activeUntil,
            certEpoch: req.certEpoch,
            aiSignature: req.aiSignature
        )
        await #expect(throws: TubesSpikeError.invalidAICosignature) {
            _ = try await alice.cosignAIRequest(swappedReq)
        }
    }

    @Test
    func aiCannotCreateTube_orEscalateCapabilities() async throws {
        let (clock, alice, _, _, aliceAI, humans) = try await makeActors()
        let aliceKeys = await alice.publicKeys

        // 1. AI requesting .createTube fails fail-closed at cosign.
        let greedyReq = try await aliceAI.requestCosignedAccess(
            certID: "cert-greedy",
            workspaceID: "ws-cosign",
            tubeID: "rogue-tube",
            humanIdentityPub: alice.identityPublicKey,
            permissions: [.read, .write, .createTube],
            notBefore: 1_800_000_000,
            activeUntil: 1_800_001_000,
            certEpoch: 1
        )
        await #expect(throws: TubesSpikeError.aiCannotCreateTube) {
            _ = try await alice.cosignAIRequest(greedyReq)
        }

        // 2. AI trying to call createOrRotateTube directly throws aiCannotCreateTube.
        await #expect(throws: TubesSpikeError.aiCannotCreateTube) {
            _ = try await aliceAI.createOrRotateTube(
                tubeID: "rogue-tube",
                tubeKind: .collaborative,
                humanRecipients: [aliceKeys],
                aiAdmissions: []
            )
        }

        // 3. AI trying to tamper permissionsRaw on an issued cert breaks signature.
        let okReq = try await aliceAI.requestCosignedAccess(
            certID: "cert-ro",
            workspaceID: "ws-cosign",
            tubeID: "audit-tube",
            humanIdentityPub: alice.identityPublicKey,
            permissions: .readOnly,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_001_000,
            certEpoch: 1
        )
        let roCert = try await alice.cosignAIRequest(okReq)
        let escalated = CosignedKeyCert(
            certID: roCert.certID,
            workspaceID: roCert.workspaceID,
            tubeID: roCert.tubeID,
            humanIdentityPub: roCert.humanIdentityPub,
            aiIdentityPub: roCert.aiIdentityPub,
            aiDHPub: roCert.aiDHPub,
            aiKEMPub: roCert.aiKEMPub,
            permissions: [.read, .write, .createTube],
            notBefore: roCert.notBefore,
            activeUntil: roCert.activeUntil,
            certEpoch: roCert.certEpoch,
            aiSignature: roCert.aiSignature,
            humanSignature: roCert.humanSignature
        )
        #expect(throws: TubesSpikeError.invalidAICosignature) {
            _ = try CosignedCertVerifier.verify(
                escalated,
                expectedWorkspaceID: "ws-cosign",
                expectedTubeID: "audit-tube",
                workspaceHumans: humans,
                now: clock.now()
            )
        }
    }

    @Test
    func readOnlyAI_canDecrypt_butCannotSpeakEvenWithCraftedEnvelope() async throws {
        let (_, alice, bob, _, aliceAI, _) = try await makeActors()
        let humanPubs = [await alice.publicKeys, await bob.publicKeys]
        let aiKeys = await aliceAI.publicKeys

        let req = try await aliceAI.requestCosignedAccess(
            certID: "cert-ro-1",
            workspaceID: "ws-cosign",
            tubeID: "audit-tube",
            humanIdentityPub: alice.identityPublicKey,
            permissions: .readOnly,
            notBefore: 1_800_000_000,
            activeUntil: 1_800_001_000,
            certEpoch: 1
        )
        let roCert = try await alice.cosignAIRequest(req)
        let dist = try await alice.createOrRotateTube(
            tubeID: "audit-tube",
            tubeKind: .collaborative,
            humanRecipients: humanPubs,
            aiAdmissions: [(aiKeys, roCert)]
        )
        try await bob.applyDistribution(dist)
        try await aliceAI.applyDistribution(dist)

        let msg = try await alice.sendMessage(text: "Audit log #1", inTube: "audit-tube")
        #expect(try await aliceAI.receiveMessage(msg).payload.text == "Audit log #1")

        // Local send fails closed.
        await #expect(throws: TubesSpikeError.permissionDenied("AI cert is read-only")) {
            _ = try await aliceAI.sendMessage(text: "I shouldn't talk", inTube: "audit-tube")
        }

        // Even if a rogue AI process crafts a valid ciphertext + valid AI Ed25519 signature
        // attaching its read-only cert, Bob's receiver rejects it!
        let snapshot = try #require(await aliceAI.snapshotForAdversarialTest(tubeID: "audit-tube"))
        let rogueID = try PQRCIdentity(randomSource: SeededRandomSource(seed: 44))
        let payload = try WireJSON.encoder().encode(TubePlaintextPayload(text: "rogue", sentAt: 1_800_000_010, messageID: "r1"))
        let padded = try Padding.pad(payload)
        let ck = SymmetricKey(data: snapshot.mySendChainKey)
        let mk = SymmetricKey(data: Data(HMAC<SHA256>.authenticationCode(for: Data([0x01]), using: ck)))
        let keyMat = HKDF<SHA256>.deriveKey(
            inputKeyMaterial: mk, salt: Data("pqrc-tube-msg-v1".utf8),
            info: Data("pqrc-tube-msgkeys".utf8), outputByteCount: 44
        ).rawData
        let ad = TubeCipherEnvelope.associatedData(
            workspaceID: "ws-cosign", tubeID: "audit-tube", epoch: 1,
            senderIdentityPub: rogueID.publicKeyData, participantType: .agent,
            counter: 0, fuzzedTimestamp: 1_800_000_000
        )
        let sealed = try AES.GCM.seal(
            padded, using: SymmetricKey(data: keyMat.prefix(32)),
            nonce: AES.GCM.Nonce(data: Data(keyMat.suffix(12))), authenticating: ad
        )
        let ct = sealed.ciphertext + sealed.tag
        let certHash = sha256(roCert.preimage)
        let sig = try rogueID.sign(TubeCipherEnvelope.signatureMessage(ad: ad, ciphertext: ct, certHash: certHash))
        let forgedSend = TubeCipherEnvelope(
            workspaceID: "ws-cosign", tubeID: "audit-tube", epoch: 1,
            senderIdentityPub: rogueID.publicKeyData, participantType: .agent,
            counter: 0, fuzzedTimestamp: 1_800_000_000,
            ciphertext: ct, certHash: certHash, senderSignature: sig
        )
        await #expect(throws: TubesSpikeError.permissionDenied("AI sender cert lacks write permission")) {
            _ = try await bob.receiveMessage(forgedSend)
        }

        // AI also cannot spoof participantType == .human!
        let spoofAD = TubeCipherEnvelope.associatedData(
            workspaceID: "ws-cosign", tubeID: "audit-tube", epoch: 1,
            senderIdentityPub: rogueID.publicKeyData, participantType: .human,
            counter: 0, fuzzedTimestamp: 1_800_000_000
        )
        let spoofSealed = try AES.GCM.seal(
            padded, using: SymmetricKey(data: keyMat.prefix(32)),
            nonce: AES.GCM.Nonce(data: Data(keyMat.suffix(12))), authenticating: spoofAD
        )
        let spoofCT = spoofSealed.ciphertext + spoofSealed.tag
        let spoofSig = try rogueID.sign(TubeCipherEnvelope.signatureMessage(ad: spoofAD, ciphertext: spoofCT, certHash: nil))
        let spoofHuman = TubeCipherEnvelope(
            workspaceID: "ws-cosign", tubeID: "audit-tube", epoch: 1,
            senderIdentityPub: rogueID.publicKeyData, participantType: .human,
            counter: 0, fuzzedTimestamp: 1_800_000_000,
            ciphertext: spoofCT, certHash: nil, senderSignature: spoofSig
        )
        await #expect(throws: TubesSpikeError.unauthorizedHumanSigner) {
            _ = try await bob.receiveMessage(spoofHuman)
        }
    }

    @Test
    func scopeTransplant_delimiterCollision_wildcardTube_andExpiryFailClosed() async throws {
        let (clock, alice, _, _, aliceAI, humans) = try await makeActors()
        let aiKeys = await aliceAI.publicKeys

        // Wildcard empty tubeID forbidden.
        await #expect(throws: TubesSpikeError.wildcardTubeForbidden) {
            _ = try await aliceAI.requestCosignedAccess(
                certID: "c-wild", workspaceID: "ws-cosign", tubeID: "",
                humanIdentityPub: alice.identityPublicKey,
                notBefore: 1_800_000_000, activeUntil: 1_800_001_000, certEpoch: 1
            )
        }

        // Canonical preimage prevents delimiter collision: ("ws|a", "b") != ("ws", "a|b").
        let p1 = CosignedKeyCert.canonicalPreimage(
            version: "1", certID: "c1", workspaceID: "ws|a", tubeID: "b",
            humanIdentityPub: alice.identityPublicKey, aiIdentityPub: aiKeys.identityPub,
            aiDHPub: aiKeys.dhPub, aiKEMPub: aiKeys.kemPub,
            permissionsRaw: TubePermissions.readWrite.rawValue,
            notBefore: 1_800_000_000, activeUntil: 1_800_001_000, certEpoch: 1
        )
        let p2 = CosignedKeyCert.canonicalPreimage(
            version: "1", certID: "c1", workspaceID: "ws", tubeID: "a|b",
            humanIdentityPub: alice.identityPublicKey, aiIdentityPub: aiKeys.identityPub,
            aiDHPub: aiKeys.dhPub, aiKEMPub: aiKeys.kemPub,
            permissionsRaw: TubePermissions.readWrite.rawValue,
            notBefore: 1_800_000_000, activeUntil: 1_800_001_000, certEpoch: 1
        )
        #expect(p1 != p2)

        let req = try await aliceAI.requestCosignedAccess(
            certID: "cert-scope", workspaceID: "ws-cosign", tubeID: "dev-tube",
            humanIdentityPub: alice.identityPublicKey,
            notBefore: 1_800_000_000, activeUntil: 1_800_000_500, certEpoch: 1
        )
        let cert = try await alice.cosignAIRequest(req)

        // Transplant onto another tube fails.
        #expect(throws: TubesSpikeError.permissionDenied("scope mismatch")) {
            _ = try CosignedCertVerifier.verify(
                cert, expectedWorkspaceID: "ws-cosign", expectedTubeID: "other-tube",
                workspaceHumans: humans, now: clock.now()
            )
        }

        // Expiry fails closed.
        clock.set(1_800_000_501)
        #expect(throws: TubesSpikeError.certExpired) {
            _ = try CosignedCertVerifier.verify(
                cert, expectedWorkspaceID: "ws-cosign", expectedTubeID: "dev-tube",
                workspaceHumans: humans, now: clock.now()
            )
        }
    }
}
