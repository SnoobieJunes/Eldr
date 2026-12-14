// SPDX-License-Identifier: Apache-2.0
import Crypto
import Foundation
import PQRCCore

/// Explicit scoped capabilities granted by a human + AI cosigned certificate.
///
/// `createTube` defaults to `false` and is rejected by default workspace policy
/// so an AI can never spin up rogue chats or hidden sub-channels.
public struct TubePermissions: OptionSet, Codable, Hashable, Sendable {
    public let rawValue: UInt64

    public init(rawValue: UInt64) {
        self.rawValue = rawValue
    }

    public static let read = TubePermissions(rawValue: 1 << 0)
    public static let write = TubePermissions(rawValue: 1 << 1)
    public static let createTube = TubePermissions(rawValue: 1 << 2)

    public static let readOnly: TubePermissions = [.read]
    public static let readWrite: TubePermissions = [.read, .write]
    public static let knownMask: UInt64 = 0b111
}

/// Unsigned / AI-signed CSR submitted by an AI endpoint for human cosigning.
/// Cannot unlock any tube or authorize any message until cosigned by `H_id`.
public struct CosignedKeyRequest: Codable, Equatable, Sendable {
    public let version: String
    public let certID: String
    public let workspaceID: String
    public let tubeID: String
    public let humanIdentityPub: Data
    public let aiIdentityPub: Data
    public let aiDHPub: Data
    public let aiKEMPub: Data
    public let permissionsRaw: UInt64
    public let notBefore: Int64
    public let activeUntil: Int64
    public let certEpoch: UInt64
    public let aiSignature: Data

    public init(
        version: String = "1",
        certID: String,
        workspaceID: String,
        tubeID: String,
        humanIdentityPub: Data,
        aiIdentityPub: Data,
        aiDHPub: Data,
        aiKEMPub: Data,
        permissions: TubePermissions,
        notBefore: Int64,
        activeUntil: Int64,
        certEpoch: UInt64,
        aiSignature: Data
    ) {
        self.version = version
        self.certID = certID
        self.workspaceID = workspaceID
        self.tubeID = tubeID
        self.humanIdentityPub = humanIdentityPub
        self.aiIdentityPub = aiIdentityPub
        self.aiDHPub = aiDHPub
        self.aiKEMPub = aiKEMPub
        self.permissionsRaw = permissions.rawValue
        self.notBefore = notBefore
        self.activeUntil = activeUntil
        self.certEpoch = certEpoch
        self.aiSignature = aiSignature
    }

    public var permissions: TubePermissions { TubePermissions(rawValue: permissionsRaw) }
}

/// Dual-signed certificate binding an AI endpoint's own keypair (`A_sig`, `A_dh`, `A_kem`)
/// to its tethering human (`H_id`) for ONE specific `(workspaceID, tubeID)` scope.
///
/// Invariants:
/// - Both `aiSignature` and `humanSignature` sign the same length-prefixed preimage.
/// - Neither party can forge the other's participation.
/// - No wildcard `tubeID` is permitted (empty string is rejected).
/// - `notBefore` / `activeUntil` are authorization gates ONLY, never KDF inputs.
public struct CosignedKeyCert: Codable, Equatable, Sendable {
    public let version: String
    public let certID: String
    public let workspaceID: String
    public let tubeID: String
    public let humanIdentityPub: Data
    public let aiIdentityPub: Data
    public let aiDHPub: Data
    public let aiKEMPub: Data
    public let permissionsRaw: UInt64
    public let notBefore: Int64
    public let activeUntil: Int64
    public let certEpoch: UInt64
    public let aiSignature: Data
    public let humanSignature: Data

    public var permissions: TubePermissions { TubePermissions(rawValue: permissionsRaw) }

    public init(
        version: String = "1",
        certID: String,
        workspaceID: String,
        tubeID: String,
        humanIdentityPub: Data,
        aiIdentityPub: Data,
        aiDHPub: Data,
        aiKEMPub: Data,
        permissions: TubePermissions,
        notBefore: Int64,
        activeUntil: Int64,
        certEpoch: UInt64,
        aiSignature: Data,
        humanSignature: Data
    ) {
        self.version = version
        self.certID = certID
        self.workspaceID = workspaceID
        self.tubeID = tubeID
        self.humanIdentityPub = humanIdentityPub
        self.aiIdentityPub = aiIdentityPub
        self.aiDHPub = aiDHPub
        self.aiKEMPub = aiKEMPub
        self.permissionsRaw = permissions.rawValue
        self.notBefore = notBefore
        self.activeUntil = activeUntil
        self.certEpoch = certEpoch
        self.aiSignature = aiSignature
        self.humanSignature = humanSignature
    }

