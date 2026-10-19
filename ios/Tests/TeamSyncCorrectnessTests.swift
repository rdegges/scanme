import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// A ScanmeAPI over the real FakeAPI that records every PATCH and can fail the team reads, as a
/// booth with no signal does. `answers` adds event-question answers to a lead read (FakeAPI keeps
/// none), standing in for a teammate's answer on the server.
private actor ControlAPI: ScanmeAPI {
    let base: FakeAPI
    private(set) var patches: [LeadPatch] = []
    private(set) var createEventCalls = 0
    private var failListLeads = false
    private var failListEvents = false
    private var failStats = false
    private var answers: [LeadCustomValueOut]?

    init(base: FakeAPI) { self.base = base }

    func setFailListLeads(_ fail: Bool) { failListLeads = fail }
    func setFailListEvents(_ fail: Bool) { failListEvents = fail }
    func setFailStats(_ fail: Bool) { failStats = fail }
    func setAnswers(_ values: [LeadCustomValueOut]) { answers = values }

    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        patches.append(patch)
        return try await base.patchLead(id, patch)
    }
    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        if failListLeads { throw URLError(.notConnectedToInternet) }
        return try await base.listLeads(eventId: eventId)
    }
    func listEvents() async throws -> [EventOut] {
        if failListEvents { throw URLError(.notConnectedToInternet) }
        return try await base.listEvents()
    }
    func createEvent(_ event: EventCreate) async throws -> EventOut {
        createEventCalls += 1
        return try await base.createEvent(event)
    }
    func lead(_ id: UUID) async throws -> LeadOut {
        var out = try await base.lead(id)
        if let answers { out.customValues = answers }
        return out
    }
    func eventStats(eventId: UUID) async throws -> EventStatsOut {
        if failStats { throw URLError(.notConnectedToInternet) }
        return try await base.eventStats(eventId: eventId)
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
    func leadImage(_ id: UUID) async throws -> Data { try await base.leadImage(id) }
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
    func myStats(eventId: UUID) async throws -> PersonalStatsOut { try await base.myStats(eventId: eventId) }
    func leaderboard(eventId: UUID) async throws -> LeaderboardResponse { try await base.leaderboard(eventId: eventId) }
}

/// Several reps edit and capture one event's leads at once. These cover what the phone sends
/// (only what the rep changed), what it takes from the server (the whole current record), and how
/// it reports a team read, an export, and a new event when the network is not there.
@MainActor
final class TeamSyncCorrectnessTests: XCTestCase {
    private var container: ModelContainer!

    override func setUp() async throws {
        container = try ModelContainer(
            for: LeadRecord.self,
            configurations: ModelConfiguration(isStoredInMemoryOnly: true)
        )
    }

    override func tearDown() async throws {
        container = nil
        EventsCache.clear()
    }

    private func makeEvent(_ api: any ScanmeAPI, _ name: String) async throws -> UUID {
        try await api.createEvent(EventCreate(name: name, timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")).id
    }

    /// The teammate's lead (Grace, US Navy) as this phone holds it after one pull.
    private func pulledTeammateLead(_ api: ControlAPI, _ sync: SyncService, eventID: UUID) async throws -> LeadRecord {
        await sync.pullLeads(eventID: eventID)
        let leads = try container.mainContext.fetch(FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID }))
        let grace = try XCTUnwrap(leads.first { $0.firstName == "Grace" })
        XCTAssertNotNil(grace.serverLeadID)
        return grace
    }

