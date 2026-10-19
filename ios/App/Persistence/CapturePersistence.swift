import Foundation
import ScanmeKit
import SwiftData

/// Only acknowledge a capture once it has reached durable local storage.
enum CapturePersistence {
    static let failureMessage = "Your lead could not be saved on this iPhone. Free up storage and try again. Your form is still here."

    @MainActor
    static func save(_ context: ModelContext) throws {
        #if DEBUG
        if ProcessInfo.processInfo.environment["UITEST_SAVE_FAILS"] == "1" {
            throw CocoaError(.fileWriteOutOfSpace)
        }
        #endif
        try context.save()
    }

    /// Restore only this edit if persistence fails. A context-wide rollback could discard
    /// another capture; leaving mutated values in memory could let the sync loop upload them.
    @MainActor
    static func update(
        _ lead: LeadRecord, in context: ModelContext,
        persist: @MainActor (ModelContext) throws -> Void = CapturePersistence.save,
        changes: () -> Void
    ) throws {
        let before = LeadRecord(eventID: lead.eventID)
        for field in LeadField.allCases { before.copy(field, from: lead) }
        let dirty = lead.dirtyFieldsJSON
        let pending = lead.pendingEditSync
        let lastError = lead.lastError  // Save clears it when it re-queues a stalled edit
        changes()
        do {
            try persist(context)
        } catch {
            for field in LeadField.allCases { lead.copy(field, from: before) }
            lead.dirtyFieldsJSON = dirty
            lead.pendingEditSync = pending
            lead.lastError = lastError
            throw error
        }
    }
}
