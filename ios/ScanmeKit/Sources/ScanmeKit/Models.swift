import Foundation

// DTOs mirroring the backend /v1 contract (BUILD_PLAN §19/§20). JSON is snake_case;
// decoding/encoding uses convert*SnakeCase, so Swift properties stay camelCase.
// Timestamps are kept as ISO-8601 strings here — the app layer formats them for display.

public struct TokenResponse: Codable, Sendable, Equatable {
    public let accessToken: String
    public let refreshToken: String
    public let tokenType: String
    public let expiresIn: Int
}

/// What a client needs to start an OIDC authorization-code + PKCE flow. No secrets.
public struct OIDCPublicConfig: Codable, Sendable, Equatable {
    public let issuer: String
    public let clientId: String
    public let authorizationEndpoint: String
    public let redirectUri: String
    public let scopes: [String]

    public init(issuer: String, clientId: String, authorizationEndpoint: String, redirectUri: String, scopes: [String]) {
        self.issuer = issuer
        self.clientId = clientId
        self.authorizationEndpoint = authorizationEndpoint
        self.redirectUri = redirectUri
        self.scopes = scopes
    }
}

/// Which sign-in methods this deployment offers. The sign-in screen renders from it, so the
/// build carries no identity-provider configuration.
public struct AuthConfigResponse: Codable, Sendable, Equatable {
    public let orgName: String
    public let privacyPolicyUrl: String?
    public let emailOtp: Bool
    public let devBypass: Bool
    public let oidc: OIDCPublicConfig?

    public init(orgName: String, privacyPolicyUrl: String?, emailOtp: Bool, devBypass: Bool, oidc: OIDCPublicConfig?) {
        self.orgName = orgName
        self.privacyPolicyUrl = privacyPolicyUrl
        self.emailOtp = emailOtp
        self.devBypass = devBypass
        self.oidc = oidc
    }
}

public struct MeResponse: Codable, Sendable, Equatable {
    public let id: UUID
    public let email: String
    public let fullName: String?
    public let role: String
    public let orgName: String
}

/// Effective company settings (GET /v1/company). `revision` 0 means nothing has been saved yet
/// and the values are the deployment's environment defaults. Owners/admins edit them in the
/// management portal; the app only reads them and keeps the last copy for offline use.
public struct CompanyOut: Codable, Sendable, Equatable {
    public let displayName: String
    public let privacyPolicyUrl: String?
    public let supportEmail: String?
    public let defaultTimezone: String
    public let defaultLeaderboardEnabled: Bool
    public let revision: Int
    public let updatedAt: String?

    public init(
        displayName: String, privacyPolicyUrl: String?, supportEmail: String?, defaultTimezone: String,
        defaultLeaderboardEnabled: Bool, revision: Int, updatedAt: String?
    ) {
        self.displayName = displayName
        self.privacyPolicyUrl = privacyPolicyUrl
        self.supportEmail = supportEmail
        self.defaultTimezone = defaultTimezone
        self.defaultLeaderboardEnabled = defaultLeaderboardEnabled
        self.revision = revision
        self.updatedAt = updatedAt
    }
}

/// Admins and the owner manage the team and the events; members capture.
public enum Role {
    public static func isAdmin(_ role: String?) -> Bool {
        role == "admin" || role == "owner"
    }
}

/// The custom-field types the capture form knows how to render.
public enum CustomFieldType: String, CaseIterable, Sendable, Identifiable {
    case text, number, boolean
    case singleSelect = "single_select"
    case multiSelect = "multi_select"

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .text: "Text"
        case .number: "Number"
        case .boolean: "Yes / no"
        case .singleSelect: "Choose one"
        case .multiSelect: "Choose many"
        }
    }

    public var hasOptions: Bool { self == .singleSelect || self == .multiSelect }
}

public enum CustomFieldKey {
    /// A stable key from a human label: lowercase ASCII words joined by underscores, at most 80
    /// characters ("Budget (USD)" -> "budget_usd"). Exports and the leaderboard read this key.
    public static func slug(_ label: String) -> String {
        let folded = label.folding(options: [.diacriticInsensitive, .caseInsensitive], locale: nil).lowercased()
        var out = ""
        var pendingSeparator = false
        for ch in folded {
            if ch.isASCII, ch.isLetter || ch.isNumber {
                if pendingSeparator, !out.isEmpty { out.append("_") }
                pendingSeparator = false
                out.append(ch)
            } else {
                pendingSeparator = true
            }
        }
        return String(out.prefix(80))
    }
}

