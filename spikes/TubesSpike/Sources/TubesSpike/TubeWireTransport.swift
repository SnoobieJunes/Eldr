// SPDX-License-Identifier: Apache-2.0
import Foundation
import PQRCCore
import PQRCNostr

/// Wire transport strategies for carrying encrypted segmented tube envelopes over
/// `NIP-59` gift wraps (`PQRCNostr.GiftWrap`) and `LocalRelaySimulator`.
public enum TubeDeliveryStrategy: String, Sendable {
    /// Emits `kind:1059` wraps directly to every human + every AI admitted to the tube.
    /// Faster for unattended remote AIs, but leaks wrap count to relay observers.
    case directRelayFanOut
    /// Emits `kind:1059` wraps ONLY to Workspace Humans on the public relay;
    /// each human's own client forwards permitted AI-tube envelopes locally to its
    /// own tethered AIs (and never forwards `human_vault`).
    case humanOnlyRelayPlusTetherForward
    /// Emits `kind:1059` wraps to ALL workspace humans + ALL workspace AIs on every
    /// message, sending indistinguishable padded chaff wraps to non-admitted AIs so
    /// even unattended remote AIs cannot leak tube participation via relay burst counts.
    case coverPaddedDirectFanOut
}

public struct WireTelemetryRecord: Equatable, Sendable {
    public let tubeID: String
    public let relayWrapCount: Int
    public let wrapEventSizes: [Int]
    public let cleartextTagNames: Set<String>
    public let observedPTags: [String]
    public let leakedAnyTubeMetadataInTags: Bool
}

public enum TubeWireCodec {
    /// Packages a `TubeCipherEnvelope` into a standard `RumorContent` inside a
    /// `GiftWrap.wrap(...)` (`kind: 1059`). Zero tube IDs, certs, or AI tags touch
    /// outer Nostr event tags. Optionally pads the outer rumor JSON inside `SealCipher`
    /// (`padOuterSeal: true`) to close the 4-byte `sender_role` delta ("identity" vs "agent").
    public static func wrapForRelay(
        envelope: TubeCipherEnvelope,
        senderNostr: NostrKeypair,
        recipientNostrPubkeyHex: String,
        recipientReceivingKey: String? = nil,
        padOuterSeal: Bool = false,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) throws -> NostrEvent {
        let encodedEnvelope = try WireJSON.encoder().encode(envelope)
        // Pad the serialized TubeCipherEnvelope to a fixed PQRCCore Padding bucket
        // so tubeID string length and optional certHash cannot leak through SealCipher.
        let paddedEnvelope = try Padding.pad(encodedEnvelope)
        let rumor = RumorContent(
            type: .message,
            participantType: envelope.participantType,
            senderRole: envelope.participantType == .agent ? .agent : .identity,
            header: nil,
            ciphertext: paddedEnvelope
        )
        if !padOuterSeal {
            return try GiftWrap.wrap(
                rumor: rumor,
                sender: senderNostr,
                recipientNostrPubkey: recipientNostrPubkeyHex,
                fuzzedTimestamp: envelope.fuzzedTimestamp,
                randomSource: randomSource,
                nonceSource: nonceSource,
                recipientReceivingKey: recipientReceivingKey
            )
        }
        return try wrapWithPaddedSeal(
            rumor: rumor,
            sender: senderNostr,
            recipientNostrPubkey: recipientNostrPubkeyHex,
            fuzzedTimestamp: envelope.fuzzedTimestamp,
            recipientReceivingKey: recipientReceivingKey,
            randomSource: randomSource,
            nonceSource: nonceSource
        )
    }

    /// Constructs an opaque cover wrap indistinguishable in outer size and Nostr tags
    /// from a real `TubeCipherEnvelope` wrap (`1024`-byte padded ciphertext bucket).
    public static func wrapCoverForRelay(
        senderNostr: NostrKeypair,
        recipientNostrPubkeyHex: String,
        recipientReceivingKey: String? = nil,
        padOuterSeal: Bool = false,
        fuzzedTimestamp: Int64,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) throws -> NostrEvent {
        let chaff = randomSource.bytes(700)
        let paddedChaff = try Padding.pad(chaff)
        let rumor = RumorContent(
            type: .message,
            participantType: .human,
            senderRole: .identity,
            header: nil,
            ciphertext: paddedChaff
        )
        if !padOuterSeal {
            return try GiftWrap.wrap(
                rumor: rumor,
                sender: senderNostr,
                recipientNostrPubkey: recipientNostrPubkeyHex,
                fuzzedTimestamp: fuzzedTimestamp,
                randomSource: randomSource,
                nonceSource: nonceSource,
                recipientReceivingKey: recipientReceivingKey
            )
        }
        return try wrapWithPaddedSeal(
            rumor: rumor,
            sender: senderNostr,
            recipientNostrPubkey: recipientNostrPubkeyHex,
            fuzzedTimestamp: fuzzedTimestamp,
            recipientReceivingKey: recipientReceivingKey,
            randomSource: randomSource,
            nonceSource: nonceSource
        )
    }

