import Foundation
import Observation
import ScanmeKit

/// View-model for the passwordless email OTP flow (BUILD_PLAN §6.1). The Apple path is
/// driven directly by `SignInWithAppleButton`'s completion handler in the view, since it
/// owns the per-request nonce; this model only carries the email/OTP state and calls.
@MainActor
@Observable
final class SignInModel {
    var email = ""
    var code = ""
    /// Set once the server has accepted the email and issued a challenge — the view reveals
    /// the code field while this is non-nil.
    var authRequestId: UUID?
    var isLoading = false
    var errorMessage: String?

    var codeRequested: Bool { authRequestId != nil }

    var canSendCode: Bool {
        !isLoading && Normalize.email(email) != nil
    }

    var canVerify: Bool {
        !isLoading && authRequestId != nil && code.count == 6
    }

    /// Request a 6-digit OTP for the entered email. Stashes the returned `authRequestId`,
    /// which the verify step replays back to the server.
    func sendCode(api: any ScanmeAPI) async {
        guard let normalized = Normalize.email(email) else {
            errorMessage = "Enter a valid email address."
            return
        }
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            let resp = try await api.emailStart(email: normalized)
            authRequestId = resp.authRequestId
            code = ""
        } catch let e as APIError {
            errorMessage = e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    /// Verify the entered code. On success the API client stores the session tokens; we then
    /// hydrate the session via the injected `loadMe` closure so RootView re-routes.
    func verify(api: any ScanmeAPI, loadMe: () async throws -> Void) async {
        guard let authRequestId else { return }
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            _ = try await api.emailVerify(authRequestId: authRequestId, code: code)
            try await loadMe()
        } catch let e as APIError {
            errorMessage = e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}