public struct CustomFieldOut: Codable, Sendable, Equatable, Identifiable {
    public let id: UUID
    public let key: String
    public let label: String
    public let fieldType: String
    public let options: [String]?
    public let required: Bool
    public let scope: String
    public let sortOrder: Int
}

public struct EventOut: Codable, Sendable, Equatable, Hashable, Identifiable {
    public let id: UUID
    public let name: String
    public let timezone: String
    public let startsAt: String
    public let endsAt: String?
    public let location: String?
    public let status: String
    public let consentBasis: String
    public let noticeVersion: String
    public let createdBy: UUID
    public let createdAt: String
    public var description: String? = nil
    public var campaignName: String? = nil
}

/// A partial event update (admins). Only the fields set here are sent; the server keeps the rest.
/// Optional fields distinguish omission (keep) from explicit null (clear).
public struct EventPatch: Encodable, Sendable, Equatable {
    public var name: String?
    public var timezone: String?
    public var startsAt: String?
    public var endsAt: Patch<String> = .unset
    public var location: Patch<String> = .unset
    public var description: Patch<String> = .unset
    public var campaignName: Patch<String> = .unset
    public var status: String?

    public init(
        name: String? = nil, timezone: String? = nil, startsAt: String? = nil, endsAt: Patch<String> = .unset,
        location: Patch<String> = .unset, status: String? = nil,
        description: Patch<String> = .unset, campaignName: Patch<String> = .unset
    ) {
        self.name = name
        self.timezone = timezone
        self.startsAt = startsAt
        self.endsAt = endsAt
        self.location = location
        self.description = description
        self.campaignName = campaignName
        self.status = status
    }

    public var isEmpty: Bool {
        name == nil && timezone == nil && startsAt == nil && !endsAt.isSet && !location.isSet
            && !description.isSet && !campaignName.isSet && status == nil
    }

    enum CodingKeys: String, CodingKey { case name, timezone, startsAt, endsAt, location, description, campaignName, status }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encodeIfPresent(name, forKey: .name)
        try c.encodeIfPresent(timezone, forKey: .timezone)
        try c.encodeIfPresent(startsAt, forKey: .startsAt)
        for (key, patch) in [(CodingKeys.endsAt, endsAt), (.location, location), (.description, description), (.campaignName, campaignName)] {
            if case .set(let value) = patch {
                if let value { try c.encode(value, forKey: key) } else { try c.encodeNil(forKey: key) }
            }
        }
        try c.encodeIfPresent(status, forKey: .status)
    }
}

public struct EventDetail: Codable, Sendable, Equatable, Identifiable {
    public let id: UUID
    public let name: String
    public let timezone: String
    public let startsAt: String
    public let endsAt: String?
    public let location: String?
    public let status: String
    public let consentBasis: String
    public let noticeVersion: String
    public let createdBy: UUID
    public let createdAt: String
    public let customFields: [CustomFieldOut]
    public var description: String? = nil
    public var campaignName: String? = nil
}

/// Any JSON value. Custom-field answers are `Any` on the server (a teammate's client may send a
/// number or a bool), so decoding must not fail on a value this app would never produce.
public enum JSONValue: Codable, Sendable, Equatable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case array([JSONValue])
    case object([String: JSONValue])
    case null

    public init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null }
        else if let v = try? c.decode(Bool.self) { self = .bool(v) }
        else if let v = try? c.decode(Double.self) { self = .number(v) }
        else if let v = try? c.decode(String.self) { self = .string(v) }
        else if let v = try? c.decode([JSONValue].self) { self = .array(v) }
        else { self = .object(try c.decode([String: JSONValue].self)) }
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .string(let v): try c.encode(v)
        case .number(let v): try c.encode(v)
        case .bool(let v): try c.encode(v)
        case .array(let v): try c.encode(v)
        case .object(let v): try c.encode(v)
        case .null: try c.encodeNil()
        }
    }

    /// The value as the UI shows it; nil for JSON null.
    public var displayString: String? {
        switch self {
        case .string(let v): return v
        case .number(let v): return v == v.rounded() ? String(Int(v)) : String(v)
        case .bool(let v): return v ? "true" : "false"
        case .array(let v): return v.compactMap(\.displayString).joined(separator: ", ")
        case .object: return nil
        case .null: return nil
        }
    }
}

