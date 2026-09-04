import Foundation

/// Abstraction over token storage. The iOS app backs this with the Keychain
/// (`kSecAttrAccessibleAfterFirstUnlock` so the background sync worker can read it
/// while locked); tests use the in-memory implementation below.
public protocol TokenStoring: AnyObject, Sendable {
    var accessToken: String? { get set }
    var refreshToken: String? { get set }
    /// Remove both tokens. False when the store still holds one afterwards (a Keychain failure):
    /// the caller must not tell the user they are signed out cleanly.
    @discardableResult
    func clear() -> Bool
}

// Test-only; not thread-safe, but only exercised single-threaded in the check runner.
public final class InMemoryTokenStore: TokenStoring, @unchecked Sendable {
    public var accessToken: String?
    public var refreshToken: String?

    public init(accessToken: String? = nil, refreshToken: String? = nil) {
        self.accessToken = accessToken
        self.refreshToken = refreshToken
    }

    @discardableResult
    public func clear() -> Bool {
        accessToken = nil
        refreshToken = nil
        return true
    }
}
