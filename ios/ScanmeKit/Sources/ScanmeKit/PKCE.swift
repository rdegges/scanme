import CryptoKit
import Foundation

/// The client half of an OpenID Connect authorization-code flow with PKCE (RFC 7636).
///
/// The app never sees an identity-provider token: it opens `authorizeURL` in a system browser
/// sheet, gets a `code` back on the redirect URI, and hands `code` + `verifier` to the scanme
/// server, which does the exchange and the token checks. `state` ties the callback to this
/// request so a stray or forged redirect is rejected on the phone.
public struct PKCE: Sendable, Equatable {
    public let verifier: String
    public let challenge: String
    public let state: String

    /// A fresh verifier (43 unreserved characters from 32 random bytes) and its S256 challenge.
    public static func generate() -> PKCE {
        let verifier = base64URL(randomBytes(32))
        return PKCE(verifier: verifier, challenge: challenge(for: verifier), state: base64URL(randomBytes(16)))
    }

    /// For the RFC test vector: a PKCE built from a known verifier.
    public init(verifier: String, challenge: String, state: String) {
        self.verifier = verifier
        self.challenge = challenge
        self.state = state
    }

    public static func challenge(for verifier: String) -> String {
        base64URL(Data(SHA256.hash(data: Data(verifier.utf8))))
    }

    private static func randomBytes(_ count: Int) -> Data {
        var bytes = [UInt8](repeating: 0, count: count)
        let status = SecRandomCopyBytes(kSecRandomDefault, count, &bytes)
        precondition(status == errSecSuccess, "SecRandomCopyBytes failed (\(status))")
        return Data(bytes)
    }

    private static func base64URL(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }
}

public enum OIDCFlowError: Error, Equatable, Sendable {
    /// The redirect URI the server published cannot be handled by a browser sheet.
    case invalidRedirect
    /// The browser sheet could not be shown on this device.
    case couldNotPresent
    case stateMismatch
    case providerError(String)
    case missingCode
}

public enum OIDCFlow {
    /// The URL the browser sheet opens. Built from the server-published config, so the app
    /// carries no identity-provider knowledge of its own.
    public static func authorizeURL(config: OIDCPublicConfig, pkce: PKCE) -> URL? {
        guard var components = URLComponents(string: config.authorizationEndpoint) else { return nil }
        var items = components.queryItems ?? []
        items += [
            URLQueryItem(name: "response_type", value: "code"),
            URLQueryItem(name: "client_id", value: config.clientId),
            URLQueryItem(name: "redirect_uri", value: config.redirectUri),
            URLQueryItem(name: "scope", value: config.scopes.joined(separator: " ")),
            URLQueryItem(name: "state", value: pkce.state),
            URLQueryItem(name: "code_challenge", value: pkce.challenge),
            URLQueryItem(name: "code_challenge_method", value: "S256"),
        ]
        components.queryItems = items
        return components.url
    }

    /// The scheme the browser sheet waits for, taken from the configured redirect URI. A web
    /// scheme cannot be a custom-scheme callback, so it is refused here with a precise error
    /// instead of failing deep inside the sheet.
    public static func callbackScheme(config: OIDCPublicConfig) -> String? {
        guard let scheme = URL(string: config.redirectUri)?.scheme?.lowercased(),
              scheme != "http", scheme != "https" else { return nil }
        return scheme
    }

    /// Read the authorization code out of the redirect. The state must match this request.
    public static func code(from callback: URL, expectedState: String) throws -> String {
        guard let items = URLComponents(url: callback, resolvingAgainstBaseURL: false)?.queryItems else {
            throw OIDCFlowError.invalidRedirect
        }
        func value(_ name: String) -> String? { items.first { $0.name == name }?.value }
        // State first: a provider error response carries state too (RFC 6749 §4.1.2.1), and a
        // page inside the sheet must not be able to put text on our screen with a forged redirect.
        guard value("state") == expectedState else { throw OIDCFlowError.stateMismatch }
        if let error = value("error") {
            throw OIDCFlowError.providerError(String((value("error_description") ?? error).prefix(200)))
        }
        guard let code = value("code"), !code.isEmpty else { throw OIDCFlowError.missingCode }
        return code
    }
}