public struct LeadCustomValueIn: Codable, Sendable, Equatable {
    public let fieldId: UUID
    public let key: String
    public let value: JSONValue?
    public init(fieldId: UUID, key: String, value: JSONValue?) {
        self.fieldId = fieldId
        self.key = key
        self.value = value
    }
    /// What this app's own custom-field UI produces: text.
    public init(fieldId: UUID, key: String, value: String?) {
        self.init(fieldId: fieldId, key: key, value: value.map(JSONValue.string))
    }
}

/// Request body for lead ingest. `clientUuid` is both the stable id and the Idempotency-Key.
public struct LeadCreate: Codable, Sendable, Equatable {
    public var clientUuid: UUID
    public var capturedAt: String
    public var sourceType: String
    public var email: String?
    public var firstName: String?
    public var lastName: String?
    public var fullNameRaw: String?
    public var company: String?
    public var jobTitle: String?
    public var phoneRaw: String?
    public var country: String?
    public var linkedinUrl: String?
    public var notes: String?
    public var hotFlag: Bool
    public var badgeRawPayload: String?
    public var badgeSymbology: String?
    public var imageObjectKey: String?
    public var optedIn: Bool
    public var customValues: [LeadCustomValueIn]

    public init(
        clientUuid: UUID = UUID(),
        capturedAt: String,
        sourceType: String = "manual",
        email: String? = nil,
        firstName: String? = nil,
        lastName: String? = nil,
        fullNameRaw: String? = nil,
        company: String? = nil,
        jobTitle: String? = nil,
        phoneRaw: String? = nil,
        country: String? = nil,
        linkedinUrl: String? = nil,
        notes: String? = nil,
        hotFlag: Bool = false,
        badgeRawPayload: String? = nil,
        badgeSymbology: String? = nil,
        imageObjectKey: String? = nil,
        optedIn: Bool = false,
        customValues: [LeadCustomValueIn] = []
    ) {
        self.clientUuid = clientUuid
        self.capturedAt = capturedAt
        self.sourceType = sourceType
        self.email = email
        self.firstName = firstName
        self.lastName = lastName
        self.fullNameRaw = fullNameRaw
        self.company = company
        self.jobTitle = jobTitle
        self.phoneRaw = phoneRaw
        self.country = country
        self.linkedinUrl = linkedinUrl
        self.notes = notes
        self.hotFlag = hotFlag
        self.badgeRawPayload = badgeRawPayload
        self.badgeSymbology = badgeSymbology
        self.imageObjectKey = imageObjectKey
        self.optedIn = optedIn
        self.customValues = customValues
    }
}

/// Partial update for a lead (rep reviewing/correcting an extracted lead). nil fields are
/// omitted by the encoder, so only the values the rep set are sent (`exclude_unset` on the
/// server) — filling missing fields without clobbering others.
/// One field of a patch: left alone, or set to a value (nil = clear it on the server).
public enum Patch<Value: Encodable & Sendable & Equatable>: Sendable, Equatable {
    case unset
    case set(Value?)

    public var isSet: Bool {
        if case .set = self { return true }
        return false
    }
}

/// A field-level lead edit. Only fields that were `.set` are encoded, and a `.set(nil)` encodes
/// an explicit JSON null, so the server clears that one field and leaves every other field, and
/// every other rep's edits, untouched.
public struct LeadPatch: Encodable, Sendable, Equatable {
    public var email: Patch<String> = .unset
    public var firstName: Patch<String> = .unset
    public var lastName: Patch<String> = .unset
    public var company: Patch<String> = .unset
    public var jobTitle: Patch<String> = .unset
    public var phoneRaw: Patch<String> = .unset
    public var country: Patch<String> = .unset
    public var linkedinUrl: Patch<String> = .unset
    public var notes: Patch<String> = .unset
    public var hotFlag: Patch<Bool> = .unset
    public var needsReview: Patch<Bool> = .unset
    public var customValues: Patch<[LeadCustomValueIn]> = .unset

