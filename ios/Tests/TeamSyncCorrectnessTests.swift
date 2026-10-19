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
    // Gate additions: hold a send or read in flight, and fail a read or a create on demand.
    private var ingestDelay: Duration?
    private var patchDelay: Duration?
    private var listLeadsDelay: Duration?
    private var statsDelay: Duration?
    private var listLeadsError: (any Error)?
    private var failCreateEvent = false
    private var patchError: (any Error)?
    private var listEventsDelay: Duration?
    private var failExport = false
    private(set) var listEventsFinished = 0

    init(base: FakeAPI) { self.base = base }

    func setIngestDelay(_ delay: Duration?) { ingestDelay = delay }
    func setPatchDelay(_ delay: Duration?) { patchDelay = delay }
    func setListLeadsDelay(_ delay: Duration?) { listLeadsDelay = delay }
    func setStatsDelay(_ delay: Duration?) { statsDelay = delay }
    func setListLeadsError(_ error: (any Error)?) { listLeadsError = error }
    func setFailCreateEvent(_ fail: Bool) { failCreateEvent = fail }
    func setPatchError(_ error: (any Error)?) { patchError = error }
    func setListEventsDelay(_ delay: Duration?) { listEventsDelay = delay }
    func setFailExport(_ fail: Bool) { failExport = fail }

    func setFailListLeads(_ fail: Bool) { failListLeads = fail }
    func setFailListEvents(_ fail: Bool) { failListEvents = fail }
    func setFailStats(_ fail: Bool) { failStats = fail }
    func setAnswers(_ values: [LeadCustomValueOut]) { answers = values }

    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        patches.append(patch)
        if let patchDelay { try await Task.sleep(for: patchDelay) }
        if let patchError { throw patchError }
        return try await base.patchLead(id, patch)
    }
    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        if let listLeadsDelay { try await Task.sleep(for: listLeadsDelay) }
        if let listLeadsError { throw listLeadsError }
        if failListLeads { throw URLError(.notConnectedToInternet) }
        return try await base.listLeads(eventId: eventId)
    }
    func listEvents() async throws -> [EventOut] {
        if let listEventsDelay { try await Task.sleep(for: listEventsDelay) }
        defer { listEventsFinished += 1 }
        if failListEvents { throw URLError(.notConnectedToInternet) }
        return try await base.listEvents()
    }
    func createEvent(_ event: EventCreate) async throws -> EventOut {
        createEventCalls += 1
        if failCreateEvent { throw APIError(status: 503, message: "server unavailable") }
        return try await base.createEvent(event)
    }
    func lead(_ id: UUID) async throws -> LeadOut {
        var out = try await base.lead(id)
        if let answers { out.customValues = answers }
        return out
    }
    func eventStats(eventId: UUID) async throws -> EventStatsOut {
        if let statsDelay { try await Task.sleep(for: statsDelay) }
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
        if failExport { throw APIError(status: 503, message: "export unavailable") }
        return try await base.exportLeads(eventId: eventId, format: format)
    }
    func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut {
        if let ingestDelay { try await Task.sleep(for: ingestDelay) }
        return try await base.ingestLead(eventId: eventId, lead: lead)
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

    /// A 409 stalls an edit to the notes: the field stays dirty and auto-sync stops retrying it.
    /// The rep's next Save, with nothing changed on the screen, queues it again and sends exactly
    /// the notes, and nothing else.
    func testUnchangedSaveRequeuesAStalledEditAndSendsOnlyItsFields() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Stalled")
        let lead = LeadRecord(eventID: eventID, email: "ada@example.com", firstName: "Ada")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        XCTAssertEqual(lead.status, .synced)

        await api.setPatchError(APIError(status: 409, message: "lead changed"))
        LeadDetailView.commit(text: [.notes: "Call Tuesday"], hotFlag: nil, answers: [:], fields: [], to: lead)
        await sync.syncEdit(lead)
        XCTAssertFalse(lead.pendingEditSync, "precondition: the 409 stalled the edit")
        XCTAssertEqual(lead.dirtyFields, [.notes])
        XCTAssertNotNil(lead.lastError)

        await api.setPatchError(nil)
        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [:], fields: [], to: lead)
        XCTAssertTrue(lead.pendingEditSync, "Save queues the stalled edit again")
        XCTAssertNil(lead.lastError)
        XCTAssertEqual(lead.dirtyFields, [.notes], "and marks no new field")
        await sync.syncEdit(lead)

        var notesOnly = LeadPatch()
        notesOnly.notes = .set("Call Tuesday")
        let patches = await api.patches
        XCTAssertEqual(patches.count, 2)
        XCTAssertEqual(patches.last, notesOnly, "the retry carries exactly the notes")
        XCTAssertFalse(lead.pendingEditSync)
        XCTAssertTrue(lead.dirtyFields.isEmpty)
        XCTAssertNil(lead.lastError)
    }

    /// The lead screen's text fields, as `LeadDetailView` hands them to its draft.
    private static func screenText(_ r: LeadRecord) -> [LeadField: String?] {
        [.firstName: r.firstName, .lastName: r.lastName, .company: r.company, .jobTitle: r.jobTitle,
         .email: r.email, .phoneRaw: r.phoneRaw, .country: r.country, .notes: r.notes]
    }

    /// The guarantee the enrichment sync relies on, through the lead screen's Save path: the rep
    /// opens the lead, the server's lookup writes an email and a pull brings it in while the
    /// screen is open, and the rep never touches the email. An unchanged Save sends no PATCH; a
    /// Save that changes only the notes sends exactly `notes`, with no `email` key.
    func testServerWrittenEmailIsNeverSentBackByTheLeadScreensSave() async throws {
        let api = ControlAPI(base: FakeAPI(teammate: .present, enrichment: .written, enrichmentDelay: .milliseconds(300)))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Lookup")
        let grace = try await pulledTeammateLead(api, sync, eventID: eventID)
        XCTAssertNil(grace.email, "precondition: the lookup has not landed")
        var draft = LeadTextDraft(record: Self.screenText(grace))  // the screen opens now

        try await Task.sleep(for: .milliseconds(400))
        await sync.pullLeads(eventID: eventID)  // the server's write arrives by a pull
        XCTAssertEqual(grace.enrichment?.written, true)
        let written = try XCTUnwrap(grace.email)
        draft.absorb(record: Self.screenText(grace))  // as the screen's onChange does
        XCTAssertEqual(draft[.email], written, "the screen shows the server's email")

        LeadDetailView.commit(text: draft.edits, hotFlag: nil, answers: [:], fields: [], to: grace)
        XCTAssertFalse(grace.pendingEditSync, "an unchanged Save queues nothing")
        await sync.syncEdit(grace)
        var sent = await api.patches
        XCTAssertTrue(sent.isEmpty, "and sends no PATCH: \(sent)")

        draft[.notes] = "Asked for pricing"
        LeadDetailView.commit(text: draft.edits, hotFlag: nil, answers: [:], fields: [], to: grace)
        await sync.syncEdit(grace)
        sent = await api.patches
        XCTAssertEqual(sent.count, 1)
        let body = try XCTUnwrap(try JSONSerialization.jsonObject(with: JSONEncoder().encode(try XCTUnwrap(sent.first))) as? [String: Any])
        XCTAssertEqual(Set(body.keys), ["notes"], "exactly the notes go out, no email key")
        XCTAssertEqual(grace.email, written, "the server's email stays")
        let server = try await api.base.lead(try XCTUnwrap(grace.serverLeadID))
        XCTAssertEqual(server.email, written)
        sync.wipeLocalData()  // stop the lookup watcher before the store goes
    }

    /// A Save on a stalled lead re-queues its edit and clears the error, but the phone cannot store
    /// it (out of space). The failed save must leave the lead exactly as it was: still stalled,
    /// still showing why, with the same dirty fields.
    func testFailedSaveOfAStalledLeadRestoresItsErrorAndQueueState() throws {
        let lead = LeadRecord(eventID: UUID(), notes: "Call Tuesday")
        lead.status = .synced
        container.mainContext.insert(lead)
        lead.markDirty(.notes)
        lead.pendingEditSync = false
        lead.lastError = "edit not synced (409): lead changed"
        let before = (lead.lastError, lead.pendingEditSync, lead.dirtyFieldsJSON)

        XCTAssertThrowsError(try CapturePersistence.update(
            lead, in: container.mainContext, persist: { _ in throw CocoaError(.fileWriteOutOfSpace) }
        ) {
            LeadDetailView.commit(text: [:], hotFlag: nil, answers: [:], fields: [], to: lead)
            XCTAssertTrue(lead.pendingEditSync, "precondition: the Save re-queued the stalled edit")
        })

        XCTAssertEqual(lead.lastError, before.0, "the stall's error is back")
        XCTAssertEqual(lead.pendingEditSync, before.1)
        XCTAssertEqual(lead.dirtyFieldsJSON, before.2)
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

    /// An edit whose PATCH fails with a 503 sent nothing the team screens could read, so the
    /// drain must not tell them to read again.
    func testAFailedEditDoesNotSignalTheTeamScreens() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "No signal")
        let lead = LeadRecord(eventID: eventID, email: "ada@example.com")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        let before = sync.completedSyncs
        await api.setPatchError(APIError(status: 503, message: "unavailable"))
        LeadDetailView.commit(text: [.notes: "later"], hotFlag: nil, answers: [:], fields: [], to: lead)

        await sync.syncPending()

        let patches = await api.patches
        XCTAssertEqual(patches.count, 1, "the PATCH was tried")
        XCTAssertTrue(lead.pendingEditSync, "and stays queued")
        XCTAssertEqual(sync.completedSyncs, before, "nothing reached the server, so no signal")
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

    /// The first load failed, so the error is the screen. The loop's next round, which also
    /// fails, must keep the error on screen: never the spinner, so the screen does not flash.
    func testStatsLoopDuringAnOutageNeverShowsTheSpinnerOverTheError() async throws {
        let api = ControlAPI(base: FakeAPI())
        let eventID = try await makeEvent(api, "Outage")
        let model = EventStatsView.Model()
        await api.setFailStats(true)
        await model.load(eventID: eventID, api: api)
        XCTAssertNotNil(model.errorMessage)

        await api.setStatsDelay(.milliseconds(400))
        let round = Task { await model.load(eventID: eventID, api: api) }
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertFalse(model.isLoading, "no spinner while the error is on screen")
        XCTAssertNotNil(model.errorMessage, "the error stays during the round")
        await round.value
        XCTAssertFalse(model.isLoading)
        XCTAssertNotNil(model.errorMessage, "still failing: still the error")

        await api.setFailStats(false)
        await model.load(eventID: eventID, api: api)
        XCTAssertNil(model.errorMessage, "a good load replaces the error with the numbers")
        XCTAssertNotNil(model.stats)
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

    /// The export request itself fails: there is no file, so nothing may be described as "not in
    /// this file" (the sheet shows the unsent section only beside a file) and no count is kept.
    func testFailedExportRequestLeavesNoFileAndNoCount() async throws {
        let api = ControlAPI(base: FakeAPI(ingestFault: .rejected))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Failed export")
        let events = try await api.listEvents()
        let event = try XCTUnwrap(events.first { $0.id == eventID })
        let lead = LeadRecord(eventID: eventID, email: "ada@example.com")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        let model = ExportModel()
        await model.prepare(event: event, format: .csv, api: api, sync: sync)
        XCTAssertNotNil(model.fileURL)
        XCTAssertEqual(model.unsent.captures, 1)
        XCTAssertEqual(model.unsent.rejected, 1, "a 422 capture is counted as rejected")
        XCTAssertFalse(ExportFiles.isEmpty, "precondition: the first file is on disk")

        await api.setFailExport(true)
        await model.prepare(event: event, format: .csv, api: api, sync: sync)  // Prepare again
        defer { model.reset() }
        XCTAssertNil(model.fileURL, "no file")
        XCTAssertTrue(ExportFiles.isEmpty, "the earlier lead file is gone from disk too")
        XCTAssertNil(model.exportedCount, "and no count from an earlier file")
        XCTAssertEqual(model.errorMessage, "export unavailable")
    }

    /// A failed capture in its backoff window: auto-sync would skip it, so Prepare makes it due,
    /// sends it, and the file holds it.
    func testExportSendsAFailedCaptureStillInBackoff() async throws {
        try await assertExportSendsFailedCapture(attempts: 6, nextAttemptAt: .now.addingTimeInterval(60))
    }

    /// A failed capture past its retry budget: auto-sync gave up on it; Prepare sends it again.
    func testExportSendsAFailedCapturePastItsRetryBudget() async throws {
        try await assertExportSendsFailedCapture(attempts: 12, nextAttemptAt: nil)
    }

    private func assertExportSendsFailedCapture(attempts: Int, nextAttemptAt: Date?) async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Backoff export")
        let events = try await api.listEvents()
        let event = try XCTUnwrap(events.first { $0.id == eventID })
        let lead = LeadRecord(eventID: eventID, email: "ada@example.com", firstName: "Ada")
        lead.status = .failed
        lead.attempts = attempts
        lead.nextAttemptAt = nextAttemptAt
        lead.lastError = "503: server unavailable"
        container.mainContext.insert(lead)
        try container.mainContext.save()

        let model = ExportModel()
        await model.prepare(event: event, format: .json, api: api, sync: sync)
        defer { model.reset() }

        XCTAssertEqual(lead.status, .synced, "Prepare sent the failed capture")
        XCTAssertEqual(model.unsent.captures, 0)
        XCTAssertEqual(model.exportedCount, 1, "the file holds it")
    }

    // MARK: Item 6 — a created event survives a failed reload

    func testCreatedEventClosesTheSheetWhenTheReloadFails() async throws {
        let api = ControlAPI(base: FakeAPI())
        await api.setFailListEvents(true)
        await api.setListEventsDelay(.milliseconds(300))
        let model = EventsModel()

        let closed = await model.create(
            event: EventCreate(name: "Booth", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"), api: api
        )

        XCTAssertTrue(closed, "the event exists, so the sheet closes and cannot create it twice")
        let finishedAtReturn = await api.listEventsFinished
        XCTAssertEqual(finishedAtReturn, 0, "the sheet closes before the reload finishes")
        XCTAssertEqual(model.events.map(\.name), ["Booth"], "the server's copy is listed at once")
        try await Task.sleep(for: .milliseconds(600))  // the reload fails meanwhile
        let finished = await api.listEventsFinished
        XCTAssertEqual(finished, 1)
        XCTAssertEqual(model.events.map(\.name), ["Booth"], "a failed reload keeps the new event")
        XCTAssertNil(model.errorMessage)
        let calls = await api.createEventCalls
        XCTAssertEqual(calls, 1)
    }

    /// The rep signs out while the reload after a create is still in flight. The sign-out wipes
    /// the events cache; the late reload must not write the old team's events back into it.
    func testReloadAfterCreateDoesNotOutliveASignOut() async throws {
        let api = ControlAPI(base: FakeAPI())
        await api.setListEventsDelay(.milliseconds(300))
        let model = EventsModel()
        var signedIn = true
        let closed = await model.create(
            event: EventCreate(name: "Booth", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"), api: api,
            stillCurrent: { signedIn }
        )
        XCTAssertTrue(closed)
        signedIn = false
        EventsCache.clear()  // as the sign-out wipe does

        try await Task.sleep(for: .milliseconds(600))
        let finished = await api.listEventsFinished
        XCTAssertEqual(finished, 1, "the reload came back")
        XCTAssertNil(EventsCache.load(), "and did not write the signed-out team's events to disk")
    }

    // MARK: Item 7 — an answer edit keeps the other answers current

    /// A teammate's answers land while the lead screen is open. The answer the rep has not touched
    /// takes the teammate's value, the one the rep is editing keeps the rep's text, and the
    /// baseline moves, so Save sends only the rep's own edit.
    func testAnswersThatLandWhileTheScreenIsOpenFillOnlyUntouchedAnswers() throws {
        let role = UUID(), next = UUID(), budget = UUID()
        var baseline: [UUID: String] = [role: "", next: "Demo"]
        var values: [UUID: String] = [role: "", next: "Book a call"]  // the rep is editing `next`
        let latest: [UUID: String] = [role: "CISO", next: "Send pricing", budget: "Q3"]

        LeadDetailView.absorb(answers: latest, into: &values, baseline: &baseline)

        XCTAssertEqual(values[role], "CISO", "an untouched answer takes the teammate's value")
        XCTAssertEqual(values[budget], "Q3", "a new answer appears")
        XCTAssertEqual(values[next], "Book a call", "the answer the rep is editing keeps the rep's text")
        XCTAssertEqual(baseline, latest, "the baseline is the record's latest answers")
        let edited = Set(values.keys).union(baseline.keys).filter { (values[$0] ?? "") != (baseline[$0] ?? "") }
        XCTAssertEqual(edited, [next], "so Save sends only the rep's edit")
    }

    func testHotFlagThatLandsWhileTheScreenIsOpenRespectsTheRepsToggle() {
        var value = false, baseline = false
        LeadDetailView.absorb(hotFlag: true, into: &value, baseline: &baseline)
        XCTAssertTrue(value, "untouched: the teammate's flag shows")
        XCTAssertTrue(baseline)

        value = false  // the rep turns it off
        LeadDetailView.absorb(hotFlag: false, into: &value, baseline: &baseline)
        XCTAssertFalse(value)
        XCTAssertFalse(baseline, "the server now agrees, so the rep's toggle is no longer a change")

        value = true  // the rep turns it on; then a teammate's refresh says off again
        LeadDetailView.absorb(hotFlag: false, into: &value, baseline: &baseline)
        XCTAssertTrue(value, "the rep's toggle wins on screen")
        XCTAssertFalse(baseline)
    }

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

/// Acceptance-gate coverage for PR #37's seams the tests above leave open: a send already in
/// flight when the admin prepares an export, the wait's timeout, a 401 or wiped team read, the
/// rep's cleared review flag under the new whole-record refresh, the stats screen's first load
/// and cancellation, a failed create, and the edges of the per-field commit.
@MainActor
final class TeamSyncGateTests: XCTestCase {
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

    private func makeEvent(_ api: any ScanmeAPI, _ name: String) async throws -> EventOut {
        let id = try await api.createEvent(EventCreate(name: name, timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")).id
        let events = try await api.listEvents()
        return try XCTUnwrap(events.first { $0.id == id })
    }

    /// Yields the main actor until `condition` holds; fails after `timeout`.
    private func waitUntil(
        _ what: String, timeout: Duration = .seconds(5), _ condition: () async -> Bool
    ) async throws {
        let deadline = ContinuousClock.now + timeout
        while !(await condition()) {
            guard ContinuousClock.now < deadline else { return XCTFail("timed out waiting for \(what)") }
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    private func exportedJSON(_ model: ExportModel) throws -> [String: Any] {
        let url = try XCTUnwrap(model.fileURL)
        return try XCTUnwrap(try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
    }

    private static func question(_ id: UUID, key: String) throws -> CustomFieldOut {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(CustomFieldOut.self, from: Data("""
        {"id":"\(id)","key":"\(key)","label":"\(key)","field_type":"text","options":null,
         "required":false,"scope":"lead","sort_order":0}
        """.utf8))
    }

    // MARK: Export joins sends already in flight (db3e17e)

    /// The capture's own send is mid-request when the admin taps Prepare. `syncPending` skips a
    /// `.syncing` record, so without the join the export would race it and miss the lead.
    func testExportWaitsForACaptureSendAlreadyInFlight() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "In-flight capture")
        let lead = LeadRecord(eventID: event.id, email: "ada@example.com", firstName: "Ada")
        container.mainContext.insert(lead)
        try container.mainContext.save()
        await api.setIngestDelay(.milliseconds(800))
        let send = Task { await sync.sync(lead) }
        try await waitUntil("the capture send to start") { lead.status == .syncing }

        let model = ExportModel()
        await model.prepare(event: event, format: .json, api: api, sync: sync)
        defer { model.reset() }
        await send.value

        XCTAssertEqual(model.exportedCount, 1, "the lead whose send was in flight is in the file")
        XCTAssertEqual(model.unsent.captures, 0)
        XCTAssertEqual((try exportedJSON(model)["leads"] as? [[String: Any]])?.first?["first_name"] as? String, "Ada")
    }

    /// A queue drain is running (another caller's `syncPending`); Prepare's own `syncPending`
    /// would return at its `isSyncing` guard, so it has to wait for the drain first.
    func testExportWaitsForAQueueDrainAlreadyRunning() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "In-flight drain")
        for name in ["Ada", "Grace", "Katherine"] {
            container.mainContext.insert(LeadRecord(eventID: event.id, email: "\(name.lowercased())@example.com", firstName: name))
        }
        try container.mainContext.save()
        await api.setIngestDelay(.milliseconds(300))
        let drain = Task { await sync.syncPending() }
        try await waitUntil("the drain to start") { sync.isSyncing }

        let model = ExportModel()
        await model.prepare(event: event, format: .csv, api: api, sync: sync)
        defer { model.reset() }
        await drain.value

        XCTAssertEqual(model.exportedCount, 3, "every lead the running drain was sending is in the file")
        XCTAssertEqual(model.unsent.captures, 0)
    }

    /// The rep saved an edit and its PATCH is in flight when Prepare runs: the file must hold
    /// the edited value, and the edit is not reported as unsent.
    func testExportWaitsForAnEditAlreadyInFlight() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "In-flight edit")
        let lead = LeadRecord(eventID: event.id, email: "ada@example.com", firstName: "Ada")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        XCTAssertEqual(lead.status, .synced)
        LeadDetailView.commit(text: [.notes: "Wants a demo – 東京 🎉"], hotFlag: nil, answers: [:], fields: [], to: lead)
        try container.mainContext.save()
        await api.setPatchDelay(.milliseconds(800))
        let edit = Task { await sync.syncEdit(lead) }
        try await waitUntil("the PATCH to leave") { await api.patches.count == 1 }

        let model = ExportModel()
        await model.prepare(event: event, format: .json, api: api, sync: sync)
        defer { model.reset() }
        await edit.value

        let leads = try XCTUnwrap(try exportedJSON(model)["leads"] as? [[String: Any]])
        XCTAssertEqual(leads.first?["notes"] as? String, "Wants a demo – 東京 🎉", "the file holds the edit that was in flight")
        XCTAssertEqual(model.unsent.edits, 0)
        let patches = await api.patches
        XCTAssertEqual(patches.count, 1, "Prepare's own drain does not send the same edit twice")
    }

    /// A send that never answers does not hold Prepare for ever: the wait gives up at its limit.
    func testWaitForSendsInFlightGivesUpAtItsTimeout() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "Stuck send")
        let lead = LeadRecord(eventID: event.id, email: "ada@example.com")
        container.mainContext.insert(lead)
        await api.setIngestDelay(.seconds(30))
        let send = Task { await sync.sync(lead) }
        try await waitUntil("the capture send to start") { lead.status == .syncing }

        let start = ContinuousClock.now
        await sync.waitForSendsInFlight(eventID: event.id, timeout: .milliseconds(500))
        let waited = ContinuousClock.now - start

        XCTAssertGreaterThanOrEqual(waited, .milliseconds(450), "it waited for the send")
        XCTAssertLessThan(waited, .seconds(3), "and stopped at its limit")
        XCTAssertEqual(lead.status, .syncing, "the send is still going; the export will name it")
        XCTAssertEqual(sync.unsentCounts(eventID: event.id).captures, 1)
        send.cancel()
        await send.value
    }

    /// The wait is per event: a send for another event does not delay this export.
    func testWaitForSendsInFlightIgnoresAnotherEventsSend() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let exported = try await makeEvent(api, "Exported")
        let other = try await makeEvent(api, "Other booth")
        let lead = LeadRecord(eventID: other.id, email: "ada@example.com")
        container.mainContext.insert(lead)
        await api.setIngestDelay(.seconds(30))
        let send = Task { await sync.sync(lead) }
        try await waitUntil("the other event's send to start") { lead.status == .syncing }

        let start = ContinuousClock.now
        await sync.waitForSendsInFlight(eventID: exported.id, timeout: .seconds(5))
        XCTAssertLessThan(ContinuousClock.now - start, .seconds(1))
        send.cancel()
        await send.value
    }

    /// The counts are per event and tell a lead the server rejected (a capture it lacks) from a
    /// synced lead with a stalled edit.
    func testUnsentCountsArePerEventAndSplitCapturesFromEdits() async throws {
        let api = ControlAPI(base: FakeAPI(ingestFault: .rejected))
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "Counts")
        let rejected = LeadRecord(eventID: event.id, email: "bad@example.com")
        let edited = LeadRecord(eventID: event.id, email: "ada@example.com")
        edited.status = .synced
        edited.serverLeadID = UUID()
        edited.notes = "unsent"
        edited.markDirty(.notes)
        let clean = LeadRecord(eventID: event.id, email: "grace@example.com")
        clean.status = .synced
        clean.serverLeadID = UUID()
        let elsewhere = LeadRecord(eventID: UUID(), email: "elsewhere@example.com")
        [rejected, edited, clean, elsewhere].forEach(container.mainContext.insert)
        await sync.sync(rejected)
        XCTAssertNotEqual(rejected.status, .synced)

        let counts = sync.unsentCounts(eventID: event.id)
        XCTAssertEqual(counts.captures, 1, "the rejected capture; the other event's lead is not counted")
        XCTAssertEqual(counts.edits, 1, "the queued edit; a clean synced lead is not counted")
    }

    // MARK: Team read state

    func testA401TeamReadIsReportedAsFailed() async throws {
        let api = ControlAPI(base: FakeAPI(teammate: .present))
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "Expired session")
        await api.setListLeadsError(APIError(status: 401, message: "token expired"))
        await sync.pullLeads(eventID: event.id)
        let state = try XCTUnwrap(sync.pullStates[event.id])
        XCTAssertTrue(state.failed)
        XCTAssertFalse(state.isLoading)
        XCTAssertNil(state.lastRefreshed)
    }

    /// A sign-out wipes the read states; a read still in flight must not bring its entry back
    /// for the next account.
    func testAReadThatOutlivesAWipeDoesNotBringBackItsState() async throws {
        let api = ControlAPI(base: FakeAPI(teammate: .present))
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "Wiped mid-read")
        await api.setListLeadsDelay(.milliseconds(400))
        let pull = Task { await sync.pullLeads(eventID: event.id) }
        try await waitUntil("the read to start") { sync.pullStates[event.id]?.isLoading == true }

        XCTAssertTrue(sync.wipeLocalData())
        await pull.value

        XCTAssertNil(sync.pullStates[event.id], "no state from the wiped session")
        XCTAssertTrue(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).isEmpty, "and no rows")
    }

    /// A drain that sent only an edit still tells the list and stats to read again.
    func testADrainThatSentOnlyAnEditSignalsTheTeamScreens() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "Edit signal")
        let lead = LeadRecord(eventID: event.id, email: "ada@example.com")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        let before = sync.completedSyncs
        LeadDetailView.commit(text: [.company: "Northwind"], hotFlag: nil, answers: [:], fields: [], to: lead)

        await sync.syncPending()

        let patches = await api.patches
        XCTAssertEqual(patches.count, 1)
        XCTAssertEqual(sync.completedSyncs, before + 1)
        XCTAssertFalse(lead.pendingEditSync)
    }

    // MARK: Whole-record refresh keeps the rep's cleared review flag (I6)

    /// `refreshFromServer` used to keep `needsReview` by checking `pendingEditSync`; it now relies
    /// on the field being dirty. A Save on a needs-review lead clears and dirties it, so a refresh
    /// before the PATCH lands must not raise the flag again, while the teammate's other
    /// corrections still land.
    func testRefreshKeepsTheReviewFlagTheRepClearedUntilItsPatchLands() async throws {
        let base = FakeAPI(teammate: .present)
        let api = ControlAPI(base: base)
        let sync = SyncService(api: api, context: container.mainContext)
        let event = try await makeEvent(api, "Review")
        await sync.pullLeads(eventID: event.id)
        let grace = try XCTUnwrap(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).first)
        let serverID = try XCTUnwrap(grace.serverLeadID)
        var flag = LeadPatch()
        flag.needsReview = .set(true)
        _ = try await base.patchLead(serverID, flag)
        await sync.refreshFromServer(grace)
        XCTAssertTrue(grace.needsReview, "precondition: the server's review flag landed")

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [:], fields: [], to: grace)
        XCTAssertEqual(grace.dirtyFields, [.needsReview], "Save completes review and sends only that")
        var teammate = LeadPatch()
        teammate.company = .set("Northwind Bank")
        _ = try await base.patchLead(serverID, teammate)

        await sync.refreshFromServer(grace)

        XCTAssertFalse(grace.needsReview, "the rep's cleared flag is kept until its PATCH lands")
        XCTAssertEqual(grace.company, "Northwind Bank", "the teammate's correction still lands")
    }

    // MARK: Stats first load and cancellation

    func testStatsFirstLoadFailureShowsTheErrorAndTheNextGoodLoadClearsIt() async throws {
        let api = ControlAPI(base: FakeAPI())
        let event = try await makeEvent(api, "Board")
        let model = EventStatsView.Model()
        await api.setFailStats(true)
        await model.load(eventID: event.id, api: api)
        XCTAssertNotNil(model.errorMessage, "with nothing on screen, the failure is the screen")
        XCTAssertFalse(model.refreshFailed)
        XCTAssertFalse(model.isLoading)

        await api.setFailStats(false)
        await model.load(eventID: event.id, api: api)
        XCTAssertNil(model.errorMessage)
        XCTAssertNotNil(model.stats)
        XCTAssertFalse(model.refreshFailed)
    }

    /// Leaving the screen cancels the load: that is not an error to show next time.
    func testCancelledStatsLoadShowsNoError() async throws {
        let api = ControlAPI(base: FakeAPI())
        let event = try await makeEvent(api, "Board")
        let model = EventStatsView.Model()
        await model.load(eventID: event.id, api: api)
        await api.setStatsDelay(.seconds(5))
        let first = Task { await model.load(eventID: event.id, api: api) }
        try await Task.sleep(for: .milliseconds(100))
        first.cancel()
        await first.value
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(model.refreshFailed, "a cancelled refresh is not a failed one")
        XCTAssertNotNil(model.stats, "the numbers stay")

        let fresh = EventStatsView.Model()
        let initial = Task { await fresh.load(eventID: event.id, api: api) }
        try await Task.sleep(for: .milliseconds(100))
        initial.cancel()
        await initial.value
        XCTAssertNil(fresh.errorMessage, "a cancelled first load shows no error")
        XCTAssertFalse(fresh.isLoading)
    }

    // MARK: Event create

    func testFailedCreateKeepsTheSheetOpenAndListsNothing() async throws {
        let api = ControlAPI(base: FakeAPI())
        await api.setFailCreateEvent(true)
        let model = EventsModel()
        let closed = await model.create(
            event: EventCreate(name: "Booth", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"), api: api
        )
        XCTAssertFalse(closed, "no event exists, so the sheet stays for a retry")
        XCTAssertTrue(model.events.isEmpty)
        XCTAssertEqual(model.errorMessage, "server unavailable")
    }

    func testCreatedEventIsListedOnceWhenTheReloadSucceeds() async throws {
        let api = ControlAPI(base: FakeAPI())
        await api.setListEventsDelay(.milliseconds(300))
        let model = EventsModel()
        let closed = await model.create(
            event: EventCreate(name: "Booth", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"), api: api
        )
        XCTAssertTrue(closed)
        let finishedAtReturn = await api.listEventsFinished
        XCTAssertEqual(finishedAtReturn, 0, "create returns before the reload finishes")
        try await waitUntil("the reload to land") { await api.listEventsFinished == 1 }
        try await Task.sleep(for: .milliseconds(100))  // its write runs on the main actor next
        XCTAssertEqual(model.events.filter { $0.name == "Booth" }.count, 1, "the inserted copy is replaced, not doubled")
        XCTAssertFalse(model.showingCached)
        XCTAssertNil(model.errorMessage)
    }

    // MARK: Per-field commit edges

    func testCommitOfOnlyTheHotFlagSendsOnlyTheHotFlag() throws {
        let lead = LeadRecord(eventID: UUID(), company: "US Navy", hotFlag: false)
        lead.status = .synced
        container.mainContext.insert(lead)
        LeadDetailView.commit(text: [:], hotFlag: true, answers: [:], fields: [], to: lead)
        XCTAssertEqual(lead.dirtyFields, [.hotFlag])
        var patch = LeadPatch()
        patch.hotFlag = .set(true)
        XCTAssertEqual(lead.toLeadPatch(), patch)
    }

    /// The hot flag passed equals the stored one (a teammate set it meanwhile): nothing to send.
    func testCommitOfAHotFlagThatAlreadyMatchesSendsNothing() throws {
        let lead = LeadRecord(eventID: UUID(), hotFlag: true)
        lead.status = .synced
        container.mainContext.insert(lead)
        LeadDetailView.commit(text: [:], hotFlag: true, answers: [:], fields: [], to: lead)
        XCTAssertTrue(lead.dirtyFields.isEmpty)
        XCTAssertFalse(lead.pendingEditSync)
    }

    /// Answers that change nothing (blank over no answer, the stored value with spaces round it,
    /// or a field this event no longer has) mark nothing; a unicode answer is stored exactly.
    func testCommitOfAnswersThatChangeNothingSendsNothing() throws {
        let role = UUID(), next = UUID(), gone = UUID()
        let fields = [try Self.question(role, key: "role"), try Self.question(next, key: "next_step")]
        let lead = LeadRecord(eventID: UUID())
        lead.status = .synced
        container.mainContext.insert(lead)
        lead.customValues = [LeadCustomValueIn(fieldId: role, key: "role", value: .string("CISO"))]

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [next: "   ", role: " CISO ", gone: "x"], fields: fields, to: lead)
        XCTAssertTrue(lead.dirtyFields.isEmpty, "\(lead.customValues)")
        XCTAssertFalse(lead.pendingEditSync)

        LeadDetailView.commit(text: [:], hotFlag: nil, answers: [next: "Café – 東京 🎉"], fields: fields, to: lead)
        XCTAssertEqual(lead.dirtyFields, [.customValues])
        let byID = Dictionary(uniqueKeysWithValues: lead.customValues.map { ($0.fieldId, $0.value) })
        XCTAssertEqual(byID[next], .string("Café – 東京 🎉"))
        XCTAssertEqual(byID[role], .string("CISO"))
        XCTAssertFalse(byID.keys.contains(gone), "an answer for a field the event no longer has is not sent")
    }
}

