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
    /// True while the list on screen is the on-disk copy from the last successful load (no signal
    /// at the venue). The rep can still open an event and capture; leads queue as usual.
    var showingCached = false
    /// Active (the booth list) or Past (archived). Filtered here over the full list, so the choice
    /// works offline and switching is instant.
    var scope: EventScope = .active

    var visible: [EventOut] { events.filter { scope.matches(status: $0.status) } }

    /// Load the team's events. Shows the cached list first when there is nothing on screen, then
    /// the server's. A failure keeps whatever is showing: the cache with a note, or the current
    /// list with the error inline, never a blank screen.
    func load(api: any ScanmeAPI) async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        if events.isEmpty, let cached = EventsCache.load(), !cached.isEmpty {
            events = cached
            showingCached = true
        }
        do {
            let fresh = try await api.listEvents()
            guard !Task.isCancelled else { return }  // the screen is gone (signed out): keep nothing
            events = fresh
            showingCached = false
            EventsCache.save(events)
        } catch let e as APIError {
            if !showingCached { errorMessage = e.message }
        } catch {
            if !showingCached { errorMessage = error.localizedDescription }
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
            showingCached = false
            EventsCache.save(events)
            scope = .active  // the new event is active; do not hide it behind Past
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
