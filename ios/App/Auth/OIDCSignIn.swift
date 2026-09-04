import AuthenticationServices
import ScanmeKit
import UIKit

/// Runs the browser half of single sign-on: opens the identity provider in a system sheet and
/// returns the authorization code plus the PKCE verifier the server needs to finish the flow.
/// The sheet shares the system browser's cookies (`prefersEphemeralWebBrowserSession = false`),
/// so a rep already signed in to the company identity provider on this phone is through in a tap.
@MainActor
final class OIDCSignIn: NSObject, ASWebAuthenticationPresentationContextProviding {
    enum Outcome {
        case success(code: String, verifier: String)
        case cancelled
    }

    /// Serializes the session's completion, `start()` failing, and task cancellation into exactly
    /// one continuation resume.
    nonisolated private final class Gate: @unchecked Sendable {
        private let lock = NSLock()
        private var continuation: CheckedContinuation<URL, Error>?
        var session: ASWebAuthenticationSession?

        init(_ continuation: CheckedContinuation<URL, Error>) { self.continuation = continuation }

        func finish(_ result: Result<URL, Error>) {
            lock.lock()
            let c = continuation
            continuation = nil
            lock.unlock()
            c?.resume(with: result)
        }
    }

    private var gate: Gate?

    func authenticate(config: OIDCPublicConfig) async throws -> Outcome {
        let pkce = PKCE.generate()
        guard let url = OIDCFlow.authorizeURL(config: config, pkce: pkce),
              let scheme = OIDCFlow.callbackScheme(config: config)
        else { throw OIDCFlowError.invalidRedirect }

        let callback: URL = try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                let gate = Gate(continuation)
                self.gate = gate
                let session = Self.makeSession(url: url, scheme: scheme, gate: gate)
                session.presentationContextProvider = self
                session.prefersEphemeralWebBrowserSession = false
                gate.session = session
                if !session.start() {
                    gate.finish(.failure(OIDCFlowError.couldNotPresent))
                }
            }
        } onCancel: {
            // The surrounding Task went away (view dismissed, app torn down): close the sheet and
            // release the continuation instead of leaking both.
            Task { @MainActor [weak self] in
                self?.gate?.session?.cancel()
                self?.gate?.finish(.failure(CancellationError()))
            }
        }
        gate = nil
        return .success(code: try OIDCFlow.code(from: callback, expectedState: pkce.state), verifier: pkce.verifier)
    }

    /// The completion handler is invoked by AuthenticationServices with no main-queue contract, so
    /// it is built in a nonisolated context and touches only the Sendable gate.
    private nonisolated static func makeSession(
        url: URL, scheme: String, gate: Gate
    ) -> ASWebAuthenticationSession {
        ASWebAuthenticationSession(url: url, callback: .customScheme(scheme)) { url, error in
            if let error {
                gate.finish(.failure(error))
            } else if let url {
                gate.finish(.success(url))
            } else {
                gate.finish(.failure(OIDCFlowError.couldNotPresent))
            }
        }
    }

    /// Map the sheet's "user tapped Cancel" (and our own task cancellation) to a quiet outcome.
    static func isCancellation(_ error: Error) -> Bool {
        error is CancellationError
            || (error as? ASWebAuthenticationSessionError)?.code == .canceledLogin
    }

    func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        UIApplication.shared.connectedScenes
            .compactMap { $0 as? UIWindowScene }
            .flatMap(\.windows)
            .first { $0.isKeyWindow } ?? ASPresentationAnchor()
    }
}