    public init() {}

    enum CodingKeys: String, CodingKey {
        case email, firstName, lastName, company, jobTitle, phoneRaw, country, linkedinUrl, notes
        case hotFlag, needsReview, customValues
    }

    public var isEmpty: Bool {
        ![email.isSet, firstName.isSet, lastName.isSet, company.isSet, jobTitle.isSet, phoneRaw.isSet,
          country.isSet, linkedinUrl.isSet, notes.isSet, hotFlag.isSet, needsReview.isSet,
          customValues.isSet].contains(true)
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try Self.put(email, .email, &c)
        try Self.put(firstName, .firstName, &c)
        try Self.put(lastName, .lastName, &c)
        try Self.put(company, .company, &c)
        try Self.put(jobTitle, .jobTitle, &c)
        try Self.put(phoneRaw, .phoneRaw, &c)
        try Self.put(country, .country, &c)
        try Self.put(linkedinUrl, .linkedinUrl, &c)
        try Self.put(notes, .notes, &c)
        try Self.put(hotFlag, .hotFlag, &c)
        try Self.put(needsReview, .needsReview, &c)
        try Self.put(customValues, .customValues, &c)
    }

    private static func put<V: Encodable>(
        _ field: Patch<V>, _ key: CodingKeys, _ c: inout KeyedEncodingContainer<CodingKeys>
    ) throws {
        guard case .set(let value) = field else { return }
        if let value { try c.encode(value, forKey: key) } else { try c.encodeNil(forKey: key) }
    }
}

/// A lead field a rep can edit, named by its server (PATCH) key. One list, so the edit screen,
/// the local record, and the patch builder cannot drift apart on a string.
public enum LeadField: String, Sendable, CaseIterable, Codable {
    case email
    case firstName = "first_name"
    case lastName = "last_name"
    case company
    case jobTitle = "job_title"
    case phoneRaw = "phone_raw"
    case country
    case linkedinUrl = "linkedin_url"
    case notes
    case hotFlag = "hot_flag"
    case needsReview = "needs_review"
    case customValues = "custom_values"
}

public extension LeadPatch {
    /// The PATCH for a locally edited lead: exactly the fields in `dirty`, with their current
    /// values, so a teammate's concurrent edits to other fields survive. A cleared field is sent
    /// as an explicit null. `needsReview` lives outside the ingest DTO, so it is passed alone.
    init(_ lead: LeadCreate, needsReview: Bool, dirty: Set<LeadField>) {
        self.init()
        for field in dirty {
            switch field {
            case .email: email = .set(lead.email)
            case .firstName: firstName = .set(lead.firstName)
            case .lastName: lastName = .set(lead.lastName)
            case .company: company = .set(lead.company)
            case .jobTitle: jobTitle = .set(lead.jobTitle)
            case .phoneRaw: phoneRaw = .set(lead.phoneRaw)
            case .country: country = .set(lead.country)
            case .linkedinUrl: linkedinUrl = .set(lead.linkedinUrl)
            case .notes: notes = .set(lead.notes)
            case .hotFlag: hotFlag = .set(lead.hotFlag)
            case .needsReview: self.needsReview = .set(needsReview)
            case .customValues: customValues = .set(lead.customValues)
            }
        }
    }

    /// Of `fields`, the ones whose value is the same in both snapshots: what a finished PATCH may
    /// mark clean. A field the rep changed again while the request was in flight stays dirty.
    static func unchanged(
        _ fields: Set<LeadField>, before: LeadCreate, beforeNeedsReview: Bool,
        after: LeadCreate, afterNeedsReview: Bool
    ) -> Set<LeadField> {
        fields.filter {
            LeadPatch(before, needsReview: beforeNeedsReview, dirty: [$0])
                == LeadPatch(after, needsReview: afterNeedsReview, dirty: [$0])
        }
    }
}

public struct LeadCustomValueOut: Codable, Sendable, Equatable {
    public let fieldId: UUID
    public let key: String
    public let value: JSONValue?
}

// MARK: - Stats & leaderboard (M2, BUILD_PLAN §12/§13)

