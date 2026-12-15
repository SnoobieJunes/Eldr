// SPDX-License-Identifier: Apache-2.0
import Crypto
import Foundation
import PQRCCore

public enum TubeKind: String, Codable, Equatable, Sendable {
    /// Strict human-only tube. Zero AI endpoints may ever receive wrapped epoch keys.
    case humanVault = "human_vault"
    /// Collaborative tube inside the shared workspace. Admits ALL workspace humans plus
    /// explicitly cosigned AIs holding valid `CosignedKeyCert`s for this exact tube.
    case collaborative
}

/// Public keys for a single cryptographic endpoint (human device OR isolated AI runtime).
public struct TubeEndpointPublicKeys: Codable, Equatable, Sendable {
    public let identityPub: Data
    public let dhPub: Data
    public let kemPub: Data
    public let participantType: ParticipantType

    public init(identityPub: Data, dhPub: Data, kemPub: Data, participantType: ParticipantType) {
        self.identityPub = identityPub
        self.dhPub = dhPub
        self.kemPub = kemPub
        self.participantType = participantType
    }
}

/// Signed workspace human roster. Only humans may create or update it.
public struct WorkspaceManifest: Codable, Equatable, Sendable {
    public let workspaceID: String
    public let creatorIdentityPub: Data
    public let humanIdentityPubs: [Data]
    public let revision: UInt64
    public let creatorSignature: Data

    public static func preimage(
        workspaceID: String,
        creatorIdentityPub: Data,
        humanIdentityPubs: [Data],
        revision: UInt64
    ) -> Data {
        var b = CanonicalBuilder(domain: "pqrc-workspace-manifest-v1")
        b.append(workspaceID)
        b.append(creatorIdentityPub)
        b.appendUInt64(UInt64(humanIdentityPubs.count))
        for pub in humanIdentityPubs {
            b.append(pub)
        }
        b.appendUInt64(revision)
        return b.data
    }

    public static func create(
        workspaceID: String,
        creator: PQRCIdentity,
        humans: [Data],
        revision: UInt64 = 1
    ) throws -> WorkspaceManifest {
        var uniqueSorted = Array(Set(humans + [creator.publicKeyData]))
        uniqueSorted.sort { $0.hexString < $1.hexString }
        let msg = preimage(
            workspaceID: workspaceID,
            creatorIdentityPub: creator.publicKeyData,
            humanIdentityPubs: uniqueSorted,
            revision: revision
        )
        let sig = try creator.sign(msg)
        return WorkspaceManifest(
            workspaceID: workspaceID,
            creatorIdentityPub: creator.publicKeyData,
            humanIdentityPubs: uniqueSorted,
            revision: revision,
            creatorSignature: sig
        )
    }

    public func verify() throws -> Set<Data> {
        let sorted = Array(Set(humanIdentityPubs)).sorted { $0.hexString < $1.hexString }
        guard sorted == humanIdentityPubs, humanIdentityPubs.contains(creatorIdentityPub) else {
            throw TubesSpikeError.malformedInput("unsorted or incomplete human roster")
        }
        let msg = Self.preimage(
            workspaceID: workspaceID,
            creatorIdentityPub: creatorIdentityPub,
            humanIdentityPubs: humanIdentityPubs,
            revision: revision
        )
        guard PQRCIdentity.verify(
            signature: creatorSignature,
            message: msg,
            publicKey: creatorIdentityPub
        ) else {
            throw TubesSpikeError.invalidHumanCosignature
        }
        return Set(humanIdentityPubs)
    }
}

public struct TubeMemberEntry: Codable, Equatable, Sendable {
    public let keys: TubeEndpointPublicKeys
    public let cosignedCert: CosignedKeyCert?

    public init(keys: TubeEndpointPublicKeys, cosignedCert: CosignedKeyCert?) {
        self.keys = keys
        self.cosignedCert = cosignedCert
    }
}

/// Hybrid X25519 + ML-KEM-768 wrapped epoch secret for ONE authorized recipient.
/// Omitted completely for any AI not admitted to this tube/epoch.
public struct WrappedEpochKey: Codable, Equatable, Sendable {
    public let recipientIdentityPub: Data
    public let ephemeralDHPub: Data
    public let kemCiphertext: Data
    public let nonce: Data
    public let ciphertextAndTag: Data

    public init(
        recipientIdentityPub: Data,
        ephemeralDHPub: Data,
        kemCiphertext: Data,
        nonce: Data,
        ciphertextAndTag: Data
    ) {
        self.recipientIdentityPub = recipientIdentityPub
        self.ephemeralDHPub = ephemeralDHPub
        self.kemCiphertext = kemCiphertext
        self.nonce = nonce
        self.ciphertextAndTag = ciphertextAndTag
    }
}

/// Signed tube creation / epoch key rotation distribution.
/// Enforces:
/// - Only workspace humans may author a tube distribution (`aiCannotCreateTube`).
/// - All workspace humans are always included (`humanOmittedFromWorkspaceTube`).
/// - `.humanVault` permits ZERO AI entries (`aiNotAllowedInHumanVault`).
public struct TubeEpochDistribution: Codable, Equatable, Sendable {
    public let workspaceID: String
    public let tubeID: String
    public let tubeKind: TubeKind
    public let epoch: UInt64
    public let distributorIdentityPub: Data
    public let members: [TubeMemberEntry]
    public let wrappedKeys: [WrappedEpochKey]
    public let revokedCertIDs: [String]
    public let distributorSignature: Data

