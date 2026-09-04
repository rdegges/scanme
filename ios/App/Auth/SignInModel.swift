import Foundation
import Observation
import ScanmeKit

/// View-model for the sign-in screen. The screen is rendered from the server's
/// `GET /v1/auth/config`: which methods exist (single sign-on, email code, developer sign-in),
/// the company name, and the privacy-policy link. The build itself knows nothing about any
/// identity provider.
@MainActor
@Observable
final class SignInModel {
    enum ConfigState: Equatable {
        case loading
        /// The build bakes no server and the user has not chosen one yet (open-source Release).
        case needsServer
        case unreachable(String)
        case ready(AuthConfigResponse)
    }

    var configState: ConfigState = .loading
    var email = ""
    var code = ""
    /// Set once the server has accepted the email and issued a challenge — the view reveals
    /// the code field while this is non-nil.
    var authRequestId: UUID?
    var isLoading = false
    var errorMessage: String?
    /// A sign-in the server refused because the account is disabled: the view routes it to the
    /// device wipe instead of showing the raw message.
    var onAccountDisabled: (() -> Void)?

    var config: AuthConfigResponse? {
        if case .ready(let config) = configState { return config }
        return nil
    }

    var codeRequested: Bool { authRequestId != nil }

    var canSendCode: Bool {
        !isLoading && Normalize.email(email) != nil
    }

    var canVerify: Bool {
        !isLoading && authRequestId != nil && code.count == 6
    }

    /// Ask the server which sign-in methods it offers. Runs on appear and on Retry.
    func loadConfig(api: any ScanmeAPI) async {
        errorMessage = nil
        guard let server = BackendConfig.url else {
            configState = .needsServer
            return
        }
        configState = .loading
        do {
            configState = .ready(try await api.authConfig())
        } catch let e as APIError where e.status > 0 {
            // The server answered (for example 503 while its identity provider is down): show what
            // it said instead of blaming the network.
            configState = .unreachable(e.message)
        } catch {
            configState = .unreachable("Can't reach \(server.host() ?? server.absoluteString).")
        }
    }

    /// Request a 6-digit OTP for the entered email. Stashes the returned `authRequestId`,
    /// which the verify step replays back to the server.
    func sendCode(api: any ScanmeAPI) async {
        guard let normalized = Normalize.email(email) else {
            errorMessage = "Enter a valid email address."
            return
        }
        await run {
            let resp = try await api.emailStart(email: normalized)
            self.authRequestId = resp.authRequestId
            self.code = ""
        }
    }

    /// Verify the entered code. On success the API client stores the session tokens; we then
    /// hydrate the session via the injected `loadMe` closure so RootView re-routes.
    func verify(api: any ScanmeAPI, loadMe: @escaping () async throws -> Void) async {
        guard let authRequestId else { return }
        await run {
            _ = try await api.emailVerify(authRequestId: authRequestId, code: self.code)
            try await loadMe()
        }
    }

    /// Local development only: the server offers it when `AUTH_DEV_BYPASS` is on.
    func devSignIn(api: any ScanmeAPI, loadMe: @escaping () async throws -> Void) async {
        guard let normalized = Normalize.email(email) else {
            errorMessage = "Enter a valid email address."
            return
        }
        await run {
            _ = try await api.devSignIn(email: normalized)
            try await loadMe()
        }
    }

    /// Single sign-on: browser sheet -> code -> server exchange -> session.
    func signInWithSSO(
        config: OIDCPublicConfig, api: any ScanmeAPI, loadMe: @escaping () async throws -> Void
    ) async {
        guard !isLoading else { return }  // a double tap must not open two sheets
        await run {
            switch try await OIDCSignIn().authenticate(config: config) {
            case .cancelled:
                return
            case .success(let code, let verifier):
                _ = try await api.oidcSignIn(code: code, codeVerifier: verifier)
                try await loadMe()
            }
        }
    }

    private func run(_ body: @escaping () async throws -> Void) async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            try await body()
        } catch let e as APIError where e.isAccountDisabled {
            onAccountDisabled?()
        } catch let e as APIError {
            errorMessage = e.message
        } catch where OIDCSignIn.isCancellation(error) {
            // The rep closed the sheet: not an error worth showing.
        } catch let e as OIDCFlowError {
            errorMessage = Self.describe(e)
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private static func describe(_ error: OIDCFlowError) -> String {
        switch error {
        case .invalidRedirect: "Single sign-on is misconfigured on the server (the redirect URI is not an app link)."
        case .couldNotPresent: "Could not open the sign-in window. Try again."
        case .stateMismatch: "The sign-in response did not match this request. Try again."
        case .providerError(let detail): "Your identity provider refused the sign-in: \(detail)"
        case .missingCode: "Your identity provider did not return a sign-in code. Try again."
        }
    }
}