/// Second acceptance-gate round (after the REVISE at db3e17e): the drain's new "sent something"
/// read across a sign-out, the auth-fatal edit path, the enrichment-sync guarantee through the
/// watcher (not only a pull), and overlapping stats loads.
@MainActor
final class TeamSyncGateRound2Tests: XCTestCase {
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

    private func waitUntil(
        _ what: String, timeout: Duration = .seconds(5), _ condition: () async -> Bool
    ) async throws {
        let deadline = ContinuousClock.now + timeout
        while !(await condition()) {
            guard ContinuousClock.now < deadline else { return XCTFail("timed out waiting for \(what)") }
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    private static func screenText(_ r: LeadRecord) -> [LeadField: String?] {
        [.firstName: r.firstName, .lastName: r.lastName, .company: r.company, .jobTitle: r.jobTitle,
         .email: r.email, .phoneRaw: r.phoneRaw, .country: r.country, .notes: r.notes]
    }

    // MARK: The drain's "sent something" check across a sign-out

    /// `syncPending` now reads every drained record's status after the loop. A sign-out mid-drain
    /// batch-deletes those records; the drain must still end cleanly and write nothing back.
    func testSignOutDuringADrainEndsTheDrainCleanly() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Wiped drain")
        let ada = LeadRecord(eventID: eventID, email: "ada@example.com", firstName: "Ada")
        let grace = LeadRecord(eventID: eventID, email: "grace@example.com", firstName: "Grace")
        [ada, grace].forEach(container.mainContext.insert)
        try container.mainContext.save()
        await api.setIngestDelay(.milliseconds(400))
        let drain = Task { await sync.syncPending() }
        try await waitUntil("the first send to leave") { ada.status == .syncing || grace.status == .syncing }

        XCTAssertTrue(sync.wipeLocalData())
        await drain.value

        XCTAssertFalse(sync.isSyncing)
        XCTAssertTrue(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).isEmpty,
                      "the wiped leads are not written back by the drain")
        XCTAssertTrue(sync.pullStates.isEmpty)
    }

