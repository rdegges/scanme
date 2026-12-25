import Foundation
import Observation
import ScanmeKit
import SwiftData

/// Drains the offline lead queue to the backend (BUILD_PLAN §6.3). Every send carries the record's
/// `clientUUID` as the Idempotency-Key, so retries are safe.
///
/// Hardened against the ways a booth lead gets lost or stranded (red-team findings):
/// - Retryable failures back off (`nextAttemptAt`) so a burst of pull-to-refresh / foreground cycles
///   can't burn the 12-attempt budget in seconds; non-retryable 4xx are marked terminal and skipped
///   by auto-sync (the rep retries manually) instead of looping to the attempt cliff (I1).
/// - A mid-shift refresh-token expiry (a 401 that survives APIClient's one refresh) is reported by
///   the client itself; the app re-auths, the lead stays `pending` (no attempt burned) and drains
///   after sign-in, instead of silently marching to Failed all afternoon (I2).
/// - `send()` is re-entrant-guarded so an immediate `sync()` and a `syncPending()` can't double-send
///   the same record (which would reuse the idempotency key with a different image → a 422 wedge) (I3).
/// - The on-disk capture image is deleted once it's no longer needed (I4).
/// - A failed extraction is surfaced as review-required, not a blank Synced lead (I5).
/// - A stale extraction poll can't un-clear a review flag the rep just cleared (I6).
@MainActor
@Observable
final class SyncService {
    private let api: any ScanmeAPI
    private let context: ModelContext
    private let policy = RetryPolicy()
    private(set) var isSyncing = false
    private(set) var pendingCount = 0
    /// Leads whose send hit a terminal or repeated failure; the events home and list call them out.
    private(set) var failedCount = 0
    // One PATCH round per lead at a time (by client uuid); the round re-checks dirty fields when
    // it finishes, so an edit made while a request is in flight goes out next.
    private var editsInFlight: Set<UUID> = []
    // Per event: at most one server read is in flight. Overlapping reads can land in any order,
    // and an older answer applied after a newer one brings back a deleted lead or drops a live
    // one. With one read at a time, the answer applied last is always the newest.
    private var pullTasks: [UUID: Task<Void, Never>] = [:]
    // Events whose pull was asked for while a read was in flight. That read may predate what the
    // caller wants to see, so the running pull reads once more before it ends.
    private var pullAgain: Set<UUID> = []
    /// How each event's team refresh stands, so a screen can tell "nothing new" from "could not
    /// reach the server" and say so beside the rows it already has.
    struct PullState: Equatable {
        var isLoading = false
        /// The last read failed; the rows are what this phone already had.
        var failed = false
        /// When a read last succeeded.
        var lastRefreshed: Date?
    }
    private(set) var pullStates: [UUID: PullState] = [:]
    /// Bumped when a sync run sent something, so a screen showing the team's numbers reads them
    /// again with the rep's own changes in.
    private(set) var completedSyncs = 0
    /// How often a screen showing the team's leads or stats reads them again while it is visible
    /// and the app is in front: several reps capture at once, and a teammate's lead should
    /// appear without a pull.
    static let teamRefreshInterval: Duration = .seconds(12)
    /// Bumped by every local wipe. A poll or refresh captures it before its first await and
    /// stops if it changed: a batch delete does not mark held records deleted, and `sealed`
    /// is false again as soon as the next account signs in, so neither can tell a response
    /// that outlived the sign-out from a live one.
    private var sessionGeneration = 0
    /// Server email lookups being watched, by server lead id: at most one watcher per lead. The
    /// token lets a finished watcher remove only its own entry.
    private var enrichmentWatches: [UUID: (token: UUID, task: Task<Void, Never>)] = [:]
    /// Leads whose watch ran out of time. Only a relaunch watches them again; pulls still update them.
    private var enrichmentWatchExpired: Set<UUID> = []
    /// At most this many watchers start from sync paths (pulls, ingest, polls, launch), so a pull of
    /// many queued leads cannot fan out into one read every 4 s per lead. An open lead screen
    /// ignores the cap.
    private static let maxBackgroundEnrichmentWatches = 3
    private let enrichmentPollInterval: Duration
    private let enrichmentWatchLimit: Duration
    /// Called when auth is fatally expired (a 401 the single token refresh couldn't fix). The app
    /// wires this to sign-out / re-auth. Leads are left `pending` so they drain after re-sign-in.

