import Foundation
import Observation
import ScanmeKit
import SwiftData

/// Drains the offline lead queue to the backend (BUILD_PLAN §11). Every send carries the record's
/// `clientUUID` as the Idempotency-Key, so retries are safe.
///
/// Hardened against the ways a booth lead gets lost or stranded (ELEVATION_PLAN Wave 1 / red-team):
/// - Retryable failures back off (`nextAttemptAt`) so a burst of pull-to-refresh / foreground cycles
///   can't burn the 12-attempt budget in seconds; non-retryable 4xx are marked terminal and skipped
///   by auto-sync (the rep retries manually) instead of looping to the attempt cliff (I1).
/// - A mid-shift refresh-token expiry (a 401 that survives APIClient's one refresh) signals
///   `onAuthExpired` → the app re-auths; the lead stays `pending` (no attempt burned) and drains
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
    /// Called when auth is fatally expired (a 401 the single token refresh couldn't fix). The app
    /// wires this to sign-out / re-auth. Leads are left `pending` so they drain after re-sign-in.
    var onAuthExpired: (() -> Void)?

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

    /// Send all not-yet-sent records (pending/failed — NOT in-flight `.syncing`), oldest first, then
    /// resume extraction, drain edits, and reclaim disk. Excluding `.syncing` (plus the per-record
    /// guard in `send`) is what prevents a refresh / scene-active sync from double-sending a lead an
    /// immediate capture sync is already mid-flight on.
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
        let now = Date.now
        for record in (try? context.fetch(unsent)) ?? [] where isDue(record, now: now) {
            await send(record)
        }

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
            reclaimImageIfDone(record)  // I4: drop the local JPEG once it's no longer needed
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
    /// carries the edits). Clears the flag on success; leaves it set to retry on failure.
    func syncEdit(_ lead: LeadRecord) async {
        guard lead.pendingEditSync, let serverId = lead.serverLeadID else { return }
        do {
            _ = try await api.patchLead(serverId, lead.toLeadPatch())
            lead.pendingEditSync = false
            lead.lastError = nil
            try? context.save()
            reclaimImageIfDone(lead)
        } catch let error as APIError where error.status == 401 {
            onAuthExpired?()  // I2: auth-fatal; keep the edit queued to retry after re-auth
        } catch let error as APIError where (400..<500).contains(error.status) && error.status != 429 {
            // Non-retryable (e.g. an invalid field → 422). Drop the patch to avoid an endless retry
            // loop; the local edit stands and the rep can re-edit to fix it.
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

    /// Pull the latest server state for an already-synced lead and merge it into the local record
    /// (rep-edits-win: only fills empty fields). Lets the review screen show extracted fields on open.
    func refreshFromServer(_ record: LeadRecord) async {
        guard let serverId = record.serverLeadID,
              let lead = try? await api.lead(serverId) else { return }
        mergeExtracted(lead, into: record)
        if let state = lead.extractionState { record.extractionState = ExtractionState(rawValue: state) }
        // I6: don't let a server snapshot un-clear a review flag the rep just cleared (and queued a
        // PATCH for) — the rep's edit owns the cleared state until it syncs.
        if !record.pendingEditSync { record.needsReview = lead.needsReview }
        try? context.save()
        reclaimImageIfDone(record)
    }

    private func send(_ record: LeadRecord) async {
        guard record.status != .syncing else { return }  // I3: per-record re-entrancy guard
        record.status = .syncing
        try? context.save()
        do {
            // 1) A photo capture carries a local image — presign + file-backed PUT first, then attach
            //    the object key. Skipped on retry once the key is set.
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
            record.attempts = 0
            record.nextAttemptAt = nil
            record.nonRetryable = false
            if let state = out.extractionState {
                record.extractionState = ExtractionState(rawValue: state)
            }
            try? context.save()
            // Extraction is async; the caller (sync/syncPending) polls + merges it.
        } catch let error as APIError where error.status == 401 {
            // I2: a 401 escapes only after APIClient's single refresh failed → auth is dead. Don't
            // burn an attempt or mark Failed; leave it pending to drain after re-auth, and re-auth.
            record.status = .pending
            record.lastError = "Sign-in expired — sign in again to sync."
            try? context.save()
            onAuthExpired?()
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
        for attempt in 0..<maxAttempts {
            if let status = try? await api.extractionStatus(leadId: serverId),
               let state = status.extractionState, state != ExtractionState.pending.rawValue {
                if state == ExtractionState.done.rawValue || state == ExtractionState.needsReview.rawValue {
                    guard let lead = try? await api.lead(serverId) else { return }  // retry later
                    mergeExtracted(lead, into: record)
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
                reclaimImageIfDone(record)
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

    /// Delete the on-disk capture image once it's no longer needed (I4): the lead has synced and
    /// extraction finished cleanly (`.done`, not flagged for review). Photos for needs-review /
    /// failed leads are KEPT so the rep can transcribe the badge by hand. `imageObjectKey` is
    /// retained regardless (it's just a reference, not PII).
    private func reclaimImageIfDone(_ record: LeadRecord) {
        guard record.status == .synced, let path = record.imageLocalPath,
              record.extractionState == .done, !record.needsReview else { return }
        ImageStore.delete(path: path)
        record.imageLocalPath = nil
        try? context.save()
    }
}
