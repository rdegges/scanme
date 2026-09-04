import Foundation
import ScanmeKit
import Security

/// TokenStoring backed by the iOS Keychain. Uses `kSecAttrAccessibleAfterFirstUnlock` so the
/// background sync worker can read the access token while the device is locked (BUILD_PLAN §6.2).
/// Tokens never touch UserDefaults.
///
/// Simulator caveat: an adhoc-signed Simulator build (the norm for `xcodebuild`/CI, which can't
/// embed a provisioning-backed `application-identifier`) has no default keychain access group, so
/// every `SecItem*` call fails with `errSecMissingEntitlement` and tokens silently vanish — sign-in
/// "succeeds" then the next authorized request 401s. To keep local end-to-end testing working we
/// fall back to a process-lifetime in-memory store *only when the keychain actually rejects us* and
/// *only under `targetEnvironment(simulator)`*. Device and App Store builds always have a valid
/// application-identifier, so this path is never compiled in for them — production is unchanged.
final class KeychainTokenStore: TokenStoring {
    private let service = "co.scanme.app.tokens"
    private let accessKey = "access"
    private let refreshKey = "refresh"

    #if targetEnvironment(simulator)
    private let simFallback = SimulatorTokenFallback()
    #endif

    var accessToken: String? {
        get { read(accessKey) }
        set { write(accessKey, newValue) }
    }

    var refreshToken: String? {
        get { read(refreshKey) }
        set { write(refreshKey, newValue) }
    }

    @discardableResult
    func clear() -> Bool {
        accessToken = nil
        refreshToken = nil
        return read(accessKey) == nil && read(refreshKey) == nil
    }

    private func query(_ account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    private func read(_ account: String) -> String? {
        var q = query(account)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &item)
        if status == errSecSuccess, let data = item as? Data {
            return String(data: data, encoding: .utf8)
        }
        #if targetEnvironment(simulator)
        // Keychain unavailable on this adhoc Simulator build — read from the fallback instead.
        // ONLY missing-entitlement activates the fallback: errSecItemNotFound genuinely means
        // "no token" and must not resurrect a stale in-memory value.
        if status == errSecMissingEntitlement { return simFallback.value(for: account) }
        #endif
        return nil
    }

    private func write(_ account: String, _ value: String?) {
        SecItemDelete(query(account) as CFDictionary)
        guard let value, let data = value.data(using: .utf8) else {
            #if targetEnvironment(simulator)
            simFallback.set(nil, for: account)
            #endif
            return
        }
        var attrs = query(account)
        attrs[kSecValueData as String] = data
        attrs[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock
        let status = SecItemAdd(attrs as CFDictionary, nil)
        #if targetEnvironment(simulator)
        // Keep exactly one source of truth. A successful keychain write clears any stale fallback
        // value; ONLY a missing-entitlement rejection (adhoc build) routes the token to the
        // fallback. Any other failure stays an error — don't mask it with shadow state.
        if status == errSecSuccess {
            simFallback.set(nil, for: account)
        } else if status == errSecMissingEntitlement {
            simFallback.set(value, for: account)
        }
        #endif
    }
}

#if targetEnvironment(simulator)
/// Process-lifetime, lock-guarded token store used ONLY when the Simulator denies keychain access
/// to an adhoc-signed build. Compiled out of device/App Store builds. See `KeychainTokenStore`.
private nonisolated final class SimulatorTokenFallback: @unchecked Sendable {
    private let lock = NSLock()
    private var storage: [String: String] = [:]

    func value(for key: String) -> String? { lock.withLock { storage[key] } }
    func set(_ value: String?, for key: String) { lock.withLock { storage[key] = value } }
}
#endif
