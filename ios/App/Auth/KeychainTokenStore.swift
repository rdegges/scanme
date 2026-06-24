import Foundation
import ScanmeKit
import Security

/// TokenStoring backed by the iOS Keychain. Uses `kSecAttrAccessibleAfterFirstUnlock` so the
/// background sync worker can read the access token while the device is locked (BUILD_PLAN §6.2).
/// Tokens never touch UserDefaults.
final class KeychainTokenStore: TokenStoring {
    private let service = "co.scanme.app.tokens"
    private let accessKey = "access"
    private let refreshKey = "refresh"

    var accessToken: String? {
        get { read(accessKey) }
        set { write(accessKey, newValue) }
    }

    var refreshToken: String? {
        get { read(refreshKey) }
        set { write(refreshKey, newValue) }
    }

    func clear() {
        accessToken = nil
        refreshToken = nil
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
        guard SecItemCopyMatching(q as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data
        else { return nil }
        return String(data: data, encoding: .utf8)
    }

    private func write(_ account: String, _ value: String?) {
        SecItemDelete(query(account) as CFDictionary)
        guard let value, let data = value.data(using: .utf8) else { return }
        var attrs = query(account)
        attrs[kSecValueData as String] = data
        attrs[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock
        SecItemAdd(attrs as CFDictionary, nil)
    }
}
