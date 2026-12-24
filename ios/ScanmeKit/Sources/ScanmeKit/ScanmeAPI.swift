import Foundation

/// The API surface the app depends on. `APIClient` is the real implementation; `FakeAPI`
/// is an in-memory stand-in for UI tests / SwiftUI previews. Depending on the protocol
/// (not the concrete client) is what lets XCUITest run the post-auth flow with no backend.
public protocol ScanmeAPI: Sendable {
    /// Called when an authorized request ends in a 401 the client could not fix by refreshing:
    /// the session is over. `error.isAccountDisabled` says whether the account was removed.
    func setUnauthorizedHandler(_ handler: (@Sendable (APIError) -> Void)?) async
    func authConfig() async throws -> AuthConfigResponse
    func devSignIn(email: String) async throws -> TokenResponse
    func oidcSignIn(code: String, codeVerifier: String) async throws -> TokenResponse
    func emailStart(email: String) async throws -> EmailStartResponse
    func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse
    func refresh() async throws -> TokenResponse
    func me() async throws -> MeResponse
    /// Company name, support email, privacy link, and new-event defaults set by the admins.
    func company() async throws -> CompanyOut
    func listEvents() async throws -> [EventOut]
    func createEvent(_ event: EventCreate) async throws -> EventOut
    func event(_ id: UUID) async throws -> EventDetail
    func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut
    func patchEvent(_ id: UUID, _ patch: EventPatch) async throws -> EventOut
    func deleteCustomField(eventId: UUID, fieldId: UUID) async throws
    func listUsers() async throws -> [UserOut]
    func patchUser(_ id: UUID, _ patch: UserPatch) async throws -> UserOut
    /// The raw export body (admins and the owner). CSV is email-gated; JSON is complete.
    func exportLeads(eventId: UUID, format: ExportFormat) async throws -> Data
    func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut
    func listLeads(eventId: UUID) async throws -> LeadListResponse
    func lead(_ id: UUID) async throws -> LeadOut
    func leadImage(_ id: UUID) async throws -> Data
    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut
    /// Capturer, admins, and the owner may delete; the server enforces it (403 otherwise).
    func deleteLead(_ id: UUID) async throws
    func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut
    func presignUpload(contentType: String, ext: String) async throws -> UploadResponse
    func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws
    func eventStats(eventId: UUID) async throws -> EventStatsOut
    func myStats(eventId: UUID) async throws -> PersonalStatsOut
    func leaderboard(eventId: UUID) async throws -> LeaderboardResponse
}

extension APIClient: ScanmeAPI {}