/// One rep's rollup row — the single source of truth shared by /stats and /leaderboard.
public struct TeammateStat: Codable, Sendable, Equatable, Identifiable {
    public var id: UUID { userId }
    public let userId: UUID
    public let displayName: String
    public let totalLeads: Int
    public let scorableLeads: Int
    public let leadsWithNotes: Int
    public let hotLeads: Int
    public let leadsWithCustomFields: Int
    public let score: Int
    public let noteRate: Double?
}

public struct LeadsOverTimeBucket: Codable, Sendable, Equatable, Identifiable {
    public var id: String { hour }
    public let hour: String  // event-local hour, ISO-8601 naive (no offset)
    public let count: Int

    /// The hour of day ("23") exactly as the event-local string says. The string has no offset,
    /// so it is read on a fixed UTC calendar: reading it as an instant in the device zone would
    /// move the label by the device's UTC offset.
    public static func hourLabel(_ hour: String) -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.calendar = calendar
        f.timeZone = calendar.timeZone
        f.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        f.isLenient = false
        if let date = f.date(from: hour) {
            return "\(calendar.component(.hour, from: date))"
        }
        // Fallback: take the "HH" out of "...THH:.."
        if let t = hour.split(separator: "T").last, let hh = t.split(separator: ":").first {
            return String(hh)
        }
        return hour
    }
}

public struct EventStatsOut: Codable, Sendable, Equatable {
    public let eventId: UUID
    public let totalLeads: Int
    public let uniqueReps: Int
    public let hotLeads: Int
    public let leadsWithNotes: Int
    public let noteRate: Double?  // nil when there are no leads (undefined, not zero)
    public let leadsOverTime: [LeadsOverTimeBucket]
    public let byTeammate: [TeammateStat]
    public let computedAt: String
}

public struct PersonalStatsOut: Codable, Sendable, Equatable {
    public let eventId: UUID
    public let userId: UUID
    public let myLeads: Int
    public let myLeadsToday: Int
    public let myNotes: Int
    public let myHotLeads: Int
    public let noteRate: Double?
    public let computedAt: String
}

public struct LeaderboardStanding: Codable, Sendable, Equatable, Identifiable {
    public var id: UUID { userId }
    public let rank: Int
    public let userId: UUID
    public let displayName: String
    public let totalLeads: Int
    public let scorableLeads: Int
    public let leadsWithNotes: Int
    public let hotLeads: Int
    public let leadsWithCustomFields: Int
    public let score: Int
    public let noteRate: Double?
}

public struct LeaderboardWeights: Codable, Sendable, Equatable {
    public let scorable: Int
    public let notes: Int
    public let hot: Int
    public let custom: Int
}

public struct LeaderboardResponse: Codable, Sendable, Equatable {
    public let eventId: UUID
    public let enabled: Bool  // the competitive view is per-event toggleable (§13.6)
    public let weights: LeaderboardWeights
    public let myRank: Int?  // the caller's rank on the primary (most-leads) board
    public let mostLeads: [LeaderboardStanding]
    public let bestNotes: [LeaderboardStanding]
    public let mostHot: [LeaderboardStanding]
    public let computedAt: String
}

/// The server's email lookup for a lead captured without one (`LeadOut.enrichment`). The lookup
/// runs only on the server; the app shows what it reports. Decoding never throws: an older or
/// newer server, or a malformed value, must not make the lead list fail. A state this build does
/// not know keeps its raw value and is hidden (`state == nil`).
public struct LeadEnrichment: Codable, Sendable, Equatable {
    public enum State: String, Sendable, CaseIterable {
        case queued, running, done
        case noChange = "no_change"
        case notFound = "not_found"
        case failed, skipped
    }

    public let stateRaw: String
    public let decision: String?
    /// The best candidate. The server sends null for a personal (consumer) address.
    public let email: String?
    public let confidence: Double?
    public let providers: [String]
    public let reason: String?
    /// True when the server wrote `email` to the lead.
    public let written: Bool
    public let simulated: Bool
    public let finishedAt: String?

    public var state: State? { State(rawValue: stateRaw) }
    /// Still queued or running on the server: the app keeps asking until it ends.
    public var isInFlight: Bool { state == .queued || state == .running }

