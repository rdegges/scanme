import Foundation

/// The API surface the app depends on. `APIClient` is the real implementation; `FakeAPI`
/// is an in-memory stand-in for UI tests / SwiftUI previews. Depending on the protocol
/// (not the concrete client) is what lets XCUITest run the post-auth flow with no backend.
public protocol ScanmeAPI: Sendable {
    func emailStart(email: String) async throws -> EmailStartResponse
    func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse
    func appleAuth(identityToken: String, rawNonce: String, authorizationCode: String?) async throws -> TokenResponse
    func refresh() async throws -> TokenResponse
    func me() async throws -> MeResponse
    func createTeam(name: String) async throws -> TeamCreateResponse
    func listEvents() async throws -> [EventOut]
    func createEvent(_ event: EventCreate) async throws -> EventOut
    func event(_ id: UUID) async throws -> EventDetail
    func joinEvent(_ id: UUID) async throws -> JoinResponse
    func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut
    func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut
    func listLeads(eventId: UUID) async throws -> LeadListResponse
}

extension APIClient: ScanmeAPI {}

/// In-memory ScanmeAPI for UI tests and previews. Deterministic, no network, no auth.
/// Lives in ScanmeKit so it can build DTOs via their internal initializers.
public actor FakeAPI: ScanmeAPI {
    public let tenantId = UUID()
    public let userId = UUID()
    private var events: [EventOut] = []
    private var leadsByEvent: [UUID: [LeadOut]] = [:]

    public init() {}

    /// The seeded session the app installs in UI-test mode (auth bypassed). Nonisolated so the
    /// app's synchronous init can read it without awaiting the actor (uses only immutable lets).
    public nonisolated func seededMe() -> MeResponse {
        MeResponse(
            id: userId, email: "qa@scanme.app", fullName: "QA Rep",
            activeTenantId: tenantId,
            memberships: [MembershipOut(teamId: tenantId, name: "Snyk QA", slug: "snyk-qa", role: "owner")]
        )
    }

    public func me() async throws -> MeResponse { seededMe() }

    public func emailStart(email: String) async throws -> EmailStartResponse {
        EmailStartResponse(authRequestId: UUID())
    }

    public func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse {
        TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    public func appleAuth(identityToken: String, rawNonce: String, authorizationCode: String?) async throws -> TokenResponse {
        TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    public func refresh() async throws -> TokenResponse {
        TokenResponse(accessToken: "uitest", refreshToken: "uitest", tokenType: "bearer", expiresIn: 900)
    }

    public func createTeam(name: String) async throws -> TeamCreateResponse {
        TeamCreateResponse(
            team: TeamOut(id: tenantId, name: name, slug: "snyk-qa", leaderboardEnabled: true),
            role: "owner", accessToken: "uitest", expiresIn: 900
        )
    }

    public func listEvents() async throws -> [EventOut] { events }

    public func createEvent(_ event: EventCreate) async throws -> EventOut {
        let out = EventOut(
            id: UUID(), name: event.name, timezone: event.timezone,
            startsAt: event.startsAt, endsAt: event.endsAt ?? event.startsAt, location: event.location,
            status: "active", joinCode: "UITEST", consentBasis: "legitimate_interest",
            noticeVersion: "v1", createdBy: userId, createdAt: event.startsAt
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
            location: e.location, status: e.status, joinCode: e.joinCode, consentBasis: e.consentBasis,
            noticeVersion: e.noticeVersion, createdBy: e.createdBy, createdAt: e.createdAt, customFields: []
        )
    }

    public func joinEvent(_ id: UUID) async throws -> JoinResponse {
        JoinResponse(eventId: id, joined: true)
    }

    public func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut {
        CustomFieldOut(
            id: UUID(), key: field.key, label: field.label, fieldType: field.fieldType,
            options: field.options, required: field.required, scope: field.scope, sortOrder: field.sortOrder
        )
    }

    public func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut {
        guard events.contains(where: { $0.id == eventId }) else {
            throw APIError(status: 404, message: "event not found")  // matches the backend's _get_event
        }
        var existing = leadsByEvent[eventId] ?? []
        if let dup = existing.first(where: { $0.clientUuid == lead.clientUuid }) {
            return dup  // idempotent replay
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
            extractionState: nil, needsReview: false,
            consentBasis: lead.optedIn ? "consent" : "legitimate_interest",
            consentMethod: lead.optedIn ? "explicit_toggle" : "event_default",
            dedupState: "primary", capturedAt: lead.capturedAt, createdAt: lead.capturedAt
        )
        existing.append(out)
        leadsByEvent[eventId] = existing
        return out
    }

    public func listLeads(eventId: UUID) async throws -> LeadListResponse {
        guard events.contains(where: { $0.id == eventId }) else {
            throw APIError(status: 404, message: "event not found")  // matches the backend's _get_event
        }
        let leads = leadsByEvent[eventId] ?? []
        return LeadListResponse(leads: leads, count: leads.count)
    }
}
