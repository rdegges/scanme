import Foundation
import Observation
import ScanmeKit

/// View-model for the events home (BUILD_PLAN §6.3). Owns the async list/create state and
/// talks to the API through the injected client — it can't read `@Environment` itself, so the
/// View passes `env.api` into each method.
@MainActor
@Observable
final class EventsModel {
    var events: [EventOut] = []
    var isLoading = false
    var errorMessage: String?

    /// Load the team's events. Surfaces API errors inline rather than clearing the current list,
    /// so a transient refresh failure doesn't blank the screen.
    func load(api: any ScanmeAPI) async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            events = try await api.listEvents()
        } catch let e as APIError {
            errorMessage = e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    /// Create an event, then reload so the new row appears with server-assigned fields.
    /// Returns `true` on success so the View can dismiss its create sheet.
    func create(
        name: String,
        timezone: String,
        startsAt: String,
        api: any ScanmeAPI
    ) async -> Bool {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            _ = try await api.createEvent(EventCreate(name: name, timezone: timezone, startsAt: startsAt))
            events = try await api.listEvents()
            return true
        } catch let e as APIError {
            errorMessage = e.message
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }
}
