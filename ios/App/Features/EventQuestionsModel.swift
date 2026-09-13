import Observation
import ScanmeKit
import SwiftUI

/// Questions belong to the event and remain available through a cold launch offline.
/// An unavailable definition is different from an event with no questions.
@MainActor
@Observable
final class EventQuestionsModel {
    var fields: [CustomFieldOut] = []
    var isReady = false
    var isLoading = false
    var message: String?

    func load(eventID: UUID, api: any ScanmeAPI) async {
        if let cached = EventDetailCache.load(eventID) { apply(cached) }
        isLoading = true
        message = nil
        defer { isLoading = false }
        do {
            let detail = try await api.event(eventID)
            guard !Task.isCancelled else { return }
            apply(detail)
            EventDetailCache.save(detail)
        } catch {
            guard !Task.isCancelled else { return }
            message = isReady
                ? "Using saved event questions. Your answers will sync when you're connected."
                : "Connect once to download this event's questions before saving a lead."
        }
    }

    private func apply(_ detail: EventDetail) {
        fields = detail.customFields.filter { $0.scope == "lead" }.sorted { $0.sortOrder < $1.sortOrder }
        isReady = true
    }
}
