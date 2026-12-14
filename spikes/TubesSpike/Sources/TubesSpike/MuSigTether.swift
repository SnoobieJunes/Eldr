// SPDX-License-Identifier: Apache-2.0
import Crypto
import Foundation
import P256K
import PQRCCore
import PQRCNostr

/// Policy checked by the human cosigner BEFORE contributing a MuSig2 nonce or
/// partial signature for an AI's proposed Nostr event.
public struct MuSigTetherPolicy: Sendable {
    public let allowedKinds: Set<Int>
    public let allowedRecipientPTags: Set<String>?
    public let activeUntil: Int64

    public init(
        allowedKinds: Set<Int> = [1, 9, 13, 1059, 22242],
        allowedRecipientPTags: Set<String>? = nil,
        activeUntil: Int64
    ) {
        self.allowedKinds = allowedKinds
        self.allowedRecipientPTags = allowedRecipientPTags
        self.activeUntil = activeUntil
    }

    public func validate(_ event: NostrEvent, now: Int64) throws {
        guard now <= activeUntil else {
            throw TubesSpikeError.certExpired
        }
        // Explicitly block group/channel creation kinds (NIP-29 9007, 9008, etc.)
        // and any kind not explicitly allowed.
        guard allowedKinds.contains(event.kind) else {
            throw TubesSpikeError.policyRejected("kind \(event.kind) forbidden for AI")
        }
        if let allowedPTags = allowedRecipientPTags {
            for tag in event.tags where tag.count >= 2 && tag[0] == "p" {
                guard allowedPTags.contains(tag[1]) else {
                    throw TubesSpikeError.policyRejected("recipient \(tag[1]) not allowed")
                }
            }
        }
    }
}

/// Serializable aggregate public key descriptor for BIP-327 2-of-2 MuSig2.
/// Sendable across actor boundaries via raw byte representations.
public struct MuSigAggregateDescriptor: Equatable, Sendable {
    public let xonlyBytes: [UInt8]
    public let parity: Bool
    public let keyAggCache: [UInt8]
    public let compressedPubkey: Data

    public var xonlyHex: String { Data(xonlyBytes).hexString }
}

/// Human-side MuSig2 co-signer actor. Holds the per-workspace human secp256k1 key
/// (never shared with the AI), enforces `MuSigTetherPolicy`, and refuses to reuse
/// or leak `SecureNonce`.
public actor HumanMuSigCosigner {
    private let privateKeyData: Data
    private let clock: any Clock

    public init(privateKeyData: Data, clock: any Clock) throws {
        _ = try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData)
        self.privateKeyData = privateKeyData
        self.clock = clock
    }

    public nonisolated func compressedPublicKeyData() throws -> Data {
        try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData).publicKey.dataRepresentation
    }

    /// Runs the complete policy-gated human half of a single 2-of-2 signing round.
    /// Notice `SecureNonce` is created, used once inside `partialSignature`, and
    /// immediately zeroed by `secp256k1_musig_partial_sign` — it never leaves this actor!
    public func cosignEvent(
        _ unsignedEvent: NostrEvent,
        aggregate: MuSigAggregateDescriptor,
        aiPubNonceData: Data,
        policy: MuSigTetherPolicy,
        sessionID: [UInt8]? = nil
    ) throws -> (humanPubNonceData: Data, aggNonceData: Data, humanPartialSig: Data, humanSession: Data) {
        guard unsignedEvent.pubkey == aggregate.xonlyHex else {
            throw TubesSpikeError.policyRejected("event pubkey != aggregate xonly key")
        }
        guard unsignedEvent.hasValidID() else {
            throw TubesSpikeError.malformedInput("invalid event id")
        }
        try policy.validate(unsignedEvent, now: clock.now())

        let key = try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData)
        let digest = SHA256.hash(data: unsignedEvent.canonicalSerialization())
        let msg32 = Array(digest)

        let nonceResult: P256K.MuSig.NonceResult
        if let sessionID {
            nonceResult = try P256K.MuSig.Nonce.generate(
                sessionID: sessionID,
                secretKey: key,
                publicKey: key.publicKey,
                msg32: msg32,
                extraInput32: nil
            )
        } else {
            nonceResult = try P256K.MuSig.Nonce.generate(
                secretKey: key,
                publicKey: key.publicKey,
                msg32: msg32
            )
        }

        let aiPubNonce = try P256K.Schnorr.Nonce(dataRepresentation: aiPubNonceData)
        let aggNonce = try P256K.MuSig.Nonce(aggregating: [nonceResult.pubnonce, aiPubNonce])
        let xonlyAgg = P256K.MuSig.XonlyKey(
            dataRepresentation: aggregate.xonlyBytes,
            keyParity: aggregate.parity ? 1 : 0,
            cache: aggregate.keyAggCache
        )

        let partial = try key.partialSignature(
            for: digest,
            pubnonce: nonceResult.pubnonce,
            secureNonce: nonceResult.secnonce,
            publicNonceAggregate: aggNonce,
            xonlyKeyAggregate: xonlyAgg
        )
        return (
            nonceResult.pubnonce.dataRepresentation,
            aggNonce.dataRepresentation,
            partial.dataRepresentation,
            partial.session
        )
    }

    /// Adversarial helper: human alone tries to sign an event targeting `aggregate.xonlyHex`
    /// without the AI's partial signature. Must NEVER verify under `aggregate.xonlyHex`.
    public func attemptHumanSoloSign(_ unsignedEvent: NostrEvent, aggregate: MuSigAggregateDescriptor) throws -> NostrEvent {
        let key = try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData)
        var event = unsignedEvent
        event.pubkey = aggregate.xonlyHex
        event.id = event.computedID()
        guard let idData = Data(hexString: event.id) else {
            throw TubesSpikeError.malformedInput("bad id")
        }
        var msg = [UInt8](idData)
        let sig = try key.signature(message: &msg, auxiliaryRand: nil)
        event.sig = sig.dataRepresentation.hexString
        return event
    }
}