/// In-memory ScanmeAPI for UI tests and previews. Deterministic, no network, no auth.
/// Lives in ScanmeKit so it can build DTOs via their internal initializers.
public actor FakeAPI: ScanmeAPI {
    public func leadImage(_ id: UUID) async throws -> Data {
        try checkAuth()
        guard leadsById[id] != nil, let key = imageKeys[id], let data = uploadedImages[key] else {
            throw APIError(status: 404, message: "Captured photo is not available in this demo.")
        }
        return data
    }
    private var imageKeys: [UUID: String] = [:]
    private var uploadedImages: [String: Data] = [:]
    private var expirePhotoUpload: Bool
    public let userId = UUID()
    /// The seeded account's role at launch ("owner" by default; UITEST_ROLE=member exercises the
    /// member views). `currentRole` follows an ownership transfer.
    private let initialRole: String
    private var currentRole: String
    private var users: [UserOut]
    private var events: [EventOut] = []
    private var customFieldsByEvent: [UUID: [CustomFieldOut]] = [:]
    private var leadsByEvent: [UUID: [LeadOut]] = [:]
    private var leadsById: [UUID: LeadOut] = [:]
    // Leads ingested with an image — simulate async vision extraction filling their fields.
    private var extractable: Set<UUID> = []
    /// When each extractable lead's extraction lands; until then it reads as pending.
    private var extractionLandsAt: [UUID: ContinuousClock.Instant] = [:]

    /// Which sign-in methods the fake advertises ("otp", "oidc", "dev"); empty = unreachable server.
    private let authMethods: Set<String>
    /// Teammate simulation for the shared lead list: `.none` (default), `.present` (a lead captured
    /// by another rep exists in every event and is stored like any other, so edits to it persist
    /// across pulls), `.vanishes` (present on the first list call for an event, gone on later
    /// ones: the teammate deleted it), `.vanishesAfter(n)` (present on list calls 1...n for an
    /// event, gone from call n + 1 on), `.joinsAfter(n)` (present, and a second teammate's
    /// capture joins it from list call n + 1 on: a rep capturing at the same time).
    public enum Teammate: Sendable, Equatable { case none, present, vanishes, vanishesAfter(Int), joinsAfter(Int) }
    private let teammate: Teammate
    private var listedEvents: Set<UUID> = []
    private var listCalls: [UUID: Int] = [:]
    private var teammateLeadIds: [UUID: UUID] = [:]
    public static let teammateId = UUID(uuidString: "00000000-0000-0000-0000-0000000000B1")!

    /// Auth faults for the local-data tests. After the first successful ingest every call fails
    /// with a 401 (`account_disabled`: the rep was removed; or a plain expiry) until the next
    /// sign-in, which clears the fault.
    public enum AuthFault: Sendable { case none, disabledAfterFirstLead, expiredAfterFirstLead }
    private let authFault: AuthFault
    private var faultArmed = false
    /// Events cannot be listed (offline at the venue); the app must fall back to its cache.
    private let eventsOffline: Bool
    /// How every ingest fails, so captured leads stay unsynced on the device: `.unavailable` is a
    /// 503, `.unreachable` is a transport error (the server is down while Wi-Fi is up), and
    /// `.rejected` is a 422 the server will keep returning.
    public enum IngestFault: Sendable { case none, unavailable, unreachable, rejected }
    private let ingestFault: IngestFault
    /// The next sign-in belongs to a different account (a shared or handed-over phone).
    private let otherUserOnSignIn: Bool
    /// Extraction finishes as `needs_review` (a required answer is missing or confidence is low),
    /// with the fields still filled, instead of `done`.
    private let extractionNeedsReview: Bool
    /// How long after ingest the simulated extraction lands, so a test can open a lead mid-extraction.
    private let extractionDelay: Duration
    /// While set, simulated extraction stays pending until a file exists at this path, so a test
    /// can open a lead mid-extraction and then release the extraction itself.
    private let extractionReleasePath: String?
    /// The leaderboard has no one on any board, as before an event's first lead.
    private let leaderboardEmpty: Bool
    /// A fourth rep ties Grace on Best Notes, which the server ranks 1, 1, 3, 4.
    private let leaderboardTied: Bool
    /// Photo extraction finds no contact details at all, as the server does for a logo or a mug.
    private let extractionNonBadge: Bool
    /// The server's business dedup: a manual or QR capture whose email is already a primary lead
    /// comes back as that lead, and a photo whose extracted email is taken is stored as a duplicate
    /// (left out of the list, like the server's primary-only list).
    private let dedupByEmail: Bool
    /// Leads over time covers two event-local days with the same hours.
    private let statsMultiDay: Bool
    /// Photo leads that will extract to an email another lead already holds.
    private var duplicateOnExtract: Set<UUID> = []
    /// Team reads that fail, as at a booth whose Wi-Fi comes and goes: after `skip` good reads,
    /// the next `fail` lead-list reads (and, counted apart, `fail` event-stats reads) throw a
    /// network error; later ones succeed. A test taps Retry through the failures to recovery.
    public struct ReadFaults: Sendable, Equatable {
        public let skip: Int, fail: Int
        public init(skip: Int, fail: Int) { self.skip = skip; self.fail = fail }
        func fails(call: Int) -> Bool { call > skip && call <= skip + fail }
    }
    private let readFaults: ReadFaults?
    private var leadListReads = 0
    private var statsReads = 0
    /// The server's email lookup: `.none` (default) runs none; `.written` writes an email both
    /// providers agree on; `.review` finds one candidate the rep must check. It covers the
    /// teammate's lead (then seeded without an email) and every lead ingested with neither an
    /// email nor a photo, and reads as running until `enrichmentDelay` has passed.
    public enum Enrichment: Sendable, Equatable { case none, written, review }
    private let enrichment: Enrichment
    private let enrichmentDelay: Duration
    /// While set, a lookup stays running until a file exists at this path.
    private let enrichmentReleasePath: String?
    /// When each looked-up lead's result lands; the entry goes once the result is stored.
    private var enrichmentLandsAt: [UUID: ContinuousClock.Instant] = [:]
    private var signedInAsOther = false
    private let otherUserId = UUID()

    public init(
        authMethods: Set<String> = ["otp"], teammate: Teammate = .none, role: String = "owner",
        authFault: AuthFault = .none, eventsOffline: Bool = false, ingestFault: IngestFault = .none,
        otherUserOnSignIn: Bool = false, expirePhotoUpload: Bool = false, extractionNeedsReview: Bool = false,
        extractionDelay: Duration = .zero, extractionReleasePath: String? = nil,
        leaderboardEmpty: Bool = false, leaderboardTied: Bool = false, extractionNonBadge: Bool = false, dedupByEmail: Bool = false, statsMultiDay: Bool = false,
        readFaults: ReadFaults? = nil,
        enrichment: Enrichment = .none, enrichmentDelay: Duration = .zero,
        enrichmentReleasePath: String? = nil
    ) {
        self.authMethods = authMethods
        self.teammate = teammate
        self.initialRole = role
        self.currentRole = role
        users = [
            UserOut(id: userId, email: "qa@scanme.app", fullName: "QA Rep", role: role, disabledAt: nil,
                    createdAt: "2026-05-01T09:00:00Z"),
            UserOut(id: Self.graceId, email: "grace@scanme.app", fullName: "Grace Hopper", role: "admin",
                    disabledAt: nil, createdAt: "2026-05-01T09:05:00Z"),
            UserOut(id: Self.alanId, email: "alan@scanme.app", fullName: "Alan Turing", role: "member",
                    disabledAt: nil, createdAt: "2026-05-02T09:00:00Z"),
            UserOut(id: UUID(), email: "dan@scanme.app", fullName: "Dan Former", role: "member",
                    disabledAt: "2026-06-01T12:00:00Z", createdAt: "2026-05-03T09:00:00Z"),
        ]
        self.authFault = authFault
        self.expirePhotoUpload = expirePhotoUpload
        self.eventsOffline = eventsOffline
        self.ingestFault = ingestFault
        self.otherUserOnSignIn = otherUserOnSignIn
        self.extractionNeedsReview = extractionNeedsReview
        self.extractionDelay = extractionDelay
        self.extractionReleasePath = extractionReleasePath
        self.leaderboardEmpty = leaderboardEmpty
        self.leaderboardTied = leaderboardTied
        self.extractionNonBadge = extractionNonBadge
        self.dedupByEmail = dedupByEmail
        self.statsMultiDay = statsMultiDay
        self.readFaults = readFaults
        self.enrichment = enrichment
        self.enrichmentDelay = enrichmentDelay
        self.enrichmentReleasePath = enrichmentReleasePath
    }

    private var onUnauthorized: (@Sendable (APIError) -> Void)?

    public func setUnauthorizedHandler(_ handler: (@Sendable (APIError) -> Void)?) {
        onUnauthorized = handler
    }

    private func checkAuth() throws {
        guard faultArmed else { return }
        let error = APIError(
            status: 401,
            message: authFault == .disabledAfterFirstLead ? APIError.accountDisabledDetail : "token expired"
        )
        onUnauthorized?(error)
        throw error
    }

    public func listUsers() async throws -> [UserOut] {
        guard currentRole == "owner" || currentRole == "admin" else {
            throw APIError(status: 403, message: "admins only")
        }
        return users
    }

    /// The server's rules, so the screen's confirmations and error paths behave as in production.
    public func patchUser(_ id: UUID, _ patch: UserPatch) async throws -> UserOut {
        guard let idx = users.firstIndex(where: { $0.id == id }) else {
            throw APIError(status: 404, message: "user not found")
        }
        var target = users[idx]
        if id == userId { throw APIError(status: 400, message: "you cannot change your own role or deactivate yourself") }
        if target.role == "owner", currentRole != "owner" { throw APIError(status: 403, message: "only the owner can change the owner") }
        if let role = patch.role {
            if role == "owner" {
                guard currentRole == "owner" else { throw APIError(status: 403, message: "only the owner can transfer ownership") }
                guard !target.isDisabled else { throw APIError(status: 400, message: "cannot make a deactivated user the owner") }
                if let me = users.firstIndex(where: { $0.id == userId }) { users[me] = users[me].with(role: "admin") }
                currentRole = "admin"
            } else if target.role == "owner" {
                throw APIError(status: 400, message: "the owner cannot be demoted; transfer ownership to someone else first")
            }
            target = target.with(role: role)
        }
        if let disabled = patch.disabled {
            if disabled, target.role == "owner" { throw APIError(status: 400, message: "the owner cannot be deactivated") }
            target = target.with(disabledAt: disabled ? "2026-09-04T12:00:00Z" : nil)
        }
        users[idx] = target
        return target
    }

    /// The other rep's lead for one event (fresh ids per event, like the real server would issue),
    /// so the list can show it before this device ever captured anything.
    private func teammateLead(eventId: UUID) -> LeadOut {
        var lead = LeadOut(
            id: UUID(), clientUuid: UUID(),
            eventId: eventId, capturedBy: Self.teammateId,
            email: enrichment == .none ? "grace@example.com" : nil, firstName: "Grace", lastName: "Hopper",
            company: "US Navy", jobTitle: "Rear Admiral", country: "United States",
            notes: "Wants a demo of the badge scanner", hotFlag: true, scorable: true,
            sourceType: "manual", extractionState: nil, needsReview: false,
            consentBasis: "legitimate_interest", consentMethod: "event_default",
            dedupState: "primary", capturedAt: "2026-05-04T09:30:00Z", createdAt: "2026-05-04T09:30:00Z"
        )
        lead.capturedByName = "Grace Hopper"
        lead.updatedAt = "2026-05-04T09:30:00Z"
        return lead
    }

    // Canned "extraction" result used for the simulated photo flow (UI tests + previews).
    private static let cannedEmail = "ada@analyticalengines.example"
    private static let cannedFirst = "Ada"
    private static let cannedLast = "Lovelace"
    private static let cannedCompany = "Analytical Engines"
    private static let cannedTitle = "Chief Mathematician"
    private static let cannedCountry = "United Kingdom"

    /// The seeded session the app installs in UI-test mode (auth bypassed). Nonisolated so the
    /// app's synchronous init can read it without awaiting the actor (uses only immutable lets).
    public nonisolated func seededMe() -> MeResponse {
        MeResponse(id: userId, email: "qa@scanme.app", fullName: "QA Rep", role: initialRole, orgName: "QA Org")
    }

    public func me() async throws -> MeResponse {
        try checkAuth()
        if signedInAsOther {
            return MeResponse(id: otherUserId, email: "other@scanme.app", fullName: "Other Rep", role: "member", orgName: "QA Org")
        }
        return MeResponse(id: userId, email: "qa@scanme.app", fullName: "QA Rep", role: currentRole, orgName: "QA Org")
    }

    public func company() async throws -> CompanyOut {
        try checkAuth()
        return CompanyOut(
            displayName: "QA Org", privacyPolicyUrl: "https://example.com/privacy",
            supportEmail: "help@example.com", defaultTimezone: "America/Los_Angeles",
            defaultLeaderboardEnabled: true, revision: 1, updatedAt: nil
        )
    }

    public func authConfig() async throws -> AuthConfigResponse {
        if authMethods.isEmpty {
            throw APIError(status: -1, message: "Could not connect to the server.")
        }
        let oidc = authMethods.contains("oidc")
            ? OIDCPublicConfig(
                issuer: "https://idp.example.com", clientId: "fake-client",
                authorizationEndpoint: "https://idp.example.com/authorize",
                redirectUri: "scanme://oidc/callback", scopes: ["openid", "profile", "email"]
            )
            : nil
        return AuthConfigResponse(
            orgName: "QA Org", privacyPolicyUrl: "https://example.com/privacy",
            emailOtp: authMethods.contains("otp"), devBypass: authMethods.contains("dev"), oidc: oidc
        )
    }

    public func devSignIn(email: String) async throws -> TokenResponse {
        signedIn()
        return TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    public func oidcSignIn(code: String, codeVerifier: String) async throws -> TokenResponse {
        signedIn()
        return TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    /// A fresh sign-in ends any armed auth fault; with `otherUserOnSignIn` it is another account.
    private func signedIn() {
        faultArmed = false
        if otherUserOnSignIn { signedInAsOther = true }
    }

    public func emailStart(email: String) async throws -> EmailStartResponse {
        EmailStartResponse(authRequestId: UUID())
    }

    public func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse {
        TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    public func refresh() async throws -> TokenResponse {
        try checkAuth()
        return TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    public func listEvents() async throws -> [EventOut] {
        try checkAuth()
        if eventsOffline { throw APIError(status: -1, message: "Could not connect to the server.") }
        return events
    }

    public func createEvent(_ event: EventCreate) async throws -> EventOut {
        let out = EventOut(
            id: UUID(), name: event.name, timezone: event.timezone,
            startsAt: event.startsAt, endsAt: event.endsAt, location: event.location,
            status: "active", consentBasis: "legitimate_interest",
            noticeVersion: "v1", createdBy: userId, createdAt: ISO8601DateFormatter().string(from: .now),
            description: event.description, campaignName: event.campaignName
        )
        events.insert(out, at: 0)
        return out
    }

    public func event(_ id: UUID) async throws -> EventDetail {
        guard let e = events.first(where: { $0.id == id }) else {
            throw APIError(status: 404, message: "event not found")
        }
        return EventDetail(
            id: e.id, name: e.name, timezone: e.timezone, startsAt: e.startsAt, endsAt: e.endsAt,
            location: e.location, status: e.status, consentBasis: e.consentBasis,
            noticeVersion: e.noticeVersion, createdBy: e.createdBy, createdAt: e.createdAt,
            customFields: customFieldsByEvent[id] ?? [], description: e.description, campaignName: e.campaignName
        )
    }

    public func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut {
        let out = CustomFieldOut(
            id: UUID(), key: field.key, label: field.label, fieldType: field.fieldType,
            options: field.options, required: field.required, scope: field.scope, sortOrder: field.sortOrder
        )
        customFieldsByEvent[eventId, default: []].append(out)
        return out
    }

    public func deleteCustomField(eventId: UUID, fieldId: UUID) async throws {
        customFieldsByEvent[eventId]?.removeAll { $0.id == fieldId }
    }

    public func patchEvent(_ id: UUID, _ patch: EventPatch) async throws -> EventOut {
        guard let idx = events.firstIndex(where: { $0.id == id }) else {
            throw APIError(status: 404, message: "event not found")
        }
        let e = events[idx]
        let updated = EventOut(
            id: e.id, name: patch.name ?? e.name, timezone: patch.timezone ?? e.timezone,
            startsAt: patch.startsAt ?? e.startsAt,
            endsAt: { if case .set(let v) = patch.endsAt { return v } else { return e.endsAt } }(),
            location: { if case .set(let v) = patch.location { return v } else { return e.location } }(),
            status: patch.status ?? e.status,
            consentBasis: e.consentBasis, noticeVersion: e.noticeVersion, createdBy: e.createdBy,
            createdAt: e.createdAt,
            description: { if case .set(let v) = patch.description { return v } else { return e.description } }(),
            campaignName: { if case .set(let v) = patch.campaignName { return v } else { return e.campaignName } }()
        )
        events[idx] = updated
        return updated
    }

    public func exportLeads(eventId: UUID, format: ExportFormat) async throws -> Data {
        try checkAuth()
        guard let event = events.first(where: { $0.id == eventId }) else {
            throw APIError(status: 404, message: "event not found")
        }
        let leads = leadsByEvent[eventId] ?? []
        switch format {
        case .json:
            struct Body: Encodable {
                let eventId: String; let eventName: String; let campaignName: String?
                let eventDescription: String?; let count: Int; let leads: [LeadOut]
            }
            let enc = JSONEncoder()
            enc.keyEncodingStrategy = .convertToSnakeCase
            return try enc.encode(Body(eventId: eventId.uuidString, eventName: event.name,
                                       campaignName: event.campaignName, eventDescription: event.description,
                                       count: leads.count, leads: leads))
        case .csv:
            // The server's template is longer; the fake keeps the rule that matters here: no email, no row.
            var rows = ["Email Address,First Name,Last Name,Company Name,Job Title"]
            for lead in leads where !(lead.email ?? "").isEmpty {
                rows.append([lead.email, lead.firstName, lead.lastName, lead.company, lead.jobTitle]
                    .map { ($0 ?? "").replacingOccurrences(of: ",", with: " ") }.joined(separator: ","))
            }
            return Data(rows.joined(separator: "\n").utf8)
        }
    }

    public func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut {
        try checkAuth()
        switch ingestFault {
        case .none: break
        case .unavailable: throw APIError(status: 503, message: "server unavailable")
        case .unreachable: throw URLError(.cannotConnectToHost)
        case .rejected: throw APIError(status: 422, message: "lead rejected")
        }
        if expirePhotoUpload, lead.imageObjectKey != nil {
            expirePhotoUpload = false
            throw APIError(status: 422, message: "capture_image_expired")
        }
        guard events.contains(where: { $0.id == eventId }) else {
            throw APIError(status: 404, message: "event not found")  // matches the backend's _get_event
        }
        var existing = leadsByEvent[eventId] ?? []
        if let dup = existing.first(where: { $0.clientUuid == lead.clientUuid }) {
            return withEnrichmentInFlight(dup)  // idempotent replay
        }
        if dedupByEmail, lead.imageObjectKey == nil, let email = lead.email?.lowercased(), !email.isEmpty,
           let primary = existing.map(withSimulatedExtraction).first(where: {
               $0.dedupState == "primary" && $0.email?.lowercased() == email
           }) {
            return primary  // business dedup: the existing lead comes back, with its own client uuid
        }
        // Mirror the backend's truthiness: blank strings don't count toward scorability.
        let present: (String?) -> Bool = { !($0 ?? "").isEmpty }
        let hasName = (present(lead.firstName) && present(lead.lastName)) || present(lead.fullNameRaw)
        let scorable = present(lead.email) || (hasName && present(lead.company))
        let out = LeadOut(
            id: UUID(), clientUuid: lead.clientUuid, eventId: eventId, capturedBy: userId,
            email: lead.email, firstName: lead.firstName, lastName: lead.lastName,
            company: lead.company, jobTitle: lead.jobTitle, country: lead.country, notes: lead.notes,
            hotFlag: lead.hotFlag, scorable: scorable, sourceType: lead.sourceType,
            extractionState: lead.imageObjectKey != nil ? "pending" : nil, needsReview: false,
            consentBasis: lead.optedIn ? "consent" : "legitimate_interest",
            consentMethod: lead.optedIn ? "explicit_toggle" : "event_default",
            dedupState: "primary", capturedAt: lead.capturedAt, createdAt: lead.capturedAt,
            phoneRaw: lead.phoneRaw, linkedinUrl: lead.linkedinUrl,
            hasCaptureImage: lead.imageObjectKey != nil
        )
        existing.append(out)
        imageKeys[out.id] = lead.imageObjectKey
        leadsByEvent[eventId] = existing
        leadsById[out.id] = out
        if lead.imageObjectKey != nil {
            extractable.insert(out.id)
            extractionLandsAt[out.id] = .now + extractionDelay
            // Every simulated photo reads as the same canned badge, so a second one is a duplicate.
            if dedupByEmail, !extractionNonBadge,
               existing.contains(where: { $0.id != out.id && (extractable.contains($0.id) || $0.email == Self.cannedEmail) }) {
                duplicateOnExtract.insert(out.id)
            }
        }
        if authFault != .none { faultArmed = true }  // the next call finds the account gone or the token dead
        guard enrichment != .none, !present(lead.email), lead.imageObjectKey == nil else { return out }
        // Queued in the same transaction as the lead, as on the server.
        enrichmentLandsAt[out.id] = .now + enrichmentDelay
        var queued = out
        queued.enrichment = LeadEnrichment(state: "queued", simulated: true)
        return queued
    }

    public func listLeads(eventId: UUID) async throws -> LeadListResponse {
        try checkAuth()
        leadListReads += 1
        if readFaults?.fails(call: leadListReads) == true { throw URLError(.notConnectedToInternet) }
        guard events.contains(where: { $0.id == eventId }) else {
            throw APIError(status: 404, message: "event not found")  // matches the backend's _get_event
        }
        // The list must agree with `lead(_:)`: the real server returns one row either way, so a
        // pull that lands after the extraction merge must not undo it.
        if teammate != .none, !listedEvents.contains(eventId) {
            let lead = teammateLead(eventId: eventId)
            leadsById[lead.id] = lead
            leadsByEvent[eventId, default: []].insert(lead, at: 0)
            listedEvents.insert(eventId)
            teammateLeadIds[eventId] = lead.id
            if enrichment != .none { enrichmentLandsAt[lead.id] = .now + enrichmentDelay }
            if teammate == .vanishes {
                // Gone by the next list call: the teammate deleted it server-side.
                let leads = (leadsByEvent[eventId] ?? []).map(withSimulatedExtraction)
                leadsByEvent[eventId]?.removeAll { $0.id == lead.id }
                return LeadListResponse(leads: leads, count: leads.count)
            }
        }
        if case .joinsAfter(let before) = teammate {
            let call = (listCalls[eventId] ?? 0) + 1
            listCalls[eventId] = call
            if call == before + 1 {
                var lead = LeadOut(
                    id: UUID(), clientUuid: UUID(), eventId: eventId, capturedBy: Self.teammateId,
                    email: "katherine@example.com", firstName: "Katherine", lastName: "Johnson",
                    company: "NASA", jobTitle: "Mathematician", country: "United States", notes: nil,
                    hotFlag: false, scorable: true, sourceType: "manual", extractionState: nil, needsReview: false,
                    consentBasis: "legitimate_interest", consentMethod: "event_default",
                    dedupState: "primary", capturedAt: "2026-05-04T10:15:00Z", createdAt: "2026-05-04T10:15:00Z"
                )
                lead.capturedByName = "Grace Hopper"
                lead.updatedAt = "2026-05-04T10:15:00Z"
                leadsById[lead.id] = lead
                leadsByEvent[eventId, default: []].insert(lead, at: 0)
            }
        }
        if case .vanishesAfter(let present) = teammate {
            let call = (listCalls[eventId] ?? 0) + 1
            listCalls[eventId] = call
            if call > present, let id = teammateLeadIds[eventId] {
                leadsByEvent[eventId]?.removeAll { $0.id == id }  // the teammate deleted it server-side
            }
        }
        (leadsByEvent[eventId] ?? []).forEach { landEnrichment($0.id) }
        let leads = (leadsByEvent[eventId] ?? []).map { withEnrichmentInFlight(withSimulatedExtraction($0)) }
            .filter { $0.dedupState == "primary" }
        return LeadListResponse(leads: leads, count: leads.count)
    }

    public func presignUpload(contentType: String, ext: String) async throws -> UploadResponse {
        let key = "\(UUID().uuidString).\(ext)"
        return UploadResponse(
            uploadUrl: "https://uitest.local/put/\(key)",
            objectKey: key, expiresIn: 300
        )
    }

    public func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws {
        uploadedImages[url.lastPathComponent] = try Data(contentsOf: fileURL)
    }

    public func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut {
        guard let base = leadsById[leadId] else {
            throw APIError(status: 404, message: "lead not found")
        }
        guard extractable.contains(leadId), hasExtracted(leadId) else {
            return ExtractionStatusOut(leadId: leadId, extractionState: base.extractionState)
        }
        return ExtractionStatusOut(
            leadId: leadId, jobId: UUID(), extractionState: extractedState,
            needsReview: extractionNeedsReview || extractionNonBadge,
            overallConfidence: 0.95, jobState: "done", modelUsed: "stub", attempts: 1
        )
    }

    public func lead(_ id: UUID) async throws -> LeadOut {
        landEnrichment(id)
        guard let base = leadsById[id] else { throw APIError(status: 404, message: "lead not found") }
        return withEnrichmentInFlight(withSimulatedExtraction(base))
    }

    /// A lookup that has not landed reads as running.
    private func withEnrichmentInFlight(_ lead: LeadOut) -> LeadOut {
        guard enrichmentLandsAt[lead.id] != nil else { return lead }
        var running = lead
        running.enrichment = LeadEnrichment(state: "running", simulated: true)
        return running
    }

    /// Store a lookup's result once its time has come. `.written` fills the email only while the
    /// lead still has none (a rep's email wins, as on the server); otherwise it is a candidate.
    private func landEnrichment(_ id: UUID) {
        guard let landsAt = enrichmentLandsAt[id], landsAt <= .now, let base = leadsById[id] else { return }
        if let enrichmentReleasePath, !FileManager.default.fileExists(atPath: enrichmentReleasePath) { return }
        enrichmentLandsAt[id] = nil
        let slug: (String?) -> String = { ($0 ?? "").lowercased().filter { $0.isLetter || $0.isNumber } }
        let candidate = "\(slug(base.firstName)).\(slug(base.lastName))@\(slug(base.company)).example"
        let write = enrichment == .written && (base.email ?? "").isEmpty
        let stamp = ISO8601DateFormatter().string(from: .now)
        var lead = LeadOut(
            id: base.id, clientUuid: base.clientUuid, eventId: base.eventId, capturedBy: base.capturedBy,
            email: write ? candidate : base.email, firstName: base.firstName, lastName: base.lastName,
            company: base.company, jobTitle: base.jobTitle, country: base.country, notes: base.notes,
            hotFlag: base.hotFlag, scorable: base.scorable || write, sourceType: base.sourceType,
            extractionState: base.extractionState, needsReview: base.needsReview, consentBasis: base.consentBasis,
            consentMethod: base.consentMethod, dedupState: base.dedupState, capturedAt: base.capturedAt,
            createdAt: base.createdAt, phoneRaw: base.phoneRaw, linkedinUrl: base.linkedinUrl,
            updatedAt: write ? stamp : base.updatedAt, updatedBy: base.updatedBy,
            capturedByName: base.capturedByName, updatedByName: base.updatedByName,
            customValues: base.customValues, hasCaptureImage: base.hasCaptureImage
        )
        lead.enrichment = write
            ? LeadEnrichment(state: "done", decision: "agreed", email: candidate, confidence: 0.93,
                             providers: ["sumble", "claude"], reason: "providers_agree", written: true,
                             simulated: true, finishedAt: stamp)
            : LeadEnrichment(state: "done", decision: "single", email: candidate, confidence: 0.86,
                             providers: ["claude"], reason: "unconfirmed_domain", written: false,
                             simulated: true, finishedAt: stamp)
        leadsById[id] = lead
        if let idx = leadsByEvent[lead.eventId]?.firstIndex(where: { $0.id == id }) {
            leadsByEvent[lead.eventId]?[idx] = lead
        }
    }

    private func hasExtracted(_ id: UUID) -> Bool {
        if let extractionReleasePath, !FileManager.default.fileExists(atPath: extractionReleasePath) { return false }
        return extractionLandsAt[id].map { $0 <= .now } ?? true
    }

    /// The server's terminal `extraction_state` for a simulated extraction.
    private var extractedState: String { extractionNeedsReview || extractionNonBadge ? "needs_review" : "done" }

    /// A photo lead as the server returns it once the (stubbed) Claude extraction has run:
    /// rep-edits-win, so only the fields left empty are filled.
    private func withSimulatedExtraction(_ base: LeadOut) -> LeadOut {
        guard extractable.contains(base.id), hasExtracted(base.id) else { return base }
        func fill(_ current: String?, _ canned: String) -> String? {
            (current?.isEmpty ?? true) && !extractionNonBadge ? canned : current
        }
        return LeadOut(
            id: base.id, clientUuid: base.clientUuid, eventId: base.eventId, capturedBy: base.capturedBy,
            email: fill(base.email, Self.cannedEmail), firstName: fill(base.firstName, Self.cannedFirst),
            lastName: fill(base.lastName, Self.cannedLast), company: fill(base.company, Self.cannedCompany),
            jobTitle: fill(base.jobTitle, Self.cannedTitle), country: fill(base.country, Self.cannedCountry),
            notes: base.notes, hotFlag: base.hotFlag, scorable: !extractionNonBadge, sourceType: base.sourceType,
            extractionState: extractedState, needsReview: extractionNeedsReview || extractionNonBadge,
            consentBasis: base.consentBasis, consentMethod: base.consentMethod,
            dedupState: duplicateOnExtract.contains(base.id) ? "duplicate" : base.dedupState,
            capturedAt: base.capturedAt, createdAt: base.createdAt,
            phoneRaw: base.phoneRaw, linkedinUrl: base.linkedinUrl
        )
    }

    public func deleteLead(_ id: UUID) async throws {
        try checkAuth()
        guard let lead = leadsById.removeValue(forKey: id) else {
            throw APIError(status: 404, message: "lead not found")
        }
        leadsByEvent[lead.eventId]?.removeAll { $0.id == id }
        extractable.remove(id)
        enrichmentLandsAt[id] = nil
        if let key = imageKeys.removeValue(forKey: id), !imageKeys.values.contains(key) {
            uploadedImages.removeValue(forKey: key)
        }
    }

    public func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        landEnrichment(id)
        // The teammate's lead is stored like any other, so it is editable too (shared list).
        guard let stored = leadsById[id] else { throw APIError(status: 404, message: "lead not found") }
        // Materialize the extraction before applying edits. Otherwise a hot-only PATCH used
        // the original empty photo row, losing the fields that GET had already shown the rep.
        let base = withSimulatedExtraction(stored)
        // Field-level merge, mirroring the server: only `.set` fields change, `.set(nil)` clears.
        func apply<T>(_ p: Patch<T>, _ current: T?) -> T? {
            if case .set(let v) = p { return v }
            return current
        }
        var updated = LeadOut(
            id: base.id, clientUuid: base.clientUuid, eventId: base.eventId, capturedBy: base.capturedBy,
            email: apply(patch.email, base.email), firstName: apply(patch.firstName, base.firstName),
            lastName: apply(patch.lastName, base.lastName), company: apply(patch.company, base.company),
            jobTitle: apply(patch.jobTitle, base.jobTitle), country: apply(patch.country, base.country),
            notes: apply(patch.notes, base.notes), hotFlag: apply(patch.hotFlag, base.hotFlag) ?? base.hotFlag,
            scorable: base.scorable, sourceType: base.sourceType, extractionState: base.extractionState,
            needsReview: apply(patch.needsReview, base.needsReview) ?? base.needsReview,
            consentBasis: base.consentBasis, consentMethod: base.consentMethod, dedupState: base.dedupState,
            capturedAt: base.capturedAt, createdAt: base.createdAt,
            phoneRaw: apply(patch.phoneRaw, base.phoneRaw), linkedinUrl: apply(patch.linkedinUrl, base.linkedinUrl)
        )
        updated.capturedByName = base.capturedByName
        updated.enrichment = base.enrichment
        updated.updatedBy = userId
        updated.updatedByName = "QA Rep"
        updated.updatedAt = ISO8601DateFormatter().string(from: .now)
        leadsById[id] = updated
        if var arr = leadsByEvent[updated.eventId], let idx = arr.firstIndex(where: { $0.id == id }) {
            arr[idx] = updated
            leadsByEvent[updated.eventId] = arr
        }
        // Reviewed/edited — stop simulating extraction for it. One still running lands later, as on the server.
        if hasExtracted(id) { extractable.remove(id) }
        return withEnrichmentInFlight(updated)
    }

    // MARK: - Stats & leaderboard (canned, deterministic — like the extraction stub above)
    // A fixed 3-rep board including the seeded QA user (rank 2) so the screen, categories, and
    // "your rank" all render in UI tests regardless of what's been captured.
    private static let graceId = UUID(uuidString: "00000000-0000-0000-0000-0000000000A1")!
    private static let alanId = UUID(uuidString: "00000000-0000-0000-0000-0000000000A2")!
    private static let adaId = UUID(uuidString: "00000000-0000-0000-0000-0000000000A3")!
    private static let computedAt = "2026-05-04T18:00:00Z"

    private struct Rep {
        let userId: UUID, name: String
        let leads, scorable, notes, hot, custom, score: Int
        let noteRate: Double
    }

    private func demoReps() -> [Rep] {
        // Pre-sorted by score desc (weights 1/2/3/2): Grace 29 > QA 19 > Alan 9.
        [
            Rep(userId: Self.graceId, name: "Grace Hopper", leads: 6, scorable: 6, notes: 5,
                hot: 3, custom: 2, score: 29, noteRate: 5.0 / 6.0),
            Rep(userId: userId, name: "QA Rep", leads: 5, scorable: 5, notes: 3,
                hot: 2, custom: 1, score: 19, noteRate: 0.6),
            Rep(userId: Self.alanId, name: "Alan Turing", leads: 4, scorable: 4, notes: 1,
                hot: 1, custom: 0, score: 9, noteRate: 0.25),
        ]
    }

    private func teammate(_ r: Rep) -> TeammateStat {
        TeammateStat(
            userId: r.userId, displayName: r.name, totalLeads: r.leads, scorableLeads: r.scorable,
            leadsWithNotes: r.notes, hotLeads: r.hot, leadsWithCustomFields: r.custom,
            score: r.score, noteRate: r.noteRate
        )
    }

    private func standing(_ r: Rep, rank: Int) -> LeaderboardStanding {
        LeaderboardStanding(
            rank: rank, userId: r.userId, displayName: r.name, totalLeads: r.leads,
            scorableLeads: r.scorable, leadsWithNotes: r.notes, hotLeads: r.hot,
            leadsWithCustomFields: r.custom, score: r.score, noteRate: r.noteRate
        )
    }

    private func requireEvent(_ id: UUID) throws {
        guard events.contains(where: { $0.id == id }) else {
            throw APIError(status: 404, message: "event not found")
        }
    }

    public func eventStats(eventId: UUID) async throws -> EventStatsOut {
        try requireEvent(eventId)
        statsReads += 1
        if readFaults?.fails(call: statsReads) == true { throw URLError(.notConnectedToInternet) }
        let reps = demoReps()
        return EventStatsOut(
            eventId: eventId, totalLeads: 15, uniqueReps: reps.count, hotLeads: 6,
            leadsWithNotes: 9, noteRate: 0.6,
            leadsOverTime: statsMultiDay
                ? [
                    LeadsOverTimeBucket(hour: "2026-05-04T10:00:00", count: 5),
                    LeadsOverTimeBucket(hour: "2026-05-04T11:00:00", count: 3),
                    LeadsOverTimeBucket(hour: "2026-05-05T10:00:00", count: 4),
                    LeadsOverTimeBucket(hour: "2026-05-05T11:00:00", count: 3),
                ]
                : [
                    LeadsOverTimeBucket(hour: "2026-05-04T10:00:00", count: 5),
                    LeadsOverTimeBucket(hour: "2026-05-04T11:00:00", count: 6),
                    LeadsOverTimeBucket(hour: "2026-05-04T12:00:00", count: 4),
                ],
            byTeammate: reps.map(teammate), computedAt: Self.computedAt
        )
    }

    public func myStats(eventId: UUID) async throws -> PersonalStatsOut {
        try requireEvent(eventId)
        return PersonalStatsOut(
            eventId: eventId, userId: userId, myLeads: 5, myLeadsToday: 2, myNotes: 3,
            myHotLeads: 2, noteRate: 0.6, computedAt: Self.computedAt
        )
    }

    public func leaderboard(eventId: UUID) async throws -> LeaderboardResponse {
        try requireEvent(eventId)
        let reps = demoReps()
        // note-rate and hot orderings happen to match the score order for this canned board.
        let ranked = leaderboardEmpty ? [] : reps.enumerated().map { standing($0.element, rank: $0.offset + 1) }
        if leaderboardTied {
            // Ada has Grace's note rate and note count, so the server's competition ranking ties
            // them on Best Notes (1, 1, 3, 4). Her score of 16 puts her third on Most Leads, and with
            // no hot leads she is not on Most Hot.
            let ada = Rep(userId: Self.adaId, name: "Ada Lovelace", leads: 6, scorable: 6, notes: 5,
                          hot: 0, custom: 0, score: 16, noteRate: 5.0 / 6.0)
            let (grace, me, alan) = (reps[0], reps[1], reps[2])
            return LeaderboardResponse(
                eventId: eventId, enabled: true,
                weights: LeaderboardWeights(scorable: 1, notes: 2, hot: 3, custom: 2),
                myRank: 2,
                mostLeads: [standing(grace, rank: 1), standing(me, rank: 2), standing(ada, rank: 3),
                            standing(alan, rank: 4)],
                bestNotes: [standing(grace, rank: 1), standing(ada, rank: 1), standing(me, rank: 3),
                            standing(alan, rank: 4)],
                mostHot: ranked, computedAt: Self.computedAt
            )
        }
        return LeaderboardResponse(
            eventId: eventId, enabled: true,
            weights: LeaderboardWeights(scorable: 1, notes: 2, hot: 3, custom: 2),
            myRank: leaderboardEmpty ? nil : 2, mostLeads: ranked, bestNotes: ranked, mostHot: ranked,
            computedAt: Self.computedAt
        )
    }
}

private extension UserOut {
    func with(role: String) -> UserOut {
        UserOut(id: id, email: email, fullName: fullName, role: role, disabledAt: disabledAt, createdAt: createdAt)
    }

    func with(disabledAt: String?) -> UserOut {
        UserOut(id: id, email: email, fullName: fullName, role: role, disabledAt: disabledAt, createdAt: createdAt)
    }
}