    /// Mirrors `GiftWrap.wrap` while padding `rumorEventJSON` to the next 256-byte boundary
    /// with ASCII whitespace (RFC 8259 valid JSON) before `SealCipher.encrypt`, eliminating
    /// the 4-byte `sender_role` ("identity" vs "agent") size leak while remaining 100%
    /// decodable by stock `GiftWrap.unwrap` without touching frozen v1 gift-wrap vectors.
    private static func wrapWithPaddedSeal(
        rumor: RumorContent,
        sender: NostrKeypair,
        recipientNostrPubkey: String,
        fuzzedTimestamp: Int64,
        recipientReceivingKey: String?,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) throws -> NostrEvent {
        let rumorJSON = try WireJSON.encoder().encode(rumor)
        let rumorEvent = NostrEvent(
            pubkey: sender.publicKeyHex,
            createdAt: fuzzedTimestamp,
            kind: PQRCConstants.rumorEventKind,
            tags: [],
            content: String(decoding: rumorJSON, as: UTF8.self)
        )
        var rumorEventJSON = try WireJSON.encoder().encode(rumorEvent)
        let bucketStep = 256
        let remainder = rumorEventJSON.count % bucketStep
        if remainder != 0 {
            rumorEventJSON.append(Data(repeating: 0x20, count: bucketStep - remainder))
        }
        let sealContent = try SealCipher.encrypt(
            rumorEventJSON,
            privateKey: sender.privateKeyData,
            peerPublicKeyHex: recipientNostrPubkey,
            nonceSource: nonceSource
        )
        let seal = try sender.sign(
            NostrEvent(
                pubkey: sender.publicKeyHex,
                createdAt: fuzzedTimestamp,
                kind: PQRCConstants.sealEventKind,
                tags: [],
                content: sealContent
            ),
            randomSource: randomSource
        )
        let oneTimeKey = try NostrKeypair(randomSource: randomSource)
        let sealJSON = try WireJSON.encoder().encode(seal)
        let wrapContent = try SealCipher.encrypt(
            sealJSON,
            privateKey: oneTimeKey.privateKeyData,
            peerPublicKeyHex: recipientNostrPubkey,
            nonceSource: nonceSource
        )
        let expiration = fuzzedTimestamp + PQRCConstants.expirationWindowSeconds
        let pTag = recipientReceivingKey ?? recipientNostrPubkey
        return try oneTimeKey.sign(
            NostrEvent(
                pubkey: oneTimeKey.publicKeyHex,
                createdAt: fuzzedTimestamp,
                kind: PQRCConstants.giftWrapEventKind,
                tags: [["p", pTag], ["expiration", String(expiration)]],
                content: wrapContent
            ),
            randomSource: randomSource
        )
    }

    public static func unwrapFromRelay(
        _ wrapEvent: NostrEvent,
        recipientNostr: NostrKeypair,
        acceptsReceivingPTag: (String) -> Bool = { _ in false }
    ) throws -> (envelope: TubeCipherEnvelope, senderNostrPubkey: String) {
        let unwrapped = try GiftWrap.unwrap(
            wrapEvent,
            recipient: recipientNostr,
            acceptsReceivingPTag: acceptsReceivingPTag
        )
        guard let paddedBytes = unwrapped.rumor.ciphertext else {
            throw TubesSpikeError.malformedInput("missing ciphertext in rumor")
        }
        let bytes = try Padding.unpad(paddedBytes)
        let envelope = try WireJSON.decoder().decode(TubeCipherEnvelope.self, from: bytes)
        return (envelope, unwrapped.senderNostrPubkey)
    }
}

