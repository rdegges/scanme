import Observation
import ScanmeKit

/// View model for org creation. M0 has no self-serve join — a signed-in user with no
/// active tenant creates the org here; admins add additional members server-side.
/// Methods take the `APIClient` as a parameter because the model can't read @Environment.
@MainActor
@Observable
final class OrgSetupModel {
    var name = ""
    var isLoading = false
    var errorMessage: String?

    /// Whitespace-only names shouldn't reach the server; mirror the trimmed value for the CTA.
    var trimmedName: String {
        name.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var canSubmit: Bool { !trimmedName.isEmpty && !isLoading }

    /// Create the team, then reload `me` so RootView re-routes to events. The view passes
    /// `env.api` and an `onCreated` closure that performs `try await env.loadMe()`.
    func create(api: any ScanmeAPI, onCreated: () async throws -> Void) async {
        guard canSubmit else { return }
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            _ = try await api.createTeam(name: trimmedName)
            try await onCreated()
        } catch let e as APIError {
            errorMessage = e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}