    // MARK: syncEdit's auth-fatal path

    /// A 401 on the PATCH ends the edit run: nothing landed, so it reports no send, keeps the
    /// edit queued for after re-auth, and the drain does not tell the team screens to read.
    func testUnauthorizedPatchKeepsTheEditQueuedAndSignalsNothing() async throws {
        let api = ControlAPI(base: FakeAPI())
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Expired edit")
        let lead = LeadRecord(eventID: eventID, email: "ada@example.com", firstName: "Ada")
        container.mainContext.insert(lead)
        await sync.sync(lead)
        XCTAssertEqual(lead.status, .synced)
        let before = sync.completedSyncs
        await api.setPatchError(APIError(status: 401, message: "token expired"))
        LeadDetailView.commit(text: [.notes: "Call Tuesday"], hotFlag: nil, answers: [:], fields: [], to: lead)

        let sent = await sync.syncEdit(lead)
        XCTAssertFalse(sent, "a rejected PATCH is not a send")
        XCTAssertTrue(lead.pendingEditSync, "the edit stays queued for after re-auth")
        XCTAssertEqual(lead.dirtyFields, [.notes])
        XCTAssertNil(lead.lastError, "a 401 is not a stalled edit")

        await sync.syncPending()
        XCTAssertEqual(sync.completedSyncs, before, "nothing landed, so the team screens are not told to read")

        await api.setPatchError(nil)
        let resent = await sync.syncEdit(lead)
        XCTAssertTrue(resent)
        XCTAssertFalse(lead.pendingEditSync)
        XCTAssertTrue(lead.dirtyFields.isEmpty)
    }