public enum TubeRelayHarness {
    /// Publishes one tube message to `relay` using the chosen strategy and inspects
    /// the exact relay-visible surface.
    public static func publishTubeMessage(
        envelope: TubeCipherEnvelope,
        strategy: TubeDeliveryStrategy,
        senderNostr: NostrKeypair,
        humanNostrPubkeys: [String],
        admittedAINostrPubkeys: [String],
        receivingPTagsByIdentity: [String: String] = [:],
        padOuterSeal: Bool = false,
        relay: LocalRelaySimulator,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) async throws -> WireTelemetryRecord {
        let realTargets: [String]
        switch strategy {
        case .directRelayFanOut:
            realTargets = humanNostrPubkeys + admittedAINostrPubkeys
        case .humanOnlyRelayPlusTetherForward:
            realTargets = humanNostrPubkeys
        case .coverPaddedDirectFanOut:
            realTargets = humanNostrPubkeys + admittedAINostrPubkeys
        }
        return try await publishSplitTargets(
            envelope: envelope,
            senderNostr: senderNostr,
            realTargets: realTargets,
            coverTargets: [],
            receivingPTagsByIdentity: receivingPTagsByIdentity,
            padOuterSeal: padOuterSeal,
            relay: relay,
            randomSource: randomSource,
            nonceSource: nonceSource
        )
    }

    public static func publishWithCoverFanOut(
        envelope: TubeCipherEnvelope,
        senderNostr: NostrKeypair,
        humanNostrPubkeys: [String],
        admittedAINostrPubkeys: [String],
        allWorkspaceAINostrPubkeys: [String],
        receivingPTagsByIdentity: [String: String] = [:],
        padOuterSeal: Bool = true,
        relay: LocalRelaySimulator,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) async throws -> WireTelemetryRecord {
        let admittedSet = Set(admittedAINostrPubkeys)
        let coverTargets = allWorkspaceAINostrPubkeys.filter { !admittedSet.contains($0) }
        return try await publishSplitTargets(
            envelope: envelope,
            senderNostr: senderNostr,
            realTargets: humanNostrPubkeys + admittedAINostrPubkeys,
            coverTargets: coverTargets,
            receivingPTagsByIdentity: receivingPTagsByIdentity,
            padOuterSeal: padOuterSeal,
            relay: relay,
            randomSource: randomSource,
            nonceSource: nonceSource
        )
    }

    private static func publishSplitTargets(
        envelope: TubeCipherEnvelope,
        senderNostr: NostrKeypair,
        realTargets: [String],
        coverTargets: [String],
        receivingPTagsByIdentity: [String: String],
        padOuterSeal: Bool,
        relay: LocalRelaySimulator,
        randomSource: any RandomSource,
        nonceSource: any NonceSource
    ) async throws -> WireTelemetryRecord {
        let conn = await relay.connect()
        var sizes: [Int] = []
        var tagNames: Set<String> = []
        var pTags: [String] = []
        var leakedMeta = false

        var allWraps: [NostrEvent] = []
        allWraps.reserveCapacity(realTargets.count + coverTargets.count)
        for target in realTargets {
            try allWraps.append(
                TubeWireCodec.wrapForRelay(
                    envelope: envelope,
                    senderNostr: senderNostr,
                    recipientNostrPubkeyHex: target,
                    recipientReceivingKey: receivingPTagsByIdentity[target],
                    padOuterSeal: padOuterSeal,
                    randomSource: randomSource,
                    nonceSource: nonceSource
                )
            )
        }
        for target in coverTargets {
            try allWraps.append(
                TubeWireCodec.wrapCoverForRelay(
                    senderNostr: senderNostr,
                    recipientNostrPubkeyHex: target,
                    recipientReceivingKey: receivingPTagsByIdentity[target],
                    padOuterSeal: padOuterSeal,
                    fuzzedTimestamp: envelope.fuzzedTimestamp,
                    randomSource: randomSource,
                    nonceSource: nonceSource
                )
            )
        }

        for wrap in allWraps {
            let ack = try await conn.publish(wrap)
            guard ack.accepted else {
                throw TubesSpikeError.malformedInput("relay rejected wrap: \(ack.message ?? "unknown")")
            }
            let rawWireBytes = try WireJSON.encoder().encode(wrap).count
            sizes.append(rawWireBytes)
            if let p = wrap.firstTagValue("p") {
                pTags.append(p)
            }
            for tag in wrap.tags where !tag.isEmpty {
                tagNames.insert(tag[0])
                if tag.joined(separator: ":").contains(envelope.tubeID)
                    || tag.joined(separator: ":").contains(envelope.workspaceID)
                    || tag[0] == "agent" || tag[0] == "tube"
                {
                    leakedMeta = true
                }
            }
        }

        return WireTelemetryRecord(
            tubeID: envelope.tubeID,
            relayWrapCount: allWraps.count,
            wrapEventSizes: sizes,
            cleartextTagNames: tagNames,
            observedPTags: pTags,
            leakedAnyTubeMetadataInTags: leakedMeta
        )
    }
}