    public static func preimage(
        workspaceID: String,
        tubeID: String,
        tubeKind: TubeKind,
        epoch: UInt64,
        distributorIdentityPub: Data,
        members: [TubeMemberEntry],
        wrappedKeys: [WrappedEpochKey],
        revokedCertIDs: [String]
    ) -> Data {
        var b = CanonicalBuilder(domain: "pqrc-tube-epoch-v1")
        b.append(workspaceID)
        b.append(tubeID)
        b.append(tubeKind.rawValue)
        b.appendUInt64(epoch)
        b.append(distributorIdentityPub)
        b.appendUInt64(UInt64(members.count))
        for m in members {
            b.append(m.keys.identityPub)
            b.append(m.keys.dhPub)
            b.append(m.keys.kemPub)
            b.append(m.keys.participantType.rawValue)
            b.append(m.cosignedCert?.certID ?? "")
        }
        b.appendUInt64(UInt64(wrappedKeys.count))
        for w in wrappedKeys {
            b.append(w.recipientIdentityPub)
            b.append(w.ephemeralDHPub)
            b.append(w.kemCiphertext)
            b.append(w.nonce)
            b.append(w.ciphertextAndTag)
        }
        b.appendUInt64(UInt64(revokedCertIDs.count))
        for r in revokedCertIDs {
            b.append(r)
        }
        return b.data
    }

    public func verifySignature() -> Bool {
        let msg = Self.preimage(
            workspaceID: workspaceID,
            tubeID: tubeID,
            tubeKind: tubeKind,
            epoch: epoch,
            distributorIdentityPub: distributorIdentityPub,
            members: members,
            wrappedKeys: wrappedKeys,
            revokedCertIDs: revokedCertIDs
        )
        return PQRCIdentity.verify(
            signature: distributorSignature,
            message: msg,
            publicKey: distributorIdentityPub
        )
    }
}

/// Encrypted message envelope inside a segmented tube.
/// Plaintext inside `ciphertext` is bucket-padded (`PQRCCore.Padding`) before AES-256-GCM.
/// Carries only the fixed 32-byte `certHash` (instead of repeating the full 2.4 KB
/// ML-KEM-containing `CosignedKeyCert` on every message) to keep AI vs human envelope
/// sizes uniform on the wire.
public struct TubeCipherEnvelope: Codable, Equatable, Sendable {
    public let workspaceID: String
    public let tubeID: String
    public let epoch: UInt64
    public let senderIdentityPub: Data
    public let participantType: ParticipantType
    public let counter: UInt32
    public let fuzzedTimestamp: Int64
    public let ciphertext: Data
    public let certHash: Data?
    public let senderSignature: Data

    public static func associatedData(
        workspaceID: String,
        tubeID: String,
        epoch: UInt64,
        senderIdentityPub: Data,
        participantType: ParticipantType,
        counter: UInt32,
        fuzzedTimestamp: Int64
    ) -> Data {
        var b = CanonicalBuilder(domain: "pqrc-tube-msg-ad-v1")
        b.append(workspaceID)
        b.append(tubeID)
        b.appendUInt64(epoch)
        b.append(senderIdentityPub)
        b.append(participantType.rawValue)
        b.appendUInt32(counter)
        b.appendInt64(fuzzedTimestamp)
        return b.data
    }

    public static func signatureMessage(ad: Data, ciphertext: Data, certHash: Data?) -> Data {
        var b = CanonicalBuilder(domain: "pqrc-tube-msg-sig-v1")
        b.append(ad)
        b.append(ciphertext)
        b.append(certHash ?? Data())
        return b.data
    }
}

public struct TubePlaintextPayload: Codable, Equatable, Sendable {
    public let text: String
    public let sentAt: Int64
    public let messageID: String

    public init(text: String, sentAt: Int64, messageID: String) {
        self.text = text
        self.sentAt = sentAt
        self.messageID = messageID
    }
}

public struct DecryptedTubeMessage: Equatable, Sendable {
    public let tubeID: String
    public let epoch: UInt64
    public let senderIdentityPub: Data
    public let participantType: ParticipantType
    public let payload: TubePlaintextPayload
    public let certID: String?
}

/// Snapshot of a single tube epoch state for adversarial FS testing.
public struct TubeEpochSnapshot: Sendable {
    public let epoch: UInt64
    public let mySendCounter: UInt32
    public let mySendChainKey: Data
    public let recvChains: [Data: (nextN: UInt32, chainKey: Data)]
    public let skippedKeysCount: Int
}