    /// A capture the server rejects in a drain sent nothing either.
    func testADrainWhoseOnlyCaptureIsRejectedSignalsNothing() async throws {
        let api = ControlAPI(base: FakeAPI(ingestFault: .rejected))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "Rejected drain")
        container.mainContext.insert(LeadRecord(eventID: eventID, email: "bad@example.com"))
        try container.mainContext.save()

        await sync.syncPending()

        XCTAssertEqual(sync.completedSyncs, 0)
        XCTAssertEqual(sync.unsentCounts(eventID: eventID).rejected, 1)
    }

    // MARK: The #40 guarantee through the enrichment watcher

    /// #40's stated limit: before this branch, a Save with no change PATCHed every field, which
    /// could send `email: null` over the email the lookup wrote. Here the email arrives through
    /// the enrichment watcher (not a pull) while the lead screen is open. An unchanged Save, and
    /// a stored edit flag with no dirty field (an older build's Save), both send nothing; a notes
    /// Save sends only the notes. The server keeps the written email throughout.
    func testWatcherWrittenEmailSurvivesAnUnchangedSaveAndALegacyEditFlag() async throws {
        let base = FakeAPI(teammate: .present, enrichment: .written, enrichmentDelay: .milliseconds(200))
        let api = ControlAPI(base: base)
        let sync = SyncService(api: api, context: container.mainContext,
                               enrichmentPollInterval: .milliseconds(50))
        defer { _ = sync.wipeLocalData() }
        let eventID = try await makeEvent(api, "Watched lookup")
        await sync.pullLeads(eventID: eventID)
        let grace = try XCTUnwrap(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).first { $0.firstName == "Grace" })
        let serverID = try XCTUnwrap(grace.serverLeadID)
        XCTAssertNil(grace.email, "precondition: the lookup has not landed")
        var draft = LeadTextDraft(record: Self.screenText(grace))  // the screen opens now

        let watch = try XCTUnwrap(sync.enrichmentWatch(for: serverID), "the pull starts the watcher")
        await watch.value
        let written = try XCTUnwrap(grace.email, "the watcher applied the lookup's email")
        XCTAssertTrue(grace.dirtyFields.isEmpty, "a server write is not a local edit")
        draft.absorb(record: Self.screenText(grace))

        LeadDetailView.commit(text: draft.edits, hotFlag: nil, answers: [:], fields: [], to: grace)
        XCTAssertFalse(grace.pendingEditSync, "an unchanged Save queues nothing")

        grace.pendingEditSync = true  // what an older build's unchanged Save left in the store
        await sync.syncPending()
        var patches = await api.patches
        XCTAssertTrue(patches.isEmpty, "no PATCH, so no email: null: \(patches)")
        XCTAssertFalse(grace.pendingEditSync, "the empty flag is dropped")

        draft[.notes] = "Asked for pricing"
        LeadDetailView.commit(text: draft.edits, hotFlag: nil, answers: [:], fields: [], to: grace)
        await sync.syncEdit(grace)
        patches = await api.patches
        var notesOnly = LeadPatch()
        notesOnly.notes = .set("Asked for pricing")
        XCTAssertEqual(patches, [notesOnly])
        let server = try await base.lead(serverID)
        XCTAssertEqual(server.email, written, "the server keeps the lookup's email")
        XCTAssertEqual(grace.email, written)
    }

    /// The merge kept both wipe steps: a sign-out while the watcher runs and a team read is in
    /// flight drops the watcher, the read's state, and the rows, and the late read writes nothing.
    func testSignOutStopsTheWatcherAndTheReadTogether() async throws {
        let base = FakeAPI(teammate: .present, enrichment: .written, enrichmentDelay: .seconds(5))
        let api = ControlAPI(base: base)
        let sync = SyncService(api: api, context: container.mainContext,
                               enrichmentPollInterval: .milliseconds(50))
        let eventID = try await makeEvent(api, "Wipe both")
        await sync.pullLeads(eventID: eventID)
        let grace = try XCTUnwrap(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).first)
        let serverID = try XCTUnwrap(grace.serverLeadID)
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: serverID))
        await api.setListLeadsDelay(.milliseconds(400))
        let pull = Task { await sync.pullLeads(eventID: eventID) }
        try await waitUntil("the read to start") { sync.pullStates[eventID]?.isLoading == true }

        XCTAssertTrue(sync.wipeLocalData())
        await pull.value
        await watch.value

        XCTAssertNil(sync.enrichmentWatch(for: serverID))
        XCTAssertNil(sync.pullStates[eventID])
        XCTAssertTrue(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).isEmpty)
    }

    // MARK: Overlapping stats loads

    /// The 12 s loop, the after-sync read, pull to refresh, and Retry can each start a stats load
    /// while another is running. An older load that fails after a newer one succeeded should not
    /// put the "Couldn't refresh" notice over the newer numbers: the model applies only the
    /// newest load's answer.
    func testAnOlderFailedStatsLoadDoesNotOverrideANewerSuccess() async throws {
        let api = ControlAPI(base: FakeAPI())
        let eventID = try await makeEvent(api, "Overlap")
        let model = EventStatsView.Model()
        await model.load(eventID: eventID, api: api)
        XCTAssertNotNil(model.stats)

        await api.setStatsDelay(.milliseconds(600))
        let older = Task { await model.load(eventID: eventID, api: api) }
        try await Task.sleep(for: .milliseconds(50))
        await api.setStatsDelay(nil)
        await model.load(eventID: eventID, api: api)  // the newer load lands first
        XCTAssertFalse(model.refreshFailed)
        await api.setFailStats(true)  // the older one fails when it wakes
        await older.value

        XCTAssertFalse(model.refreshFailed, "an older failure must not mark the newer numbers stale")
    }
}
