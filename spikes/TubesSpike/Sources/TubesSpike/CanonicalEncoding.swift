// SPDX-License-Identifier: Apache-2.0
import Foundation

/// Length-prefixed canonical byte builder.
///
/// Prevents delimiter-collision and scope-transplant attacks (the exact class
/// of bug caught in `StandingGrant.swift`) across every signed preimage, KDF
/// context string, and AEAD associated data buffer in the spike.
public struct CanonicalBuilder: Sendable {
    public private(set) var data = Data()

    public init(domain: String) {
        data.append(Data(domain.utf8))
    }

    public mutating func append(_ bytes: Data) {
        data.append(Data(uint32BE: UInt32(bytes.count)))
        data.append(bytes)
    }

    public mutating func append(_ string: String) {
        let utf8 = Data(string.utf8)
        data.append(Data(uint32BE: UInt32(utf8.count)))
        data.append(utf8)
    }

    public mutating func appendUInt32(_ value: UInt32) {
        data.append(Data(uint32BE: value))
    }

    public mutating func appendUInt64(_ value: UInt64) {
        data.append(Data(uint64BE: value))
    }

    public mutating func appendInt64(_ value: Int64) {
        data.append(Data(int64BE: value))
    }
}

public enum TubesSpikeError: Error, Equatable, Sendable {
    case malformedInput(String)
    case invalidSignature
    case invalidHumanCosignature
    case invalidAICosignature
    case unauthorizedHumanSigner
    case certExpired
    case certNotYetValid
    case certRevoked
    case unknownPermissionBits
    case wildcardTubeForbidden
    case permissionDenied(String)
    case aiCannotCreateTube
    case humanOmittedFromWorkspaceTube
    case aiNotAllowedInHumanVault
    case unknownTube(String)
    case unknownEpoch(UInt64)
    case missingSenderChain
    case duplicateOrReplayedMessage
    case skippedLimitExceeded
    case decryptionFailed
    case invalidParticipantRole
    case muSigAggregationFailed
    case muSigNonceGenerationFailed
    case muSigSigningFailed
    case policyRejected(String)
}