/// Cryptographic endpoint (human phone or isolated AI runtime) participating in
/// segmented workspace tubes.
///
/// Key properties:
/// - `epochSecret` is immediately zeroized after deriving per-sender `ck_0` chains.
/// - Per-message keys `mk` are derived via one-way HMAC and wiped after single use.
/// - Rotation happens ONLY on membership changes or `PQ_REKEY_INTERVAL = 50` messages,
///   never on wall-clock timers.
/// - Non-admitted tubes never produce key state on an AI endpoint.
public actor TubeEndpoint {
    public let participantType: ParticipantType
    private let identity: PQRCIdentity
    private let dhPrivate: Curve25519.KeyAgreement.PrivateKey
    private let kemPrivate: MLKEM768.PrivateKey
    private let clock: any Clock
    private let randomSource: any RandomSource
    private let nonceSource: any NonceSource

    private var workspaceID: String?
    private var workspaceHumans: Set<Data> = []
    private var revokedCertIDs: Set<String> = []

    struct EpochRatchetState: Sendable {
        let tubeKind: TubeKind
        let epoch: UInt64
        var members: [Data: TubeMemberEntry]
        var mySendChainKey: SymmetricKey
        var mySendCounter: UInt32 = 0
        var recvChains: [Data: (nextN: UInt32, chainKey: SymmetricKey)] = [:]
        var skippedKeys: [Data: [UInt32: SymmetricKey]] = [:] // senderPub -> n -> mk
        var totalMessagesObserved: Int = 0
        var activeCert: CosignedKeyCert?
    }

    /// tubeID -> latest epoch state (plus bounded prior epochs if needed, here active epoch)
    private var tubes: [String: EpochRatchetState] = [:]
    /// Cached public keys of workspace peers/AIs for human distributors.
    private var knownPublicKeys: [Data: TubeEndpointPublicKeys] = [:]

    public init(
        participantType: ParticipantType,
        identity: PQRCIdentity,
        clock: any Clock,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) throws {
        self.participantType = participantType
        self.identity = identity
        self.dhPrivate = try Curve25519.KeyAgreement.PrivateKey(rawRepresentation: randomSource.bytes(32))
        self.kemPrivate = try MLKEM768.PrivateKey(seedRepresentation: randomSource.bytes(64), publicKey: nil)
        self.clock = clock
        self.randomSource = randomSource
        self.nonceSource = nonceSource
    }

    public nonisolated var identityPublicKey: Data { identity.publicKeyData }

    public var publicKeys: TubeEndpointPublicKeys {
        TubeEndpointPublicKeys(
            identityPub: identity.publicKeyData,
            dhPub: dhPrivate.publicKey.rawRepresentation,
            kemPub: kemPrivate.publicKey.rawRepresentation,
            participantType: participantType
        )
    }

    public func registerPeerKeys(_ keys: TubeEndpointPublicKeys) {
        knownPublicKeys[keys.identityPub] = keys
    }

    /// AI-side helper: construct a `CosignedKeyRequest` using THIS endpoint's own private keys.
    public func requestCosignedAccess(
        certID: String,
        workspaceID: String,
        tubeID: String,
        humanIdentityPub: Data,
        permissions: TubePermissions = .readWrite,
        notBefore: Int64,
        activeUntil: Int64,
        certEpoch: UInt64
    ) throws -> CosignedKeyRequest {
        try CosignedKeyCert.buildRequest(
            certID: certID,
            workspaceID: workspaceID,
            tubeID: tubeID,
            humanIdentityPub: humanIdentityPub,
            aiIdentity: identity,
            aiDHPub: dhPrivate.publicKey.rawRepresentation,
            aiKEMPub: kemPrivate.publicKey.rawRepresentation,
            permissions: permissions,
            notBefore: notBefore,
            activeUntil: activeUntil,
            certEpoch: certEpoch
        )
    }

    /// Human-side helper: inspect and cosign an AI's certificate request.
    public func cosignAIRequest(
        _ request: CosignedKeyRequest,
        allowTubeCreation: Bool = false
    ) throws -> CosignedKeyCert {
        guard participantType == .human else {
            throw TubesSpikeError.unauthorizedHumanSigner
        }
        return try CosignedKeyCert.cosign(
            request: request,
            humanIdentity: identity,
            allowTubeCreation: allowTubeCreation
        )
    }

    public func enrollWorkspace(_ manifest: WorkspaceManifest) throws {
        let humans = try manifest.verify()
        workspaceID = manifest.workspaceID
        workspaceHumans = humans
    }

    /// Creates a new tube or rotates an existing tube to `epoch + 1`.
    /// Only humans in the workspace may call this; AI callers throw `aiCannotCreateTube`.
    public func createOrRotateTube(
        tubeID: String,
        tubeKind: TubeKind,
        humanRecipients: [TubeEndpointPublicKeys],
        aiAdmissions: [(keys: TubeEndpointPublicKeys, cert: CosignedKeyCert)],
        revokingCertIDs newlyRevoked: [String] = []
    ) throws -> TubeEpochDistribution {
        guard participantType == .human, workspaceHumans.contains(identity.publicKeyData) else {
            throw TubesSpikeError.aiCannotCreateTube
        }
        guard let wsID = workspaceID else {
            throw TubesSpikeError.malformedInput("workspace not enrolled")
        }
        guard !tubeID.isEmpty else {
            throw TubesSpikeError.wildcardTubeForbidden
        }
        if let existing = tubes[tubeID] {
            guard existing.tubeKind == tubeKind else {
                throw TubesSpikeError.aiNotAllowedInHumanVault
            }
        }
        if tubeKind == .humanVault && !aiAdmissions.isEmpty {
            throw TubesSpikeError.aiNotAllowedInHumanVault
        }

        revokedCertIDs.formUnion(newlyRevoked)

        // Enforce: every workspace human receives every tube created in the workspace.
        let providedHumans = Set(humanRecipients.map(\.identityPub))
        guard providedHumans == workspaceHumans else {
            throw TubesSpikeError.humanOmittedFromWorkspaceTube
        }
        for h in humanRecipients where h.participantType != .human {
            throw TubesSpikeError.invalidParticipantRole
        }

        let now = clock.now()
        var memberEntries: [TubeMemberEntry] = humanRecipients.map {
            TubeMemberEntry(keys: $0, cosignedCert: nil)
        }
        for (aiKeys, cert) in aiAdmissions {
            guard aiKeys.participantType == .agent else {
                throw TubesSpikeError.invalidParticipantRole
            }
            guard aiKeys.identityPub == cert.aiIdentityPub,
                  aiKeys.dhPub == cert.aiDHPub,
                  aiKeys.kemPub == cert.aiKEMPub
            else {
                throw TubesSpikeError.malformedInput("AI keys do not match certificate")
            }
            _ = try CosignedCertVerifier.verify(
                cert,
                expectedWorkspaceID: wsID,
                expectedTubeID: tubeID,
                workspaceHumans: workspaceHumans,
                revokedCertIDs: revokedCertIDs,
                now: now
            )
            memberEntries.append(TubeMemberEntry(keys: aiKeys, cosignedCert: cert))
        }
        memberEntries.sort { $0.keys.identityPub.hexString < $1.keys.identityPub.hexString }

        let nextEpoch = (tubes[tubeID]?.epoch ?? 0) + 1
        var epochSecret = randomSource.bytes(32)
        defer { epochSecret.zeroize() }

        var wrappedKeys: [WrappedEpochKey] = []
        for entry in memberEntries {
            let ephemeral = try Curve25519.KeyAgreement.PrivateKey(rawRepresentation: randomSource.bytes(32))
            let peerDH = try Curve25519.KeyAgreement.PublicKey(rawRepresentation: entry.keys.dhPub)
            let dhSS = try ephemeral.sharedSecretFromKeyAgreement(with: peerDH)
            let peerKEM = try MLKEM768.PublicKey(rawRepresentation: entry.keys.kemPub)
            let kemEncap = try peerKEM.encapsulate()

            let wrapKey = Self.deriveWrapKey(
                dhSS: dhSS,
                kemSS: kemEncap.sharedSecret,
                workspaceID: wsID,
                tubeID: tubeID,
                epoch: nextEpoch,
                recipientPub: entry.keys.identityPub
            )
            let wrapAD = Self.wrapAssociatedData(
                workspaceID: wsID,
                tubeID: tubeID,
                epoch: nextEpoch,
                distributorPub: identity.publicKeyData,
                recipientPub: entry.keys.identityPub
            )
            let nonceData = nonceSource.nextNonce()
            let sealed = try AES.GCM.seal(
                epochSecret,
                using: wrapKey,
                nonce: AES.GCM.Nonce(data: nonceData),
                authenticating: wrapAD
            )
            var ctAndTag = sealed.ciphertext
            ctAndTag.append(sealed.tag)
            wrappedKeys.append(
                WrappedEpochKey(
                    recipientIdentityPub: entry.keys.identityPub,
                    ephemeralDHPub: ephemeral.publicKey.rawRepresentation,
                    kemCiphertext: kemEncap.encapsulated,
                    nonce: nonceData,
                    ciphertextAndTag: ctAndTag
                )
            )
        }

        let preimage = TubeEpochDistribution.preimage(
            workspaceID: wsID,
            tubeID: tubeID,
            tubeKind: tubeKind,
            epoch: nextEpoch,
            distributorIdentityPub: identity.publicKeyData,
            members: memberEntries,
            wrappedKeys: wrappedKeys,
            revokedCertIDs: Array(revokedCertIDs).sorted()
        )
        let sig = try identity.sign(preimage)
        let distribution = TubeEpochDistribution(
            workspaceID: wsID,
            tubeID: tubeID,
            tubeKind: tubeKind,
            epoch: nextEpoch,
            distributorIdentityPub: identity.publicKeyData,
            members: memberEntries,
            wrappedKeys: wrappedKeys,
            revokedCertIDs: Array(revokedCertIDs).sorted(),
            distributorSignature: sig
        )

        // Distributor also installs the same epoch locally.
        try applyDistribution(distribution)
        return distribution
    }

    /// Processes an incoming `TubeEpochDistribution`.
    /// - Rejects any distribution not signed by a verified human in `workspaceHumans`.
    /// - Rejects `.humanVault` if ANY AI member/wrap is present.
    /// - Rejects any tube omitting a workspace human.
    /// - If this endpoint has no `WrappedEpochKey` (e.g. an excluded/revoked AI),
    ///   throws `permissionDenied` without storing any state (and removes stale epoch if revoked!).
    public func applyDistribution(_ dist: TubeEpochDistribution) throws {
        guard let wsID = workspaceID, dist.workspaceID == wsID else {
            throw TubesSpikeError.malformedInput("workspace mismatch")
        }
        guard workspaceHumans.contains(dist.distributorIdentityPub) else {
            throw TubesSpikeError.aiCannotCreateTube
        }
        guard dist.verifySignature() else {
            throw TubesSpikeError.invalidHumanCosignature
        }
        if dist.tubeKind == .humanVault {
            let anyAI = dist.members.contains { $0.keys.participantType != .human || $0.cosignedCert != nil }
            if anyAI { throw TubesSpikeError.aiNotAllowedInHumanVault }
        }
        let memberPubs = Set(dist.members.map(\.keys.identityPub))
        let wrapPubs = Set(dist.wrappedKeys.map(\.recipientIdentityPub))
        guard memberPubs.count == dist.members.count,
              wrapPubs.count == dist.wrappedKeys.count,
              wrapPubs == memberPubs
        else {
            throw TubesSpikeError.malformedInput("wrappedKeys do not match exact admitted members")
        }
        let humansInTube = Set(dist.members.filter { $0.keys.participantType == .human }.map(\.keys.identityPub))
        guard humansInTube == workspaceHumans else {
            throw TubesSpikeError.humanOmittedFromWorkspaceTube
        }

        revokedCertIDs.formUnion(dist.revokedCertIDs)

        let now = clock.now()
        var memberMap: [Data: TubeMemberEntry] = [:]
        for entry in dist.members {
            if entry.keys.participantType == .agent {
                guard dist.tubeKind == .collaborative, let cert = entry.cosignedCert else {
                    throw TubesSpikeError.aiNotAllowedInHumanVault
                }
                guard entry.keys.identityPub == cert.aiIdentityPub,
                      entry.keys.dhPub == cert.aiDHPub,
                      entry.keys.kemPub == cert.aiKEMPub
                else {
                    throw TubesSpikeError.malformedInput("AI member keys do not match certificate")
                }
                _ = try CosignedCertVerifier.verify(
                    cert,
                    expectedWorkspaceID: wsID,
                    expectedTubeID: dist.tubeID,
                    workspaceHumans: workspaceHumans,
                    revokedCertIDs: revokedCertIDs,
                    now: now
                )
            }
            memberMap[entry.keys.identityPub] = entry
        }

        if let existing = tubes[dist.tubeID] {
            guard existing.tubeKind == dist.tubeKind else {
                throw TubesSpikeError.aiNotAllowedInHumanVault
            }
            guard dist.epoch > existing.epoch else {
                throw TubesSpikeError.unknownEpoch(dist.epoch)
            }
        }

        guard let myWrap = dist.wrappedKeys.first(where: { $0.recipientIdentityPub == identity.publicKeyData }) else {
            // If we used to be in this tube and got dropped in the new epoch, drop old state!
            tubes.removeValue(forKey: dist.tubeID)
            throw TubesSpikeError.permissionDenied("endpoint excluded from tube \(dist.tubeID) epoch \(dist.epoch)")
        }

        let peerEphemeral = try Curve25519.KeyAgreement.PublicKey(rawRepresentation: myWrap.ephemeralDHPub)
        let dhSS = try dhPrivate.sharedSecretFromKeyAgreement(with: peerEphemeral)
        let kemSS = try kemPrivate.decapsulate(myWrap.kemCiphertext)
        let wrapKey = Self.deriveWrapKey(
            dhSS: dhSS,
            kemSS: kemSS,
            workspaceID: wsID,
            tubeID: dist.tubeID,
            epoch: dist.epoch,
            recipientPub: identity.publicKeyData
        )
        let wrapAD = Self.wrapAssociatedData(
            workspaceID: wsID,
            tubeID: dist.tubeID,
            epoch: dist.epoch,
            distributorPub: dist.distributorIdentityPub,
            recipientPub: identity.publicKeyData
        )
        guard myWrap.ciphertextAndTag.count >= 16 else {
            throw TubesSpikeError.decryptionFailed
        }
        let ctLen = myWrap.ciphertextAndTag.count - 16
        let box = try AES.GCM.SealedBox(
            nonce: AES.GCM.Nonce(data: myWrap.nonce),
            ciphertext: myWrap.ciphertextAndTag.prefix(ctLen),
            tag: myWrap.ciphertextAndTag.suffix(16)
        )
        var epochSecret = try AES.GCM.open(box, using: wrapKey, authenticating: wrapAD)
        defer { epochSecret.zeroize() }

        let myChain = Self.deriveSenderChainKey(
            epochSecret: epochSecret,
            workspaceID: wsID,
            tubeID: dist.tubeID,
            epoch: dist.epoch,
            senderPub: identity.publicKeyData
        )
        var recvChains: [Data: (nextN: UInt32, chainKey: SymmetricKey)] = [:]
        for pub in memberMap.keys where pub != identity.publicKeyData {
            let ck = Self.deriveSenderChainKey(
                epochSecret: epochSecret,
                workspaceID: wsID,
                tubeID: dist.tubeID,
                epoch: dist.epoch,
                senderPub: pub
            )
            recvChains[pub] = (0, ck)
        }

        let myCert = memberMap[identity.publicKeyData]?.cosignedCert
        tubes[dist.tubeID] = EpochRatchetState(
            tubeKind: dist.tubeKind,
            epoch: dist.epoch,
            members: memberMap,
            mySendChainKey: myChain,
            mySendCounter: 0,
            recvChains: recvChains,
            skippedKeys: [:],
            totalMessagesObserved: 0,
            activeCert: myCert
        )
    }

    public func hasTubeKey(_ tubeID: String) -> Bool {
        tubes[tubeID] != nil
    }

    public func currentEpoch(for tubeID: String) -> UInt64? {
        tubes[tubeID]?.epoch
    }

    public func needsMessageDrivenRekey(for tubeID: String) -> Bool {
        guard let state = tubes[tubeID] else { return false }
        return state.totalMessagesObserved >= PQRCConstants.pqRekeyInterval
    }

    public func sendMessage(
        text: String,
        inTube tubeID: String,
        messageID: String = UUID().uuidString
    ) throws -> TubeCipherEnvelope {
        guard let wsID = workspaceID, var state = tubes[tubeID] else {
            throw TubesSpikeError.unknownTube(tubeID)
        }
        let now = clock.now()
        var certForSend: CosignedKeyCert? = nil
        var certHashForSend: Data? = nil
        if participantType == .agent {
            guard state.tubeKind == .collaborative else {
                throw TubesSpikeError.aiNotAllowedInHumanVault
            }
            guard let cert = state.activeCert else {
                throw TubesSpikeError.permissionDenied("no cosigned cert for AI send")
            }
            let verified = try CosignedCertVerifier.verify(
                cert,
                expectedWorkspaceID: wsID,
                expectedTubeID: tubeID,
                workspaceHumans: workspaceHumans,
                revokedCertIDs: revokedCertIDs,
                now: now
            )
            guard verified.cert.permissions.contains(.write) else {
                throw TubesSpikeError.permissionDenied("AI cert is read-only")
            }
            certForSend = verified.cert
            certHashForSend = sha256(verified.cert.preimage)
        } else {
            guard workspaceHumans.contains(identity.publicKeyData) else {
                throw TubesSpikeError.unauthorizedHumanSigner
            }
        }
        _ = certForSend

        let payload = TubePlaintextPayload(text: text, sentAt: now, messageID: messageID)
        let plaintext = try WireJSON.encoder().encode(payload)
        let padded = try Padding.pad(plaintext)

        let n = state.mySendCounter
        let (mk, nextCK) = Self.stepChainKey(state.mySendChainKey)
        let (encKey, nonceData) = Self.deriveMessageKeys(mk)
        let fuzzed = TimestampFuzzer.fuzzedTimestamp(clock: clock, randomSource: randomSource)
        let ad = TubeCipherEnvelope.associatedData(
            workspaceID: wsID,
            tubeID: tubeID,
            epoch: state.epoch,
            senderIdentityPub: identity.publicKeyData,
            participantType: participantType,
            counter: n,
            fuzzedTimestamp: fuzzed
        )
        let sealed = try AES.GCM.seal(
            padded,
            using: encKey,
            nonce: AES.GCM.Nonce(data: nonceData),
            authenticating: ad
        )
        var ctAndTag = sealed.ciphertext
        ctAndTag.append(sealed.tag)

        let sigMsg = TubeCipherEnvelope.signatureMessage(
            ad: ad, ciphertext: ctAndTag, certHash: certHashForSend
        )
        let senderSig = try identity.sign(sigMsg)

        // Commit state forward ONLY after everything succeeded.
        state.mySendChainKey = nextCK
        state.mySendCounter = n + 1
        state.totalMessagesObserved += 1
        tubes[tubeID] = state

        return TubeCipherEnvelope(
            workspaceID: wsID,
            tubeID: tubeID,
            epoch: state.epoch,
            senderIdentityPub: identity.publicKeyData,
            participantType: participantType,
            counter: n,
            fuzzedTimestamp: fuzzed,
            ciphertext: ctAndTag,
            certHash: certHashForSend,
            senderSignature: senderSig
        )
    }

    public func receiveMessage(_ envelope: TubeCipherEnvelope) throws -> DecryptedTubeMessage {
        guard let wsID = workspaceID, envelope.workspaceID == wsID else {
            throw TubesSpikeError.malformedInput("workspace mismatch")
        }
        guard var state = tubes[envelope.tubeID] else {
            throw TubesSpikeError.unknownTube(envelope.tubeID)
        }
        guard envelope.epoch == state.epoch else {
            throw TubesSpikeError.unknownEpoch(envelope.epoch)
        }

        // If THIS endpoint is an AI with a read cert, check our own read permission isn't expired/revoked.
        let now = clock.now()
        if participantType == .agent {
            guard state.tubeKind == .collaborative, let myCert = state.activeCert else {
                throw TubesSpikeError.aiNotAllowedInHumanVault
            }
            let verifiedSelf = try CosignedCertVerifier.verify(
                myCert,
                expectedWorkspaceID: wsID,
                expectedTubeID: envelope.tubeID,
                workspaceHumans: workspaceHumans,
                revokedCertIDs: revokedCertIDs,
                now: now
            )
            guard verifiedSelf.cert.permissions.contains(.read) else {
                throw TubesSpikeError.permissionDenied("AI lacks read permission")
            }
        }

        // Authenticate sender role + cosigned cert BEFORE touching symmetric keys.
        let certID: String?
        let expectedCertHash: Data?
        switch envelope.participantType {
        case .human:
            guard envelope.certHash == nil else {
                throw TubesSpikeError.invalidParticipantRole
            }
            guard workspaceHumans.contains(envelope.senderIdentityPub) else {
                throw TubesSpikeError.unauthorizedHumanSigner
            }
            certID = nil
            expectedCertHash = nil
        case .agent:
            guard state.tubeKind == .collaborative,
                  let certHash = envelope.certHash,
                  let enrolledMember = state.members[envelope.senderIdentityPub],
                  let cert = enrolledMember.cosignedCert
            else {
                throw TubesSpikeError.aiNotAllowedInHumanVault
            }
            guard cert.aiIdentityPub == envelope.senderIdentityPub,
                  sha256(cert.preimage) == certHash
            else {
                throw TubesSpikeError.invalidAICosignature
            }
            let verified = try CosignedCertVerifier.verify(
                cert,
                expectedWorkspaceID: wsID,
                expectedTubeID: envelope.tubeID,
                workspaceHumans: workspaceHumans,
                revokedCertIDs: revokedCertIDs,
                now: now
            )
            guard verified.cert.permissions.contains(.write) else {
                throw TubesSpikeError.permissionDenied("AI sender cert lacks write permission")
            }
            certID = cert.certID
            expectedCertHash = certHash
        }

        let ad = TubeCipherEnvelope.associatedData(
            workspaceID: wsID,
            tubeID: envelope.tubeID,
            epoch: envelope.epoch,
            senderIdentityPub: envelope.senderIdentityPub,
            participantType: envelope.participantType,
            counter: envelope.counter,
            fuzzedTimestamp: envelope.fuzzedTimestamp
        )
        let sigMsg = TubeCipherEnvelope.signatureMessage(
            ad: ad, ciphertext: envelope.ciphertext, certHash: expectedCertHash
        )
        guard PQRCIdentity.verify(
            signature: envelope.senderSignature,
            message: sigMsg,
            publicKey: envelope.senderIdentityPub
        ) else {
            throw TubesSpikeError.invalidSignature
        }

        // Symmetric ratchet decrypt on a copy of `state` — commit ONLY on AEAD+unpad+decode success.
        let mk: SymmetricKey
        if let cached = state.skippedKeys[envelope.senderIdentityPub]?.removeValue(forKey: envelope.counter) {
            mk = cached
        } else {
            guard var chain = state.recvChains[envelope.senderIdentityPub] else {
                throw TubesSpikeError.missingSenderChain
            }
            if envelope.counter < chain.nextN {
                throw TubesSpikeError.duplicateOrReplayedMessage
            }
            let existingSkipped = state.skippedKeys[envelope.senderIdentityPub]?.count ?? 0
            let skipDelta = Int(envelope.counter - chain.nextN)
            guard existingSkipped + skipDelta <= PQRCConstants.maxSkip else {
                throw TubesSpikeError.skippedLimitExceeded
            }
            while chain.nextN < envelope.counter {
                let (skippedMK, nextCK) = Self.stepChainKey(chain.chainKey)
                state.skippedKeys[envelope.senderIdentityPub, default: [:]][chain.nextN] = skippedMK
                chain.chainKey = nextCK
                chain.nextN += 1
            }
            let (currentMK, nextCK) = Self.stepChainKey(chain.chainKey)
            chain.chainKey = nextCK
            chain.nextN += 1
            state.recvChains[envelope.senderIdentityPub] = chain
            mk = currentMK
        }

        let (encKey, nonceData) = Self.deriveMessageKeys(mk)
        guard envelope.ciphertext.count >= 16 else {
            throw TubesSpikeError.decryptionFailed
        }
        let ctLen = envelope.ciphertext.count - 16
        let box = try AES.GCM.SealedBox(
            nonce: AES.GCM.Nonce(data: nonceData),
            ciphertext: envelope.ciphertext.prefix(ctLen),
            tag: envelope.ciphertext.suffix(16)
        )
        let padded: Data
        do {
            padded = try AES.GCM.open(box, using: encKey, authenticating: ad)
        } catch {
            throw TubesSpikeError.decryptionFailed
        }
        let plaintext = try Padding.unpad(padded)
        let payload = try WireJSON.decoder().decode(TubePlaintextPayload.self, from: plaintext)

        state.totalMessagesObserved += 1
        tubes[envelope.tubeID] = state

        return DecryptedTubeMessage(
            tubeID: envelope.tubeID,
            epoch: envelope.epoch,
            senderIdentityPub: envelope.senderIdentityPub,
            participantType: envelope.participantType,
            payload: payload,
            certID: certID
        )
    }

    /// Test-only helper exposing the current chain snapshot (used to prove Forward Secrecy:
    /// an attacker capturing live AI ratchet memory at msg N cannot decrypt msgs 0..N-1).
    public func snapshotForAdversarialTest(tubeID: String) -> TubeEpochSnapshot? {
        guard let state = tubes[tubeID] else { return nil }
        let recv = state.recvChains.mapValues { ($0.nextN, $0.chainKey.rawData) }
        let skippedCount = state.skippedKeys.values.reduce(0) { $0 + $1.count }
        return TubeEpochSnapshot(
            epoch: state.epoch,
            mySendCounter: state.mySendCounter,
            mySendChainKey: state.mySendChainKey.rawData,
            recvChains: recv,
            skippedKeysCount: skippedCount
        )
    }

    /// Adversarial test helper: tries to decrypt an arbitrary `TubeCipherEnvelope` using a
    /// captured `TubeEpochSnapshot` (simulating memory dump after message N).
    public static func attemptDecryptWithCapturedSnapshot(
        _ envelope: TubeCipherEnvelope,
        snapshot: TubeEpochSnapshot
    ) throws -> TubePlaintextPayload {
        guard envelope.epoch == snapshot.epoch,
              let chain = snapshot.recvChains[envelope.senderIdentityPub],
              envelope.counter >= chain.nextN
        else {
            throw TubesSpikeError.duplicateOrReplayedMessage
        }
        var ck = SymmetricKey(data: chain.chainKey)
        var n = chain.nextN
        while n < envelope.counter {
            (_, ck) = stepChainKey(ck)
            n += 1
        }
        let (mk, _) = stepChainKey(ck)
        let (encKey, nonceData) = deriveMessageKeys(mk)
        let ad = TubeCipherEnvelope.associatedData(
            workspaceID: envelope.workspaceID,
            tubeID: envelope.tubeID,
            epoch: envelope.epoch,
            senderIdentityPub: envelope.senderIdentityPub,
            participantType: envelope.participantType,
            counter: envelope.counter,
            fuzzedTimestamp: envelope.fuzzedTimestamp
        )
        let ctLen = envelope.ciphertext.count - 16
        let box = try AES.GCM.SealedBox(
            nonce: AES.GCM.Nonce(data: nonceData),
            ciphertext: envelope.ciphertext.prefix(ctLen),
            tag: envelope.ciphertext.suffix(16)
        )
        let padded = try AES.GCM.open(box, using: encKey, authenticating: ad)
        let plaintext = try Padding.unpad(padded)
        return try WireJSON.decoder().decode(TubePlaintextPayload.self, from: plaintext)
    }

    // MARK: - Vetted KDF Helpers (SPEC §2, zero clock dependencies)

    private static func deriveWrapKey(
        dhSS: SharedSecret,
        kemSS: SymmetricKey,
        workspaceID: String,
        tubeID: String,
        epoch: UInt64,
        recipientPub: Data
    ) -> SymmetricKey {
        var ikm = Data()
        dhSS.withUnsafeBytes { ikm.append(contentsOf: $0) }
        ikm.append(kemSS.rawData)
        defer { ikm.zeroize() }

        var info = CanonicalBuilder(domain: "pqrc-tube-wrap-key-v1")
        info.append(workspaceID)
        info.append(tubeID)
        info.appendUInt64(epoch)
        info.append(recipientPub)

        return HKDF<SHA256>.deriveKey(
            inputKeyMaterial: SymmetricKey(data: ikm),
            salt: Data("pqrc-tube-wrap-v1".utf8),
            info: info.data,
            outputByteCount: 32
        )
    }

    private static func wrapAssociatedData(
        workspaceID: String,
        tubeID: String,
        epoch: UInt64,
        distributorPub: Data,
        recipientPub: Data
    ) -> Data {
        var b = CanonicalBuilder(domain: "pqrc-tube-wrap-ad-v1")
        b.append(workspaceID)
        b.append(tubeID)
        b.appendUInt64(epoch)
        b.append(distributorPub)
        b.append(recipientPub)
        return b.data
    }

    private static func deriveSenderChainKey(
        epochSecret: Data,
        workspaceID: String,
        tubeID: String,
        epoch: UInt64,
        senderPub: Data
    ) -> SymmetricKey {
        var info = CanonicalBuilder(domain: "pqrc-tube-sender-chain-v1")
        info.append(workspaceID)
        info.append(tubeID)
        info.appendUInt64(epoch)
        info.append(senderPub)
        return HKDF<SHA256>.deriveKey(
            inputKeyMaterial: SymmetricKey(data: epochSecret),
            salt: Data("pqrc-tube-chain-v1".utf8),
            info: info.data,
            outputByteCount: 32
        )
    }

    private static func stepChainKey(_ ck: SymmetricKey) -> (mk: SymmetricKey, nextCK: SymmetricKey) {
        let mkBytes = Data(HMAC<SHA256>.authenticationCode(for: Data([0x01]), using: ck))
        let nextBytes = Data(HMAC<SHA256>.authenticationCode(for: Data([0x02]), using: ck))
        return (SymmetricKey(data: mkBytes), SymmetricKey(data: nextBytes))
    }

    private static func deriveMessageKeys(_ mk: SymmetricKey) -> (encKey: SymmetricKey, nonce: Data) {
        let material = HKDF<SHA256>.deriveKey(
            inputKeyMaterial: mk,
            salt: Data("pqrc-tube-msg-v1".utf8),
            info: Data("pqrc-tube-msgkeys".utf8),
            outputByteCount: 44
        ).rawData
        return (SymmetricKey(data: material.prefix(32)), Data(material.suffix(12)))
    }
}
