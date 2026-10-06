import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// Red-team probe: call 1 parks BEFORE the server reads; call 2 reads at once, then parks.
/// With overlapping pulls the later-started pull was read first (as after a 401 refresh+retry on
/// call 1). With one read per event in flight, call 2 is the rerun and reads after call 1 lands.
private actor ReorderAPI: ScanmeAPI {
    let base: FakeAPI
    private var calls = 0
    private var gates: [Int: CheckedContinuation<Void, Never>] = [:]
    private var waiters: [Int: [CheckedContinuation<Void, Never>]] = [:]
    init(base: FakeAPI) { self.base = base }
    func waitParked(_ n: Int) async {
        if gates[n] != nil { return }
        await withCheckedContinuation { waiters[n, default: []].append($0) }
    }
    func release(_ n: Int) { gates.removeValue(forKey: n)?.resume() }
    private func park(_ n: Int) async {
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            gates[n] = c
            waiters.removeValue(forKey: n)?.forEach { $0.resume() }
        }
    }
    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        calls += 1
        let n = calls
        if n == 1 { await park(1); return try await base.listLeads(eventId: eventId) }
        let r = try await base.listLeads(eventId: eventId)
        await park(n)
        return r
    }
    // Straight pass-through below.
    func setUnauthorizedHandler(_ handler: (@Sendable (APIError) -> Void)?) async {
        await base.setUnauthorizedHandler(handler)
    }
    func authConfig() async throws -> AuthConfigResponse { try await base.authConfig() }
    func devSignIn(email: String) async throws -> TokenResponse { try await base.devSignIn(email: email) }
    func oidcSignIn(code: String, codeVerifier: String) async throws -> TokenResponse {
        try await base.oidcSignIn(code: code, codeVerifier: codeVerifier)
    }
    func emailStart(email: String) async throws -> EmailStartResponse { try await base.emailStart(email: email) }
    func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse {
        try await base.emailVerify(authRequestId: authRequestId, code: code)
    }
    func refresh() async throws -> TokenResponse { try await base.refresh() }
    func me() async throws -> MeResponse { try await base.me() }
    func company() async throws -> CompanyOut { try await base.company() }
    func listEvents() async throws -> [EventOut] { try await base.listEvents() }
    func createEvent(_ event: EventCreate) async throws -> EventOut { try await base.createEvent(event) }
    func event(_ id: UUID) async throws -> EventDetail { try await base.event(id) }
    func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut {
        try await base.addCustomField(eventId: eventId, field: field)
    }
    func patchEvent(_ id: UUID, _ patch: EventPatch) async throws -> EventOut { try await base.patchEvent(id, patch) }
    func deleteCustomField(eventId: UUID, fieldId: UUID) async throws {
        try await base.deleteCustomField(eventId: eventId, fieldId: fieldId)
    }
    func listUsers() async throws -> [UserOut] { try await base.listUsers() }
    func patchUser(_ id: UUID, _ patch: UserPatch) async throws -> UserOut { try await base.patchUser(id, patch) }
    func exportLeads(eventId: UUID, format: ExportFormat) async throws -> Data {
        try await base.exportLeads(eventId: eventId, format: format)
    }
    func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut {
        try await base.ingestLead(eventId: eventId, lead: lead)
    }
    func lead(_ id: UUID) async throws -> LeadOut { try await base.lead(id) }
    func leadImage(_ id: UUID) async throws -> Data { try await base.leadImage(id) }
    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut { try await base.patchLead(id, patch) }
    func deleteLead(_ id: UUID) async throws { try await base.deleteLead(id) }
    func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut {
        try await base.extractionStatus(leadId: leadId)
    }
    func presignUpload(contentType: String, ext: String) async throws -> UploadResponse {
        try await base.presignUpload(contentType: contentType, ext: ext)
    }
    func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws {
        try await base.uploadImage(to: url, fileURL: fileURL, contentType: contentType)
    }
    func eventStats(eventId: UUID) async throws -> EventStatsOut { try await base.eventStats(eventId: eventId) }
    func myStats(eventId: UUID) async throws -> PersonalStatsOut { try await base.myStats(eventId: eventId) }
    func leaderboard(eventId: UUID) async throws -> LeaderboardResponse { try await base.leaderboard(eventId: eventId) }
}

@MainActor
final class RedTeamReorderProbeTests: XCTestCase {
    private var container: ModelContainer!
    override func setUpWithError() throws {
        container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
    }
    override func tearDown() { container = nil }

    func testLiveServerLeadSurvivesReorderedReads() async throws {
        let fake = FakeAPI()
        let api = ReorderAPI(base: fake)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(EventCreate(name: "R", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")).id
        let p1 = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitParked(1)
        let p2 = Task { await sync.pullLeads(eventID: eventID) }  // joins P1; sends no read yet
        _ = try await fake.ingestLead(eventId: eventID, lead: LeadRecord(eventID: eventID, firstName: "Tess").toLeadCreate())
        await api.release(1)                          // P1 read now: has Tess; lands first
        await api.waitParked(2)                       // the rerun for P2 reads after P1 landed
        await api.release(2); await p1.value; await p2.value
        let onServer = try await fake.listLeads(eventId: eventID).count
        let local = try context.fetch(FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID })).count
        XCTAssertEqual(onServer, 1)
        XCTAssertEqual(local, 1, "server holds Tess; device dropped her")
    }
}
