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
}

public struct LeadCustomValueIn: Codable, Sendable, Equatable {
    public let fieldId: UUID
    public let key: String
    public let value: String?
    public init(fieldId: UUID, key: String, value: String?) {
        self.fieldId = fieldId
        self.key = key
        self.value = value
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
public struct LeadPatch: Codable, Sendable, Equatable {
    public var email: String?
    public var firstName: String?
    public var lastName: String?
    public var company: String?
    public var jobTitle: String?
    public var phoneRaw: String?
    public var country: String?
    public var notes: String?
    public var hotFlag: Bool?
    public var needsReview: Bool?

    public init(
        email: String? = nil, firstName: String? = nil, lastName: String? = nil,
        company: String? = nil, jobTitle: String? = nil, phoneRaw: String? = nil,
        country: String? = nil, notes: String? = nil, hotFlag: Bool? = nil, needsReview: Bool? = nil
    ) {
        self.email = email; self.firstName = firstName; self.lastName = lastName
        self.company = company; self.jobTitle = jobTitle; self.phoneRaw = phoneRaw
        self.country = country; self.notes = notes; self.hotFlag = hotFlag
        self.needsReview = needsReview
    }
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

public struct LeadOut: Codable, Sendable, Equatable, Identifiable {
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
}
