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
    func listEvents() async throws -> [EventOut]
    func createEvent(_ event: EventCreate) async throws -> EventOut
    func event(_ id: UUID) async throws -> EventDetail
    func joinEvent(_ id: UUID) async throws -> JoinResponse
    func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut
    func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut
    func listLeads(eventId: UUID) async throws -> LeadListResponse
    func lead(_ id: UUID) async throws -> LeadOut
    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut
    func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut
    func presignUpload(contentType: String, ext: String) async throws -> UploadResponse
    func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws
}

extension APIClient: ScanmeAPI {}

/// In-memory ScanmeAPI for UI tests and previews. Deterministic, no network, no auth.
/// Lives in ScanmeKit so it can build DTOs via their internal initializers.
public actor FakeAPI: ScanmeAPI {
    public let userId = UUID()
    private var events: [EventOut] = []
    private var leadsByEvent: [UUID: [LeadOut]] = [:]
    private var leadsById: [UUID: LeadOut] = [:]
    // Leads ingested with an image — simulate async vision extraction filling their fields.
    private var extractable: Set<UUID> = []

    public init() {}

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
        MeResponse(id: userId, email: "qa@scanme.app", fullName: "QA Rep", role: "owner", orgName: "Snyk QA")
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
            extractionState: lead.imageObjectKey != nil ? "pending" : nil, needsReview: false,
            consentBasis: lead.optedIn ? "consent" : "legitimate_interest",
            consentMethod: lead.optedIn ? "explicit_toggle" : "event_default",
            dedupState: "primary", capturedAt: lead.capturedAt, createdAt: lead.capturedAt
        )
        existing.append(out)
        leadsByEvent[eventId] = existing
        leadsById[out.id] = out
        if lead.imageObjectKey != nil { extractable.insert(out.id) }
        return out
    }

    public func listLeads(eventId: UUID) async throws -> LeadListResponse {
        guard events.contains(where: { $0.id == eventId }) else {
            throw APIError(status: 404, message: "event not found")  // matches the backend's _get_event
        }
        let leads = leadsByEvent[eventId] ?? []
        return LeadListResponse(leads: leads, count: leads.count)
    }

    public func presignUpload(contentType: String, ext: String) async throws -> UploadResponse {
        UploadResponse(
            uploadUrl: "https://uitest.local/put/\(UUID().uuidString)",
            objectKey: "\(UUID().uuidString).\(ext)", expiresIn: 300
        )
    }

    public func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws {
        // No network in the fake; the image "upload" always succeeds.
    }

    public func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut {
        guard let base = leadsById[leadId] else {
            throw APIError(status: 404, message: "lead not found")
        }
        guard extractable.contains(leadId) else {
            return ExtractionStatusOut(leadId: leadId, extractionState: base.extractionState)
        }
        return ExtractionStatusOut(
            leadId: leadId, jobId: UUID(), extractionState: "done", needsReview: false,
            overallConfidence: 0.95, jobState: "done", modelUsed: "stub", attempts: 1
        )
    }

    public func lead(_ id: UUID) async throws -> LeadOut {
        guard let base = leadsById[id] else { throw APIError(status: 404, message: "lead not found") }
        guard extractable.contains(id) else { return base }
        // Simulate the server's rep-edits-win merge: fill only the fields left empty.
        func fill(_ current: String?, _ canned: String) -> String? {
            (current?.isEmpty ?? true) ? canned : current
        }
        return LeadOut(
            id: base.id, clientUuid: base.clientUuid, eventId: base.eventId, capturedBy: base.capturedBy,
            email: fill(base.email, Self.cannedEmail), firstName: fill(base.firstName, Self.cannedFirst),
            lastName: fill(base.lastName, Self.cannedLast), company: fill(base.company, Self.cannedCompany),
            jobTitle: fill(base.jobTitle, Self.cannedTitle), country: fill(base.country, Self.cannedCountry),
            notes: base.notes, hotFlag: base.hotFlag, scorable: true, sourceType: base.sourceType,
            extractionState: "done", needsReview: false, consentBasis: base.consentBasis,
            consentMethod: base.consentMethod, dedupState: base.dedupState,
            capturedAt: base.capturedAt, createdAt: base.createdAt
        )
    }

    public func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        guard let base = leadsById[id] else { throw APIError(status: 404, message: "lead not found") }
        let updated = LeadOut(
            id: base.id, clientUuid: base.clientUuid, eventId: base.eventId, capturedBy: base.capturedBy,
            email: patch.email ?? base.email, firstName: patch.firstName ?? base.firstName,
            lastName: patch.lastName ?? base.lastName, company: patch.company ?? base.company,
            jobTitle: patch.jobTitle ?? base.jobTitle, country: patch.country ?? base.country,
            notes: patch.notes ?? base.notes, hotFlag: patch.hotFlag ?? base.hotFlag,
            scorable: base.scorable, sourceType: base.sourceType, extractionState: base.extractionState,
            needsReview: patch.needsReview ?? base.needsReview, consentBasis: base.consentBasis,
            consentMethod: base.consentMethod, dedupState: base.dedupState,
            capturedAt: base.capturedAt, createdAt: base.createdAt
        )
        leadsById[id] = updated
        if var arr = leadsByEvent[updated.eventId], let idx = arr.firstIndex(where: { $0.id == id }) {
            arr[idx] = updated
            leadsByEvent[updated.eventId] = arr
        }
        extractable.remove(id)  // reviewed/edited — stop simulating extraction for it
        return updated
    }
}
