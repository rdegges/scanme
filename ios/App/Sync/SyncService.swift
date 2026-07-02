import Foundation
import Observation
import ScanmeKit
import SwiftData

/// Drains the offline lead queue to the backend (BUILD_PLAN §11). Every send carries the
/// record's `clientUUID` as the Idempotency-Key, so retries are safe. v1 syncs in the
/// foreground on launch / reconnect / after each capture; a file-backed background
/// `URLSession` for image uploads is the M1 production path.
@MainActor
@Observable
final class SyncService {
    private let api: any ScanmeAPI
    private let context: ModelContext
    private let policy = RetryPolicy()
    private(set) var isSyncing = false
    private(set) var pendingCount = 0

    init(api: any ScanmeAPI, context: ModelContext) {
        self.api = api
        self.context = context
        refreshPendingCount()
    }

    func refreshPendingCount() {
        let synced = SyncStatus.synced.rawValue
        let descriptor = FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.statusRaw != synced })
        pendingCount = (try? context.fetchCount(descriptor)) ?? 0
    }

    /// Send all not-yet-sent records (pending/failed — NOT in-flight `.syncing`), oldest first,
    /// then resume any synced-but-still-extracting leads. Excluding `.syncing` is what prevents a
    /// refresh / scene-active sync from double-sending a lead an immediate capture sync is already
    /// mid-flight on (which would reuse the idempotency key with a different image → a 422 wedge).
    func syncPending() async {
        guard !isSyncing else { return }
        isSyncing = true
        defer { isSyncing = false }

        let pending = SyncStatus.pending.rawValue
        let failed = SyncStatus.failed.rawValue
        var unsent = FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw == pending || $0.statusRaw == failed },
            sortBy: [SortDescriptor(\.capturedAt, order: .forward)]
        )
        unsent.fetchLimit = 200
        for record in (try? context.fetch(unsent)) ?? [] where policy.shouldRetry(afterAttempt: record.attempts) {
            await send(record)
        }

        // Resume extraction for leads that synced but whose extraction was still pending (e.g. a
        // poll timeout, or a just-drained offline photo lead). Fetch synced leads and filter in
        // Swift: a #Predicate comparing the OPTIONAL `extractionStateRaw` to a non-optional string
        // silently matches nothing in SwiftData, which stranded photo leads as never-merged.
        let synced = SyncStatus.synced.rawValue
        let syncedLeads = FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.statusRaw == synced })
        for record in (try? context.fetch(syncedLeads)) ?? [] {
            guard let id = record.serverLeadID, record.imageObjectKey != nil,
                  record.extractionState == .pending else { continue }
            await pollAndMerge(record, serverId: id, maxAttempts: 2)
        }

        // Push any rep edits to already-synced leads (PATCH, not re-ingest).
        let edited = FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw == synced && $0.pendingEditSync == true }
        )
        for record in (try? context.fetch(edited)) ?? [] {
            await syncEdit(record)
        }
        refreshPendingCount()
    }

    /// PATCH an already-synced lead the rep edited. No-op if it never synced (the pending ingest
    /// carries the edits). Clears the flag on success; leaves it set to retry on failure.
    func syncEdit(_ lead: LeadRecord) async {
        guard lead.pendingEditSync, let serverId = lead.serverLeadID else { return }
        do {
            _ = try await api.patchLead(serverId, lead.toLeadPatch())
            lead.pendingEditSync = false
            lead.lastError = nil
            try? context.save()
        } catch let error as APIError where (400..<500).contains(error.status) && error.status != 429 {
            // Non-retryable (e.g. an invalid field → 422). Drop the patch to avoid an endless
            // retry loop; the local edit stands and the rep can re-edit to fix it.
            lead.pendingEditSync = false
            lead.lastError = "edit not synced (\(error.status)): \(error.message)"
            try? context.save()
        } catch {
            // Transient (5xx / network / 429) — leave pendingEditSync set; syncPending retries.
        }
    }

    /// Sync a single record immediately after capture; for a photo lead, poll extraction to
    /// completion for responsive feedback (one lead, so no queue starvation).
    func sync(_ record: LeadRecord) async {
        await send(record)
        if record.status == .synced, record.extractionState == .pending, let id = record.serverLeadID {
            await pollAndMerge(record, serverId: id, maxAttempts: 12)
        }
        refreshPendingCount()
    }

    /// Pull the latest server state for an already-synced lead and merge it into the local record
    /// (rep-edits-win: only fills empty fields). Lets the review screen show extracted fields
    /// reliably on open, independent of the background poll's timing.
    func refreshFromServer(_ record: LeadRecord) async {
        guard let serverId = record.serverLeadID,
              let lead = try? await api.lead(serverId) else { return }
        mergeExtracted(lead, into: record)
        record.needsReview = lead.needsReview
        if let state = lead.extractionState { record.extractionState = ExtractionState(rawValue: state) }
        try? context.save()
    }

    private func send(_ record: LeadRecord) async {
        record.status = .syncing
        record.attempts += 1
        try? context.save()
        do {
            // 1) A photo capture carries a local image — presign + file-backed PUT first, then
            //    attach the object key to the lead. Skipped on retry once the key is set.
            if record.imageObjectKey == nil, let path = record.imageLocalPath {
                let presign = try await api.presignUpload(contentType: "image/jpeg", ext: "jpg")
                guard let uploadURL = URL(string: presign.uploadUrl) else {
                    throw APIError(status: -1, message: "bad upload URL")
                }
                try await api.uploadImage(
                    to: uploadURL, fileURL: URL(fileURLWithPath: path), contentType: "image/jpeg"
                )
                record.imageObjectKey = presign.objectKey
                try? context.save()
            }

            // 2) Ingest the lead (idempotent on clientUUID; carries the image object key).
            let out = try await api.ingestLead(eventId: record.eventID, lead: record.toLeadCreate())
            record.status = .synced
            record.serverLeadID = out.id
            record.syncedAt = .now
            record.lastError = nil
            if let state = out.extractionState {
                record.extractionState = ExtractionState(rawValue: state)
            }
            try? context.save()
            // Extraction is async; the caller (sync/syncPending) polls + merges it.
        } catch let error as APIError {
            record.status = .failed
            record.lastError = "\(error.status): \(error.message)"
        } catch {
            record.status = .failed
            record.lastError = error.localizedDescription
        }
        try? context.save()
    }

    /// Poll the lead's extraction status up to `maxAttempts` times; on a terminal result pull the
    /// merged server lead and fold the extracted fields into the local record (rep-edits-win: only
    /// fill empty fields). If the merge fetch fails transiently, leave the record extracting so a
    /// later poll retries rather than losing the fields. Times out still-pending → resumed later.
    private func pollAndMerge(_ record: LeadRecord, serverId: UUID, maxAttempts: Int) async {
        for attempt in 0..<maxAttempts {
            if let status = try? await api.extractionStatus(leadId: serverId),
               let state = status.extractionState, state != ExtractionState.pending.rawValue {
                if state == ExtractionState.done.rawValue || state == ExtractionState.needsReview.rawValue {
                    guard let lead = try? await api.lead(serverId) else { return }  // retry later
                    mergeExtracted(lead, into: record)
                }
                record.needsReview = status.needsReview
                record.extractionState = ExtractionState(rawValue: state) ?? .done
                try? context.save()
                return
            }
            if attempt < maxAttempts - 1 { try? await Task.sleep(for: .seconds(1.5)) }
        }
    }

    private func mergeExtracted(_ lead: LeadOut, into record: LeadRecord) {
        func fill(_ current: String?, _ extracted: String?) -> String? {
            (current?.isEmpty ?? true) ? extracted : current
        }
        record.email = fill(record.email, lead.email)
        record.firstName = fill(record.firstName, lead.firstName)
        record.lastName = fill(record.lastName, lead.lastName)
        record.company = fill(record.company, lead.company)
        record.jobTitle = fill(record.jobTitle, lead.jobTitle)
        record.country = fill(record.country, lead.country)
    }
}