/// AI-side MuSig2 participant actor. Holds ONLY its own secp256k1 key half.
/// Mathematically incapable of producing a valid BIP-340 signature for `aggregate.xonlyHex`
/// without `HumanMuSigCosigner`'s live cooperation.
public actor AIMuSigParticipant {
    private let privateKeyData: Data

    public init(privateKeyData: Data) throws {
        _ = try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData)
        self.privateKeyData = privateKeyData
    }

    public nonisolated func compressedPublicKeyData() throws -> Data {
        try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData).publicKey.dataRepresentation
    }

    /// Executes a full 2-of-2 MuSig2 signing ceremony against `humanCosigner`.
    /// Note: in a real transport, Round 1 sends `(event, aiPubNonce)` to human, human returns
    /// `(humanPubNonce, humanPartialSig)` after verifying policy, then AI finishes its partial
    /// sig and aggregates! Here we model the exact two-round protocol state cleanly.
    public func signEventWithCosigner(
        _ unsignedEvent: NostrEvent,
        aggregate: MuSigAggregateDescriptor,
        humanCosigner: HumanMuSigCosigner,
        policy: MuSigTetherPolicy
    ) async throws -> NostrEvent {
        let key = try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData)
        var event = unsignedEvent
        event.pubkey = aggregate.xonlyHex
        event.id = event.computedID()

        let digest = SHA256.hash(data: event.canonicalSerialization())
        let msg32 = Array(digest)
        let aiNonceResult = try P256K.MuSig.Nonce.generate(
            secretKey: key,
            publicKey: key.publicKey,
            msg32: msg32
        )

        let (humanPubNonceData, aggNonceData, humanPartialData, humanSessionData) = try await humanCosigner.cosignEvent(
            event,
            aggregate: aggregate,
            aiPubNonceData: aiNonceResult.pubnonce.dataRepresentation,
            policy: policy
        )

        _ = humanPubNonceData
        let aggNonce = try P256K.MuSig.Nonce(dataRepresentation: aggNonceData)
        let xonlyAgg = P256K.MuSig.XonlyKey(
            dataRepresentation: aggregate.xonlyBytes,
            keyParity: aggregate.parity ? 1 : 0,
            cache: aggregate.keyAggCache
        )
        let aiPartial = try key.partialSignature(
            for: digest,
            pubnonce: aiNonceResult.pubnonce,
            secureNonce: aiNonceResult.secnonce,
            publicNonceAggregate: aggNonce,
            xonlyKeyAggregate: xonlyAgg
        )

        let humanPartial = try P256K.Schnorr.PartialSignature(
            dataRepresentation: humanPartialData,
            session: humanSessionData
        )
        let aggSig = try P256K.MuSig.aggregateSignatures([humanPartial, aiPartial])
        var signed = event
        signed.sig = aggSig.dataRepresentation.hexString

        guard NostrKeypair.verify(signed) else {
            throw TubesSpikeError.muSigSigningFailed
        }
        return signed
    }

    /// Adversarial helper: AI attempts to sign an event targeting `aggregate.xonlyHex` ALONE
    /// (without human partial sig). Must NEVER pass `NostrKeypair.verify`.
    public func attemptRogueSoloSign(_ unsignedEvent: NostrEvent, aggregate: MuSigAggregateDescriptor) throws -> NostrEvent {
        let key = try P256K.Schnorr.PrivateKey(dataRepresentation: privateKeyData)
        var event = unsignedEvent
        event.pubkey = aggregate.xonlyHex
        event.id = event.computedID()
        guard let idData = Data(hexString: event.id) else {
            throw TubesSpikeError.malformedInput("bad id")
        }
        var msg = [UInt8](idData)
        let sig = try key.signature(message: &msg, auxiliaryRand: nil)
        event.sig = sig.dataRepresentation.hexString
        return event
    }
}

public enum MuSigTether {
    public static func aggregateKey(
        humanCompressedPub: Data,
        aiCompressedPub: Data
    ) throws -> MuSigAggregateDescriptor {
        let hPub = try P256K.Schnorr.PublicKey(dataRepresentation: humanCompressedPub, format: .compressed)
        let aPub = try P256K.Schnorr.PublicKey(dataRepresentation: aiCompressedPub, format: .compressed)
        let agg = try P256K.MuSig.aggregate([hPub, aPub])
        let xonly = agg.xonly
        return MuSigAggregateDescriptor(
            xonlyBytes: xonly.bytes,
            parity: xonly.parity,
            keyAggCache: Array(xonly.cache),
            compressedPubkey: agg.dataRepresentation
        )
    }
}