    init(
        api: any ScanmeAPI, context: ModelContext,
        enrichmentPollInterval: Duration = .seconds(4), enrichmentWatchLimit: Duration = .seconds(360)
    ) {
        self.api = api
        self.context = context
        self.enrichmentPollInterval = enrichmentPollInterval
        self.enrichmentWatchLimit = enrichmentWatchLimit
        // A process killed during upload/ingest leaves a durable "syncing" state. No request
        // from that process is still running; retry its original idempotency key on launch.
        let interrupted = SyncStatus.syncing.rawValue
        if let records = try? context.fetch(FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw == interrupted }
        )) {
            for record in records { record.status = .pending }
            try? context.save()
        }
        refreshPendingCount()
    }

    // No actor-isolated teardown is needed. Avoid the inferred isolated-deinit back-deploy
    // crash on older iOS runtimes when released outside a Swift task (swiftlang/swift#88036).
    nonisolated deinit { }

    /// Queued: waiting, in flight, or failed but still retried. Failed: what needs the rep (a
    /// rejected ingest, a spent retry budget, or a stalled edit). `SyncDisplay` decides; the two
    /// never overlap.
    func refreshPendingCount() {
        let synced = SyncStatus.synced.rawValue
        // Every lead that is not plainly synced; a synced lead counts only with a stalled edit.
        let candidates = (try? context.fetch(FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw != synced || ($0.pendingEditSync == false && $0.dirtyFieldsJSON != nil) }
        ))) ?? []
        let shown = candidates.map(\.syncDisplay)
        pendingCount = shown.filter { $0 == .queued || $0 == .syncing }.count
        failedCount = shown.filter { $0 == .failed }.count
    }

    /// Delete a lead for the team (server first, then this phone). A lead the server no longer has
    /// is treated as deleted. Returns nil on success, otherwise the message to show.
    func deleteLead(_ record: LeadRecord) async -> String? {
        if let serverId = record.serverLeadID {
            do {
                try await api.deleteLead(serverId)
            } catch let e as APIError where e.status == 404 {
                // Already gone on the server: fall through and remove the local copy.
            } catch let e as APIError {
                return e.status == 403 ? "Only the person who captured this lead, or an admin, can delete it." : e.message
            } catch {
                return error.localizedDescription
            }
        }
        ImageStore.delete(path: record.imageLocalPath)
        context.delete(record)
        try? context.save()
        refreshPendingCount()
        return nil
    }

    /// Send all not-yet-sent records (pending/failed — NOT in-flight `.syncing`), oldest first, then
    /// resume extraction, drain edits, and reclaim disk. Excluding `.syncing` (plus the per-record
    /// guard in `send`) is what prevents a refresh / scene-active sync from double-sending a lead an
    /// immediate capture sync is already mid-flight on.
    func syncPending() async {
        guard !sealed, !isSyncing else { return }
        isSyncing = true
        defer { isSyncing = false }

        let pending = SyncStatus.pending.rawValue
        let failed = SyncStatus.failed.rawValue
        let unsent = FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw == pending || $0.statusRaw == failed },
            sortBy: [SortDescriptor(\.capturedAt, order: .forward)]
        )
        let now = Date.now
        // Apply the work limit after eligibility: 200 old terminal failures must not starve
        // a newer capture or a retry that is actually due.
        let due = ((try? context.fetch(unsent)) ?? []).filter { isDue($0, now: now) }.prefix(200)
        for record in due {
            await send(record)
        }
        // Only a send the server accepted changes what the team screens would read.
        var sentSomething = due.contains { $0.status == .synced }

        // Resume extraction for leads that synced but whose extraction was still pending (poll
        // timeout, or a just-drained offline photo lead). Fetch synced leads + filter in Swift: a
        // #Predicate comparing the OPTIONAL `extractionStateRaw` silently matches nothing in SwiftData.
        let synced = SyncStatus.synced.rawValue
        let syncedLeads = FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.statusRaw == synced })
        for record in (try? context.fetch(syncedLeads)) ?? [] {
            if let id = record.serverLeadID, record.imageObjectKey != nil,
               record.extractionState == .pending {
                await pollAndMerge(record, serverId: id, maxAttempts: 2)
            }
            // Resume an email lookup that was still running when the app last stopped.
            watchEnrichment(record)
        }

        // Push any rep edits to already-synced leads (PATCH, not re-ingest).
        let edited = FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw == synced && $0.pendingEditSync == true }
        )
        for record in (try? context.fetch(edited)) ?? [] {
            if await syncEdit(record) { sentSomething = true }
        }
        refreshPendingCount()
        if sentSomething { completedSyncs += 1 }
    }

    /// Auto-sync eligibility: pending is always due; a retryable failure is due only past its backoff
    /// gate and within the attempt budget; a non-retryable failure is never auto-retried (manual only).
    private func isDue(_ record: LeadRecord, now: Date) -> Bool {
        switch record.status {
        case .pending: return true
        case .failed:
            guard !record.nonRetryable, policy.shouldRetry(afterAttempt: record.attempts) else { return false }
            if let next = record.nextAttemptAt { return next <= now }
            return true
        case .syncing, .synced: return false
        }
    }

    /// PATCH an already-synced lead the rep edited. No-op if it never synced (the pending ingest
    /// carries the edits). Sends the dirty fields, round after round, until none are left or a
    /// request fails; leaves the flag set to retry a transient failure. Returns true when at least
    /// one PATCH succeeded.
    @discardableResult
    func syncEdit(_ lead: LeadRecord) async -> Bool {
        guard !sealed else { return false }
        guard lead.pendingEditSync, let serverId = lead.serverLeadID else { return false }
        let generation = sessionGeneration
        guard !editsInFlight.contains(lead.clientUUID) else { return false }
        editsInFlight.insert(lead.clientUUID)
        defer { editsInFlight.remove(lead.clientUUID) }
        // The flag without a dirty field names nothing to send: a store written before per-field
        // tracking, or an older build's Save with no changes. Sending the whole record would put
        // this phone's snapshot over every newer server value (a teammate's edit, an enrichment
        // result), so drop the flag and let the next pull bring the server's copy.
        guard !lead.dirtyFields.isEmpty else {
            lead.pendingEditSync = false
            try? context.save()
            return false
        }
        var patched = false
        while lead.pendingEditSync, !lead.isDeleted {
            let sent = lead.dirtyFields
            let before = lead.toLeadCreate(), beforeNeedsReview = lead.needsReview
            do {
                let updated = try await api.patchLead(
                    serverId, LeadPatch(before, needsReview: beforeNeedsReview, dirty: sent)
                )
                guard isLive(lead, since: generation) else { return false }
                patched = true
                // Only fields still holding the value we sent become clean; one edited again while
                // the request was in flight stays dirty and goes out in the next round.
                let clean = LeadPatch.unchanged(
                    sent, before: before, beforeNeedsReview: beforeNeedsReview,
                    after: lead.toLeadCreate(), afterNeedsReview: lead.needsReview
                )
                lead.dirtyFields.subtract(clean)
                lead.pendingEditSync = !lead.dirtyFields.isEmpty
                lead.apply(updated, preserving: lead.dirtyFields)
                lead.lastError = nil
                try? context.save()
            } catch let error as APIError where error.status == 401 {
                return patched  // I2: auth-fatal; the client reported it, the edit stays queued for after re-auth
            } catch let error as APIError where (400..<500).contains(error.status) && error.status != 429 {
                // Non-retryable (a 422, or a 409 the server will keep rejecting). Stop retrying, but
                // keep the fields dirty so a pull does not overwrite the rep's edit; saving the lead
                // again re-queues it, and the list shows the error until then.
                lead.pendingEditSync = false
                lead.lastError = "edit not synced (\(error.status)): \(error.message)"
                try? context.save()
                return patched
            } catch {
                return patched  // Transient (5xx / network / 429): pendingEditSync stays set; syncPending retries.
            }
        }
        return patched
    }

    /// Pull the event's full lead list and reconcile it into the local store: teammates' leads
    /// appear, their edits land on fields the rep has not changed here, and leads deleted on the
    /// server disappear. `LeadReconciler` (ScanmeKit) holds the rules; this applies them. A failed
    /// pull changes nothing.
    ///
    /// Returns once a server read that started after this call has been applied (or has failed).
    /// A call made while the event's pull is in flight joins it and gets one more read, so
    /// pull to refresh never returns with an answer older than the gesture.
    func pullLeads(eventID: UUID) async {
        guard !sealed else { return }
        if let running = pullTasks[eventID] {
            pullAgain.insert(eventID)
            await running.value
            return
        }
        // Unstructured on purpose: a caller whose task is cancelled (the event screen when the
        // rep navigates away) must not cancel the read the other callers are waiting on.
        let task = Task {
            repeat {
                pullAgain.remove(eventID)
                await pullOnce(eventID: eventID)
            } while pullAgain.contains(eventID)
            // No await between the last check and this line, so a caller that arrives later
            // either gets the rerun above or finds no entry and starts a new pull.
            pullTasks[eventID] = nil
        }
        pullTasks[eventID] = task
        await task.value
    }

    private func pullOnce(eventID: UUID) async {
        guard !sealed else { return }
        let session = sessionGeneration
        pullStates[eventID, default: PullState()].isLoading = true
        // A wipe clears the states; a read that outlived it must not bring its entry back.
        defer { if session == sessionGeneration { pullStates[eventID]?.isLoading = false } }
        // Only leads the server already knew when the request left can be proven deleted by its
        // answer. A capture whose ingest lands while the pull is in flight is absent from it.
        let knownToServer = Set(((try? context.fetch(
            FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID })
        )) ?? []).filter { $0.serverLeadID != nil }.map(\.clientUUID))
        let response: LeadListResponse?
        do {
            response = try await api.listLeads(eventId: eventID)
        } catch let error as APIError where error.status == 401 {
            // The client reported the dead session; nothing here to reconcile.
            if session == sessionGeneration { pullStates[eventID]?.failed = true }
            return
        } catch {
            response = nil
        }
        guard session == sessionGeneration, !sealed else { return }  // a wipe happened meanwhile
        // A failed pull changes no lead; it is only recorded, so the screen can say so.
        guard let response else { pullStates[eventID]?.failed = true; return }
        pullStates[eventID]?.failed = false
        pullStates[eventID]?.lastRefreshed = .now
        let local = (try? context.fetch(
            FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID })
        )) ?? []
        let byClient = Dictionary(uniqueKeysWithValues: local.map { ($0.clientUUID, $0) })
        let snapshots = local.map {
            LocalLeadSnapshot(clientUUID: $0.clientUUID, serverLeadID: $0.serverLeadID, dirtyFields: $0.dirtyFields)
        }
        // Complete only when the server says the list is whole; a capped or paged response must
        // never make a lead missing from it look deleted.
        let complete = response.count == response.leads.count
        // Images come off disk only after the rows that pointed at them are durably gone.
        var imagesToDelete: [String] = []
        var applied: [LeadRecord] = []
        for action in LeadReconciler.plan(local: snapshots, server: response.leads, complete: complete) {
            switch action {
            case .update(let clientUUID, let lead, let preserving):
                if let record = byClient[clientUUID] {
                    record.apply(lead, preserving: preserving)
                    applied.append(record)
                }
            case .create(let lead):
                let record = LeadRecord.from(lead)
                context.insert(record)
                applied.append(record)
            case .remove(let clientUUID):
                guard knownToServer.contains(clientUUID) else { continue }
                if let record = byClient[clientUUID] {
                    if let path = record.imageLocalPath { imagesToDelete.append(path) }
                    context.delete(record)
                }
            case .merge(let duplicate, let into):
                if let dup = byClient[duplicate], let survivor = byClient[into] {
                    // The duplicate's unsynced edits move over, except where the survivor has its own.
                    for field in dup.dirtyFields where !survivor.dirtyFields.contains(field) {
                        survivor.copy(field, from: dup)
                        survivor.markDirty(field)
                    }
                    if survivor.imageLocalPath == nil {
                        survivor.imageLocalPath = dup.imageLocalPath
                    } else if let path = dup.imageLocalPath {
                        imagesToDelete.append(path)
                    }
                    context.delete(dup)
                }
            }
        }
        if (try? context.save()) != nil {
            imagesToDelete.forEach { ImageStore.delete(path: $0) }
        }
        applied.filter { !$0.isDeleted }.forEach { watchEnrichment($0) }
        refreshPendingCount()
    }

    /// Sync a single record immediately after capture; for a photo lead, poll extraction to
    /// completion for responsive feedback (one lead, so no queue starvation).
    func sync(_ record: LeadRecord) async {
        guard !sealed else { discardSealed(record); return }
        await send(record)
        if record.status == .synced, record.extractionState == .pending, let id = record.serverLeadID {
            await pollAndMerge(record, serverId: id, maxAttempts: 12)
        }
        refreshPendingCount()
        if record.status == .synced { completedSyncs += 1 }
    }

    /// Manual retry from the UI: clear the failure bookkeeping and re-queue immediately. Always
    /// available so a stranded lead (attempt cliff, or a non-retryable error the rep has since
    /// fixed) is never permanently lost (I1).
    func retry(_ record: LeadRecord) async {
        record.attempts = 0
        record.nonRetryable = false
        record.nextAttemptAt = nil
        record.lastError = nil
        record.status = .pending
        try? context.save()
        refreshPendingCount()
        await sync(record)
    }

    /// Pull the latest server state for an already-synced lead and apply it to the local record,
    /// as a list pull does: a teammate's corrections, notes, answers, and hot flag all land, and
    /// only the fields the rep changed here and has not synced keep the rep's values. Lets the
    /// lead screen open on the team's current copy.
    func refreshFromServer(_ record: LeadRecord) async {
        guard !sealed, !record.isDeleted, let serverId = record.serverLeadID else { return }
        let generation = sessionGeneration
        guard let lead = try? await api.lead(serverId) else { return }
        // The fetch may outlive a sign-out (and a different account's sign-in): never write a
        // stale response into a wiped record or another account's store.
        guard isLive(record, since: generation) else { return }
        // I6: a review flag the rep cleared is dirty until its PATCH lands, so it is preserved.
        record.apply(lead, preserving: record.dirtyFields)
        try? context.save()
        // The rep is looking at this lead: watch it even past the cap or an earlier timeout.
        watchEnrichment(record, onScreen: true)
    }

    private func send(_ record: LeadRecord) async {
        guard !sealed, !record.isDeleted else { return }
        guard record.status != .syncing else { return }  // I3: per-record re-entrancy guard
        let generation = sessionGeneration
        record.status = .syncing
        try? context.save()
        do {
            // 1) A photo capture carries a local image — presign + file-backed PUT first, then attach
            //    the object key. Skipped on retry once the key is set.
            if record.imageObjectKey == nil, let path = record.imageLocalPath {
                let presign = try await api.presignUpload(contentType: "image/jpeg", ext: "jpg")
                guard isLive(record, since: generation) else { return }
                guard let uploadURL = URL(string: presign.uploadUrl) else {
                    throw APIError(status: -1, message: "bad upload URL")
                }
                try await api.uploadImage(
                    to: uploadURL, fileURL: URL(fileURLWithPath: path), contentType: "image/jpeg"
                )
                guard isLive(record, since: generation) else { return }
                record.imageObjectKey = presign.objectKey
                try? context.save()
            }

            // 2) Ingest the lead (idempotent on clientUUID; carries the image object key).
            let out = try await api.ingestLead(eventId: record.eventID, lead: record.toLeadCreate())
            guard isLive(record, since: generation) else { return }
            record.status = .synced
            record.serverLeadID = out.id
            // Who captured it, as the server recorded it, so "Mine" and delete rights are right at once.
            record.capturedBy = out.capturedBy
            record.capturedByName = out.capturedByName
            record.syncedAt = .now
            record.lastError = nil
            record.attempts = 0
            record.nextAttemptAt = nil
            record.nonRetryable = false
            if let state = out.extractionState {
                record.extractionState = ExtractionState(rawValue: state)
            }
            record.serverUpdatedAt = out.updatedAt
            record.needsReview = out.needsReview
            // A lead sent without an email may have its lookup queued with it.
            record.enrichment = out.enrichment
            try? context.save()
            watchEnrichment(record)
            // Extraction is async; the caller (sync/syncPending) polls + merges it.
            // An edit made while the ingest was in flight now has a server id to PATCH against.
            if record.pendingEditSync { await syncEdit(record) }
        } catch let error as APIError where error.isCaptureImageExpired && record.imageLocalPath != nil {
            // An upload can expire while the lead waits offline before ingest. The rejected
            // transaction stored no receipt; retry this same capture with a fresh upload.
            record.imageObjectKey = nil
            fail(record, status: -1, message: "Re-uploading the saved original photo…")
        } catch let error as APIError where error.status == 401 {
            // I2: a 401 escapes only after APIClient's single refresh failed → auth is dead. Don't
            // burn an attempt or mark Failed; leave it pending to drain after re-auth, and re-auth.
            record.status = .pending
            record.lastError = LeadRecord.signInExpiredMessage
            try? context.save()
        } catch let error as APIError {
            fail(record, status: error.status, message: "\(error.status): \(error.message)")
        } catch {
            fail(record, status: -1, message: error.localizedDescription)
        }
        try? context.save()
    }

    /// Record a failed send: count the attempt, classify retryable vs terminal, and schedule the
    /// backoff gate for retryable errors (I1).
    private func fail(_ record: LeadRecord, status: Int, message: String) {
        record.status = .failed
        record.attempts += 1
        record.lastError = message
        // 4xx (except 429) is the server permanently rejecting this body — don't auto-loop it.
        record.nonRetryable = (400..<500).contains(status) && status != 429
        record.nextAttemptAt = record.nonRetryable
            ? nil
            : Date.now.addingTimeInterval(policy.delay(forAttempt: record.attempts))
    }

    /// Poll the lead's extraction status up to `maxAttempts` times; on a terminal result pull the
    /// merged server lead and fold in the extracted fields (rep-edits-win). A `.failed` extraction is
    /// surfaced as review-required so the rep knows to enter the badge by hand (I5).
    private func pollAndMerge(_ record: LeadRecord, serverId: UUID, maxAttempts: Int) async {
        let generation = sessionGeneration
        for attempt in 0..<maxAttempts {
            // Each await can outlive a sign-out; a late response must not touch a wiped record.
            guard isLive(record, since: generation) else { return }
            if let status = try? await api.extractionStatus(leadId: serverId),
               let state = status.extractionState, state != ExtractionState.pending.rawValue {
                guard isLive(record, since: generation) else { return }
                if state == ExtractionState.done.rawValue || state == ExtractionState.needsReview.rawValue {
                    guard let lead = try? await api.lead(serverId) else { return }  // retry later
                    guard isLive(record, since: generation) else { return }
                    mergeExtracted(lead, into: record)
                    // An extraction that found no email may have queued a lookup.
                    watchEnrichment(record)
                }
                let resolved = ExtractionState(rawValue: state) ?? .done
                record.extractionState = resolved
                // I5: a failed extraction has no fields — flag it for manual entry rather than
                // leaving a blank, green "Synced" lead the rep assumes captured. I6: never un-clear
                // a flag the rep already cleared + queued.
                if !record.pendingEditSync {
                    record.needsReview = (resolved == .failed) ? true : status.needsReview
                }
                try? context.save()
                return
            }
            if attempt < maxAttempts - 1 { try? await Task.sleep(for: .seconds(1.5)) }
        }
    }

    /// Fill the fields the rep left empty from the server's extraction. A field the rep edited
    /// here and has not synced is left alone (an emptied field stays empty), and a response older
    /// than the server state already applied is ignored.
    /// True while a response started in `generation` may still be applied to `record`: no wipe
    /// happened since, the store is not sealed, and the record was not explicitly deleted.
    private func isLive(_ record: LeadRecord, since generation: Int) -> Bool {
        generation == sessionGeneration && !sealed && !record.isDeleted
    }

    /// Callers check `isLive` first; this only applies the rep-edits-win and staleness rules.
    private func mergeExtracted(_ lead: LeadOut, into record: LeadRecord) {
        guard record.isCurrent(lead.updatedAt) else { return }
        record.hasCaptureImage = lead.hasCaptureImage ?? (lead.sourceType == "photo" || lead.extractionState != nil)
        let dirty = record.dirtyFields
        func fill(_ field: LeadField, _ keyPath: ReferenceWritableKeyPath<LeadRecord, String?>, _ extracted: String?) {
            guard !dirty.contains(field), record[keyPath: keyPath]?.isEmpty ?? true else { return }
            record[keyPath: keyPath] = extracted
        }
        fill(.email, \.email, lead.email)
        fill(.firstName, \.firstName, lead.firstName)
        fill(.lastName, \.lastName, lead.lastName)
        fill(.company, \.company, lead.company)
        fill(.jobTitle, \.jobTitle, lead.jobTitle)
        fill(.country, \.country, lead.country)
        // Who touched it, as of this fetch: the card must not name a stale editor.
        record.capturedBy = lead.capturedBy
        record.capturedByName = lead.capturedByName
        record.updatedBy = lead.updatedBy
        record.updatedByName = lead.updatedByName
        record.serverUpdatedAt = lead.updatedAt
        record.enrichment = lead.enrichment
    }

    /// Follow the server's email lookup for a synced lead until it ends, so its result reaches the
    /// list and an open lead screen with no refresh. One watcher per server lead: it reads the lead
    /// every `enrichmentPollInterval` and applies it like a pull (`apply(preserving:)`), so a field
    /// the rep changed here and has not synced, the email included, is never overwritten. It stops
    /// when the lookup ends, after `enrichmentWatchLimit`, or on a wipe.
    ///
    /// Sync paths start at most `maxBackgroundEnrichmentWatches` watchers and skip a lead whose
    /// watch timed out; a lead skipped for the cap is tried again on the next pull. `onScreen`
    /// (the lead screen opening) ignores both limits.
    func watchEnrichment(_ record: LeadRecord, onScreen: Bool = false) {
        guard !sealed, !record.isDeleted, record.status == .synced, let id = record.serverLeadID,
              record.enrichment?.isInFlight == true, enrichmentWatches[id] == nil else { return }
        if !onScreen {
            guard enrichmentWatches.count < Self.maxBackgroundEnrichmentWatches,
                  !enrichmentWatchExpired.contains(id) else { return }
        }
        enrichmentWatchExpired.remove(id)
        let generation = sessionGeneration
        let token = UUID()
        let task = Task { [weak self] in
            await self?.followEnrichment(record, serverId: id, since: generation)
            if self?.enrichmentWatches[id]?.token == token { self?.enrichmentWatches[id] = nil }
        }
        enrichmentWatches[id] = (token, task)
    }

    /// The running watcher for a server lead, if any (tests await it).
    func enrichmentWatch(for serverLeadID: UUID) -> Task<Void, Never>? {
        enrichmentWatches[serverLeadID]?.task
    }

    private func followEnrichment(_ record: LeadRecord, serverId: UUID, since generation: Int) async {
        let deadline = ContinuousClock.now.advanced(by: enrichmentWatchLimit)
        while ContinuousClock.now < deadline {
            do { try await Task.sleep(for: enrichmentPollInterval) } catch { return }  // a wipe cancelled it
            guard isLive(record, since: generation) else { return }
            let lead: LeadOut
            do {
                lead = try await api.lead(serverId)
            } catch let error as APIError where error.status == 401 || error.status == 404 {
                return  // the session ended, or the lead is gone; a pull reconciles it
            } catch {
                continue  // transient: ask again on the next tick
            }
            guard isLive(record, since: generation) else { return }
            record.apply(lead, preserving: record.dirtyFields)
            try? context.save()
            if record.enrichment?.isInFlight != true { return }
        }
        enrichmentWatchExpired.insert(serverId)
    }

    // Originals remain available for review, including offline. Local deletion belongs to
    // explicit lead removal / reconciliation or the session-wide wipe below.

    /// Remove everything this device holds for the deployment: every lead, every badge photo, and
    /// the cached event list. Used on sign-out, on a server-confirmed deactivation, and when a
    /// different account signs in on this phone. The leads themselves stay on the server.
    /// Returns whether everything was removed. On failure the owner marker stays, so the next
    /// sign-in tries again instead of adopting the leftovers.
    @discardableResult
    func wipeLocalData() -> Bool {
        sealed = true
        sessionGeneration += 1  // every in-flight send, edit, pull, poll, and refresh drops its response
        pullAgain.removeAll()
        pullStates.removeAll()
        enrichmentWatches.values.forEach { $0.task.cancel() }
        enrichmentWatches.removeAll()
        enrichmentWatchExpired.removeAll()
        var ok = true
        do {
            try context.delete(model: LeadRecord.self)
            try context.save()
        } catch {
            ok = false
        }
        let images = (try? FileManager.default.contentsOfDirectory(at: ImageStore.directory, includingPropertiesForKeys: nil)) ?? []
        for url in images where (try? FileManager.default.removeItem(at: url)) == nil {
            ok = false
        }
        EventsCache.clear()
        EventDetailCache.clear()
        MeCache.clear()
        ExportFiles.removeAll()
        URLCache.shared.removeAllCachedResponses()
        if ok { LocalDataOwner.clear() }
        refreshPendingCount()
        return ok
    }

    /// True from a wipe until an account claims the device: a capture task that outlived the
    /// sign-out, or a pull that was in flight, must not write the team's data back.
    private(set) var sealed = false

    func unseal() { sealed = false }

    /// A record inserted after the wipe by a task that was still running: remove it and its photo.
    private func discardSealed(_ record: LeadRecord) {
        ImageStore.delete(path: record.imageLocalPath)
        context.delete(record)
        try? context.save()
    }

    /// One event's leads this phone has not fully sent: captures the server does not have yet (of
    /// them, the ones it rejected and auto-sync will not retry), and synced leads with an edit
    /// still queued or stalled. An export prepared now lacks the captures entirely and holds the
    /// edited leads' older server values.
    func unsentCounts(eventID: UUID) -> (captures: Int, rejected: Int, edits: Int) {
        let leads = eventLeads(eventID)
        let unsent = leads.filter { $0.status != .synced }
        return (
            unsent.count,
            unsent.filter(\.nonRetryable).count,
            leads.filter { $0.status == .synced && ($0.pendingEditSync || $0.dirtyFieldsJSON != nil) }.count
        )
    }

    /// Make every retryable failed capture of this event due now, as a manual Retry does, without
    /// sending it: the caller's `syncPending` sends them. A capture in backoff or past its attempt
    /// budget would otherwise be skipped. Captures the server rejected (non-retryable) stay as they
    /// are; they are reported apart.
    func requeueFailedCaptures(eventID: UUID) {
        let failed = eventLeads(eventID).filter { $0.status == .failed && !$0.nonRetryable }
        guard !failed.isEmpty else { return }
        for record in failed {
            record.attempts = 0
            record.nextAttemptAt = nil
            record.lastError = nil
            record.status = .pending
        }
        try? context.save()
        refreshPendingCount()
    }

    /// Wait (up to `timeout`) for a queue drain, a capture's send, or an edit already in flight for
    /// this event, so a caller that needs the server to have them does not race them.
    func waitForSendsInFlight(eventID: UUID, timeout: Duration = .seconds(20)) async {
        let deadline = ContinuousClock.now + timeout
        while isSyncing || eventLeads(eventID).contains(where: { $0.status == .syncing || editsInFlight.contains($0.clientUUID) }) {
            guard ContinuousClock.now < deadline else { return }
            do { try await Task.sleep(for: .milliseconds(200)) } catch { return }
        }
    }

    private func eventLeads(_ eventID: UUID) -> [LeadRecord] {
        (try? context.fetch(FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID }))) ?? []
    }

    /// How much this device holds: every lead, the ones never sent to the server, and the synced
    /// ones with an edit not yet sent. The last two are what a sign-out would lose.
    func localCounts() -> (leads: Int, unsynced: Int, pendingEdits: Int) {
        let all = (try? context.fetch(FetchDescriptor<LeadRecord>())) ?? []
        return (
            all.count,
            all.filter { $0.status != .synced }.count,
            all.filter { $0.status == .synced && $0.pendingEditSync }.count
        )
    }
}