    public init(
        state: String, decision: String? = nil, email: String? = nil, confidence: Double? = nil,
        providers: [String] = [], reason: String? = nil, written: Bool = false, simulated: Bool = false,
        finishedAt: String? = nil
    ) {
        self.stateRaw = state; self.decision = decision; self.email = email; self.confidence = confidence
        self.providers = providers; self.reason = reason; self.written = written; self.simulated = simulated
        self.finishedAt = finishedAt
    }

    enum CodingKeys: String, CodingKey {
        case stateRaw = "state"
        case decision, email, confidence, providers, reason, written, simulated, finishedAt
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else {
            self.init(state: "")
            return
        }
        func string(_ key: CodingKeys) -> String? { try? c.decodeIfPresent(String.self, forKey: key) }
        func bool(_ key: CodingKeys) -> Bool { (try? c.decodeIfPresent(Bool.self, forKey: key)) ?? false }
        let confidence = try? c.decodeIfPresent(Double.self, forKey: .confidence)
        let providers = (try? c.decodeIfPresent([JSONValue].self, forKey: .providers)) ?? []
        self.init(
            state: string(.stateRaw) ?? "", decision: string(.decision), email: string(.email),
            confidence: confidence.flatMap { $0.isFinite ? $0 : nil },
            providers: providers.compactMap { if case .string(let s) = $0 { s } else { nil } },
            reason: string(.reason), written: bool(.written), simulated: bool(.simulated),
            finishedAt: string(.finishedAt)
        )
    }
}

public struct LeadOut: Codable, Sendable, Equatable, Identifiable {
    public var hasCaptureImage: Bool? = nil
    public let id: UUID
    public let clientUuid: UUID
    public let eventId: UUID
    public let capturedBy: UUID
    public let email: String?
    public let firstName: String?
    public let lastName: String?
    public let company: String?
    public let jobTitle: String?
    public let country: String?
    public let notes: String?
    public let hotFlag: Bool
    public let scorable: Bool
    public let sourceType: String
    public let extractionState: String?
    public let needsReview: Bool
    public let consentBasis: String
    public let consentMethod: String
    public let dedupState: String
    public let capturedAt: String
    public let createdAt: String
    // Shared-lead-list fields. Optional so an older server (or the fake) still decodes.
    public var phoneRaw: String? = nil
    public var linkedinUrl: String? = nil
    public var updatedAt: String? = nil
    public var updatedBy: UUID? = nil
    public var capturedByName: String? = nil
    public var updatedByName: String? = nil
    public var customValues: [LeadCustomValueOut]? = nil
    // The server's email lookup for this lead; nil when there is none or the server predates it.
    public var enrichment: LeadEnrichment? = nil

    public init(
        id: UUID, clientUuid: UUID, eventId: UUID, capturedBy: UUID, email: String?, firstName: String?,
        lastName: String?, company: String?, jobTitle: String?, country: String?, notes: String?,
        hotFlag: Bool, scorable: Bool, sourceType: String, extractionState: String?, needsReview: Bool,
        consentBasis: String, consentMethod: String, dedupState: String, capturedAt: String,
        createdAt: String, phoneRaw: String? = nil, linkedinUrl: String? = nil, updatedAt: String? = nil,
        updatedBy: UUID? = nil, capturedByName: String? = nil, updatedByName: String? = nil,
        customValues: [LeadCustomValueOut]? = nil, hasCaptureImage: Bool? = nil,
        enrichment: LeadEnrichment? = nil
    ) {
        self.id = id; self.clientUuid = clientUuid; self.eventId = eventId; self.capturedBy = capturedBy
        self.email = email; self.firstName = firstName; self.lastName = lastName; self.company = company
        self.jobTitle = jobTitle; self.country = country; self.notes = notes; self.hotFlag = hotFlag
        self.scorable = scorable; self.sourceType = sourceType; self.extractionState = extractionState
        self.needsReview = needsReview; self.consentBasis = consentBasis; self.consentMethod = consentMethod
        self.dedupState = dedupState; self.capturedAt = capturedAt; self.createdAt = createdAt
        self.phoneRaw = phoneRaw; self.linkedinUrl = linkedinUrl; self.updatedAt = updatedAt
        self.updatedBy = updatedBy; self.capturedByName = capturedByName; self.updatedByName = updatedByName
        self.customValues = customValues
        self.hasCaptureImage = hasCaptureImage
        self.enrichment = enrichment
    }
}