    public static func canonicalPreimage(
        version: String,
        certID: String,
        workspaceID: String,
        tubeID: String,
        humanIdentityPub: Data,
        aiIdentityPub: Data,
        aiDHPub: Data,
        aiKEMPub: Data,
        permissionsRaw: UInt64,
        notBefore: Int64,
        activeUntil: Int64,
        certEpoch: UInt64
    ) -> Data {
        var b = CanonicalBuilder(domain: "pqrc-cosign-cert-v1")
        b.append(version)
        b.append(certID)
        b.append(workspaceID)
        b.append(tubeID)
        b.append(humanIdentityPub)
        b.append(aiIdentityPub)
        b.append(aiDHPub)
        b.append(aiKEMPub)
        b.appendUInt64(permissionsRaw)
        b.appendInt64(notBefore)
        b.appendInt64(activeUntil)
        b.appendUInt64(certEpoch)
        return b.data
    }

    public var preimage: Data {
        Self.canonicalPreimage(
            version: version,
            certID: certID,
            workspaceID: workspaceID,
            tubeID: tubeID,
            humanIdentityPub: humanIdentityPub,
            aiIdentityPub: aiIdentityPub,
            aiDHPub: aiDHPub,
            aiKEMPub: aiKEMPub,
            permissionsRaw: permissionsRaw,
            notBefore: notBefore,
            activeUntil: activeUntil,
            certEpoch: certEpoch
        )
    }

    /// Step 1 (AI side): AI generates/owns its keys locally and signs the scoped request.
    public static func buildRequest(
        certID: String,
        workspaceID: String,
        tubeID: String,
        humanIdentityPub: Data,
        aiIdentity: PQRCIdentity,
        aiDHPub: Data,
        aiKEMPub: Data,
        permissions: TubePermissions = .readWrite,
        notBefore: Int64,
        activeUntil: Int64,
        certEpoch: UInt64
    ) throws -> CosignedKeyRequest {
        guard !certID.isEmpty, !workspaceID.isEmpty else {
            throw TubesSpikeError.malformedInput("empty certID or workspaceID")
        }
        guard !tubeID.isEmpty else {
            throw TubesSpikeError.wildcardTubeForbidden
        }
        guard (permissions.rawValue & ~TubePermissions.knownMask) == 0 else {
            throw TubesSpikeError.unknownPermissionBits
        }
        let preimage = canonicalPreimage(
            version: "1",
            certID: certID,
            workspaceID: workspaceID,
            tubeID: tubeID,
            humanIdentityPub: humanIdentityPub,
            aiIdentityPub: aiIdentity.publicKeyData,
            aiDHPub: aiDHPub,
            aiKEMPub: aiKEMPub,
            permissionsRaw: permissions.rawValue,
            notBefore: notBefore,
            activeUntil: activeUntil,
            certEpoch: certEpoch
        )
        let aiSig = try aiIdentity.sign(preimage)
        return CosignedKeyRequest(
            certID: certID,
            workspaceID: workspaceID,
            tubeID: tubeID,
            humanIdentityPub: humanIdentityPub,
            aiIdentityPub: aiIdentity.publicKeyData,
            aiDHPub: aiDHPub,
            aiKEMPub: aiKEMPub,
            permissions: permissions,
            notBefore: notBefore,
            activeUntil: activeUntil,
            certEpoch: certEpoch,
            aiSignature: aiSig
        )
    }