    private static func decode<T: Decodable>(_ json: String) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(T.self, from: Data(json.utf8))
    }

    private static func question(_ id: UUID, key: String) throws -> CustomFieldOut {
        try decode("""
        {"id":"\(id)","key":"\(key)","label":"\(key)","field_type":"text","options":null,
         "required":false,"scope":"lead","sort_order":0}
        """)
    }

    // MARK: Item 1 — Save with no changes sends nothing

    /// The hands-on bug: a teammate corrected the company and added a note on the server; this
    /// phone still holds the old copy and Save (with no change) left the edit flag with no dirty
    /// field. The old fallback marked every field dirty and PATCHed the stale record over theirs.
    func testEditFlagWithNoDirtyFieldSendsNothingAndKeepsTheTeammatesEdits() async throws {
        let api = ControlAPI(base: FakeAPI(teammate: .present))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Stale save")
        let grace = try await pulledTeammateLead(api, sync, eventID: eventID)
        let serverID = try XCTUnwrap(grace.serverLeadID)
        var teammate = LeadPatch()
        teammate.company = .set("Northwind Bank")
        teammate.notes = .set("Priya: wants pricing")
        _ = try await api.base.patchLead(serverID, teammate)

        grace.pendingEditSync = true  // as an older build's unchanged Save left it
        XCTAssertTrue(grace.dirtyFields.isEmpty)
        await sync.syncEdit(grace)

        let sent = await api.patches
        XCTAssertTrue(sent.isEmpty, "nothing was changed, so nothing is sent: \(sent)")
        XCTAssertFalse(grace.pendingEditSync, "the empty edit is dropped, not retried")
        let server = try await api.base.lead(serverID)
        XCTAssertEqual(server.company, "Northwind Bank", "the teammate's company survives")
        XCTAssertEqual(server.notes, "Priya: wants pricing", "the teammate's note survives")
    }

    /// The lead screen's Save with nothing changed marks nothing and queues no PATCH; a change to
    /// one field marks only that field.
    func testSaveWritesOnlyWhatTheRepChanged() throws {
        let lead = LeadRecord(eventID: UUID(), company: "US Navy", notes: "old", hotFlag: true)
        lead.status = .synced
        container.mainContext.insert(lead)

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [:], fields: [], to: lead)
        XCTAssertFalse(lead.pendingEditSync, "an unchanged Save queues no PATCH")
        XCTAssertTrue(lead.dirtyFields.isEmpty)

        LeadDetailView.commit(text: [.notes: "new"], hotFlag: nil, answers: [:], fields: [], to: lead)
        XCTAssertEqual(lead.dirtyFields, [.notes], "the hot flag is sent only when the rep changed it")
        XCTAssertTrue(lead.pendingEditSync)
        XCTAssertEqual(lead.toLeadPatch(), {
            var patch = LeadPatch()
            patch.notes = .set("new")
            return patch
        }())
    }

    // MARK: Item 2 — opening a lead applies the server's corrections

    /// A teammate replaced the company and email, wrote a note, flagged it hot, and answered a
    /// question. Opening the lead brings all of it, except the field this rep changed here and has
    /// not synced. The old refresh only filled empty fields, so none of this showed.
    func testOpeningALeadAppliesTheWholeServerRecordExceptLocalEdits() async throws {
        let api = ControlAPI(base: FakeAPI(teammate: .present))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Corrections")
        let grace = try await pulledTeammateLead(api, sync, eventID: eventID)
        let serverID = try XCTUnwrap(grace.serverLeadID)
        var teammate = LeadPatch()
        teammate.company = .set("Northwind Bank")
        teammate.email = .set("grace@northwind.example")
        teammate.notes = .set("Corrected at the booth")
        teammate.hotFlag = .set(false)
        _ = try await api.base.patchLead(serverID, teammate)
        let fieldID = UUID()
        let answer: LeadCustomValueOut = try Self.decode(#"{"field_id":"\#(fieldID)","key":"role","value":"CISO"}"#)
        await api.setAnswers([answer])
        grace.jobTitle = "Commodore"  // this rep's unsynced edit
        grace.markDirty(.jobTitle)

        await sync.refreshFromServer(grace)

        XCTAssertEqual(grace.company, "Northwind Bank")
        XCTAssertEqual(grace.email, "grace@northwind.example")
        XCTAssertEqual(grace.notes, "Corrected at the booth")
        XCTAssertFalse(grace.hotFlag)
        XCTAssertEqual(grace.customValues.map(\.fieldId), [fieldID])
        XCTAssertEqual(grace.jobTitle, "Commodore", "the rep's unsynced edit wins")
    }

    // MARK: Item 4 — a failed team read is reported

    func testFailedTeamReadIsReportedAndTheNextGoodReadClearsIt() async throws {
        let api = ControlAPI(base: FakeAPI(teammate: .present))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Patchy Wi-Fi")

        await api.setFailListLeads(true)
        await sync.pullLeads(eventID: eventID)
        var state = try XCTUnwrap(sync.pullStates[eventID])
        XCTAssertTrue(state.failed, "a failed read is not shown as an empty, current list")
        XCTAssertNil(state.lastRefreshed)
        XCTAssertFalse(state.isLoading)

        await api.setFailListLeads(false)
        await sync.pullLeads(eventID: eventID)
        state = try XCTUnwrap(sync.pullStates[eventID])
        XCTAssertFalse(state.failed)
        XCTAssertNotNil(state.lastRefreshed)

        await api.setFailListLeads(true)
        await sync.pullLeads(eventID: eventID)
        state = try XCTUnwrap(sync.pullStates[eventID])
        XCTAssertTrue(state.failed, "failed again after a success")
        XCTAssertNotNil(state.lastRefreshed, "the last good read's time is kept for the notice")
        XCTAssertEqual(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).count, 1, "cached rows stay")
    }

    // MARK: Item 3 — a local sync tells the team screens to read again

    func testASyncThatSentACaptureSignalsTheTeamScreens() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Signal")
        await sync.syncPending()
        XCTAssertEqual(sync.completedSyncs, 0, "a run that sent nothing does not make the screens read again")
        let lead = LeadRecord(eventID: eventID, firstName: "Ada")
        container.mainContext.insert(lead)
        await sync.syncPending()
        XCTAssertEqual(lead.status, .synced)
        XCTAssertEqual(sync.completedSyncs, 1)
    }

    /// A refresh while the stats are on screen keeps them, and a failed one says so instead of
    /// swapping the board for a full-screen error (the first load still shows one).
    func testStatsRefreshFailureKeepsTheNumbersOnScreen() async throws {
        let api = ControlAPI(base: FakeAPI())
        let eventID = try await makeEvent(api, "Board")
        let model = EventStatsView.Model()
        await model.load(eventID: eventID, api: api)
        XCTAssertNotNil(model.stats)

        await api.setFailStats(true)
        await model.load(eventID: eventID, api: api)
        XCTAssertNotNil(model.stats, "the last numbers stay")
        XCTAssertNil(model.errorMessage, "no full-screen error over a board that is showing")
        XCTAssertTrue(model.refreshFailed)

        await api.setFailStats(false)
        await model.load(eventID: eventID, api: api)
        XCTAssertFalse(model.refreshFailed)
    }

    // MARK: Item 5 — export sends first and counts the file

    /// The capture is still on this phone when the admin prepares the export. Prepare sends it
    /// first, so the file holds it, and the count is the file's.
    func testExportSendsQueuedLeadsFirstAndCountsTheFile() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Export")
        let events = try await api.listEvents()
        let event = try XCTUnwrap(events.first { $0.id == eventID })
        container.mainContext.insert(LeadRecord(eventID: eventID, email: "ada@example.com", firstName: "Ada"))
        container.mainContext.insert(LeadRecord(eventID: eventID, firstName: "No email"))
        try container.mainContext.save()

        let model = ExportModel()
        await model.prepare(event: event, format: .csv, api: api, sync: sync)
        defer { model.reset() }

        XCTAssertNotNil(model.fileURL)
        XCTAssertEqual(model.exportedCount, 1, "the CSV holds the lead with an email, sent just before")
        XCTAssertEqual(model.unsent.captures, 0)

        await model.prepare(event: event, format: .json, api: api, sync: sync)
        XCTAssertEqual(model.exportedCount, 2, "JSON holds every lead")
    }

    func testExportNamesLeadsThatStillDidNotReachTheServer() async throws {
        let api = ControlAPI(base: FakeAPI(ingestFault: .unavailable))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Offline export")
        let events = try await api.listEvents()
        let event = try XCTUnwrap(events.first { $0.id == eventID })
        container.mainContext.insert(LeadRecord(eventID: eventID, email: "ada@example.com"))
        try container.mainContext.save()

        let model = ExportModel()
        await model.prepare(event: event, format: .csv, api: api, sync: sync)
        defer { model.reset() }

        XCTAssertEqual(model.unsent.captures, 1, "the lead the server does not have is named")
        XCTAssertEqual(model.unsent.edits, 0)
        XCTAssertEqual(model.exportedCount, 0, "the count is the file's, not this phone's")
    }

    /// A lead the server has, with an edit it rejected: the file holds the lead with its older
    /// values. That is an unsent edit, not a missing lead.
    func testExportTellsAStalledEditApartFromAMissingLead() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Stalled edit")
        let events = try await api.listEvents()
        let event = try XCTUnwrap(events.first { $0.id == eventID })
        let lead = LeadRecord(eventID: eventID, email: "ada@example.com")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        XCTAssertEqual(lead.status, .synced)
        lead.notes = "rejected edit"
        lead.markDirty(.notes)
        lead.pendingEditSync = false  // as a 422 leaves it: kept dirty, not retried
        try container.mainContext.save()

        let model = ExportModel()
        await model.prepare(event: event, format: .csv, api: api, sync: sync)
        defer { model.reset() }

        XCTAssertEqual(model.unsent.captures, 0, "the lead is in the file")
        XCTAssertEqual(model.unsent.edits, 1, "its edit is not")
        XCTAssertEqual(model.exportedCount, 1)
    }

    // MARK: Item 6 — a created event survives a failed reload

    func testCreatedEventClosesTheSheetWhenTheReloadFails() async throws {
        let api = ControlAPI(base: FakeAPI())
        await api.setFailListEvents(true)
        let model = EventsModel()

        let closed = await model.create(
            event: EventCreate(name: "Booth", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"), api: api
        )

        XCTAssertTrue(closed, "the event exists, so the sheet closes and cannot create it twice")
        XCTAssertEqual(model.events.map(\.name), ["Booth"], "the server's copy is listed at once")
        XCTAssertNil(model.errorMessage)
        let calls = await api.createEventCalls
        XCTAssertEqual(calls, 1)
    }

    // MARK: Item 7 — an answer edit keeps the other answers current

    /// The teammate answered "role" after this screen opened (the refresh put it on the record);
    /// the rep then answers "next step". The answer set sent keeps the teammate's answer.
    func testEditingOneAnswerKeepsTheTeammatesOtherAnswer() throws {
        let role = UUID(), next = UUID()
        let fields = [try Self.question(role, key: "role"), try Self.question(next, key: "next_step")]
        let lead = LeadRecord(eventID: UUID())
        lead.status = .synced
        container.mainContext.insert(lead)
        lead.customValues = [LeadCustomValueIn(fieldId: role, key: "role", value: .bool(true))]

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [:], fields: fields, to: lead)
        XCTAssertTrue(lead.dirtyFields.isEmpty, "no answer touched, none sent")

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [next: "Book a demo "], fields: fields, to: lead)
        XCTAssertEqual(lead.dirtyFields, [.customValues])
        let sent = Dictionary(uniqueKeysWithValues: lead.customValues.map { ($0.fieldId, $0.value) })
        XCTAssertEqual(sent[role], .bool(true), "the teammate's answer, with its type, is kept")
        XCTAssertEqual(sent[next], .string("Book a demo"))

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [next: ""], fields: fields, to: lead)
        XCTAssertEqual(lead.customValues.map(\.fieldId), [role], "clearing one answer removes only it")
    }
}