    /// Step 2 (Human side): Human verifies AI's request, refuses `.createTube` unless
    /// explicitly allowed by policy, and cosigns with `H_id`.
    public static func cosign(
        request: CosignedKeyRequest,
        humanIdentity: PQRCIdentity,
        allowTubeCreation: Bool = false
    ) throws -> CosignedKeyCert {
        guard request.version == "1", !request.certID.isEmpty, !request.workspaceID.isEmpty else {
            throw TubesSpikeError.malformedInput("malformed cert request")
        }
        guard !request.tubeID.isEmpty else {
            throw TubesSpikeError.wildcardTubeForbidden
        }
        guard (request.permissionsRaw & ~TubePermissions.knownMask) == 0 else {
            throw TubesSpikeError.unknownPermissionBits
        }
        guard request.humanIdentityPub == humanIdentity.publicKeyData else {
            throw TubesSpikeError.unauthorizedHumanSigner
        }
        if !allowTubeCreation && request.permissions.contains(.createTube) {
            throw TubesSpikeError.aiCannotCreateTube
        }
        guard request.notBefore <= request.activeUntil else {
            throw TubesSpikeError.malformedInput("inverted validity window")
        }
        guard (try? Curve25519.KeyAgreement.PublicKey(rawRepresentation: request.aiDHPub)) != nil,
              (try? MLKEM768.PublicKey(rawRepresentation: request.aiKEMPub)) != nil
        else {
            throw TubesSpikeError.malformedInput("invalid AI public keys")
        }

        let preimage = canonicalPreimage(
            version: request.version,
            certID: request.certID,
            workspaceID: request.workspaceID,
            tubeID: request.tubeID,
            humanIdentityPub: request.humanIdentityPub,
            aiIdentityPub: request.aiIdentityPub,
            aiDHPub: request.aiDHPub,
            aiKEMPub: request.aiKEMPub,
            permissionsRaw: request.permissionsRaw,
            notBefore: request.notBefore,
            activeUntil: request.activeUntil,
            certEpoch: request.certEpoch
        )
        guard PQRCIdentity.verify(
            signature: request.aiSignature,
            message: preimage,
            publicKey: request.aiIdentityPub
        ) else {
            throw TubesSpikeError.invalidAICosignature
        }
        let humanSig = try humanIdentity.sign(preimage)
        return CosignedKeyCert(
            version: request.version,
            certID: request.certID,
            workspaceID: request.workspaceID,
            tubeID: request.tubeID,
            humanIdentityPub: request.humanIdentityPub,
            aiIdentityPub: request.aiIdentityPub,
            aiDHPub: request.aiDHPub,
            aiKEMPub: request.aiKEMPub,
            permissions: request.permissions,
            notBefore: request.notBefore,
            activeUntil: request.activeUntil,
            certEpoch: request.certEpoch,
            aiSignature: request.aiSignature,
            humanSignature: humanSig
        )
    }
}

/// Only constructible via `CosignedCertVerifier.verify(...)`.
public struct VerifiedCosignedCert: Equatable, Sendable {
    public let cert: CosignedKeyCert

    fileprivate init(_ cert: CosignedKeyCert) {
        self.cert = cert
    }
}

public enum CosignedCertVerifier {
    public static func verify(
        _ cert: CosignedKeyCert,
        expectedWorkspaceID: String,
        expectedTubeID: String,
        workspaceHumans: Set<Data>,
        revokedCertIDs: Set<String> = [],
        minEpochByAI: [Data: UInt64] = [:],
        now: Int64
    ) throws -> VerifiedCosignedCert {
        guard cert.version == "1", !cert.certID.isEmpty else {
            throw TubesSpikeError.malformedInput("bad version or certID")
        }
        guard !cert.tubeID.isEmpty else {
            throw TubesSpikeError.wildcardTubeForbidden
        }
        guard cert.workspaceID == expectedWorkspaceID, cert.tubeID == expectedTubeID else {
            throw TubesSpikeError.permissionDenied("scope mismatch")
        }
        guard (cert.permissionsRaw & ~TubePermissions.knownMask) == 0 else {
            throw TubesSpikeError.unknownPermissionBits
        }
        guard workspaceHumans.contains(cert.humanIdentityPub) else {
            throw TubesSpikeError.unauthorizedHumanSigner
        }
        guard !revokedCertIDs.contains(cert.certID) else {
            throw TubesSpikeError.certRevoked
        }
        if let minEpoch = minEpochByAI[cert.aiIdentityPub], cert.certEpoch < minEpoch {
            throw TubesSpikeError.certRevoked
        }
        guard cert.notBefore <= cert.activeUntil else {
            throw TubesSpikeError.malformedInput("inverted validity window")
        }
        guard now >= cert.notBefore else {
            throw TubesSpikeError.certNotYetValid
        }
        guard now <= cert.activeUntil else {
            throw TubesSpikeError.certExpired
        }
        guard cert.humanIdentityPub.count == 32,
              cert.aiIdentityPub.count == 32,
              (try? Curve25519.KeyAgreement.PublicKey(rawRepresentation: cert.aiDHPub)) != nil,
              (try? MLKEM768.PublicKey(rawRepresentation: cert.aiKEMPub)) != nil
        else {
            throw TubesSpikeError.malformedInput("bad key format")
        }

        let preimage = cert.preimage
        guard PQRCIdentity.verify(
            signature: cert.aiSignature,
            message: preimage,
            publicKey: cert.aiIdentityPub
        ) else {
            throw TubesSpikeError.invalidAICosignature
        }
        guard PQRCIdentity.verify(
            signature: cert.humanSignature,
            message: preimage,
            publicKey: cert.humanIdentityPub
        ) else {
            throw TubesSpikeError.invalidHumanCosignature
        }
        return VerifiedCosignedCert(cert)
    }
}
