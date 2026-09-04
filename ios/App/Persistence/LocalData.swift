import Foundation
import ScanmeKit

/// The last event list the server returned, kept on disk so the events home still renders when
/// the phone has no signal at the venue. Leads are the SwiftData store's job; this is only the list.
enum EventsCache {
    private static let url: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        return base.appendingPathComponent("events-cache.json")
    }()

    static func save(_ events: [EventOut]) {
        guard let data = try? JSONEncoder().encode(events) else { return }
        try? data.write(to: url, options: .atomic)
    }

    static func load() -> [EventOut]? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONDecoder().decode([EventOut].self, from: data)
    }

    static func clear() {
        try? FileManager.default.removeItem(at: url)
    }
}

/// Which account's data this device holds. Marketers use personal phones: when a different
/// account signs in here (a shared or handed-over phone), the previous account's leads must not
/// carry over to it.
enum LocalDataOwner {
    private static let key = "scanme.localDataOwner"

    static var id: UUID? {
        get { UserDefaults.standard.string(forKey: key).flatMap(UUID.init) }
        set { UserDefaults.standard.set(newValue?.uuidString, forKey: key) }
    }

    static func clear() {
        UserDefaults.standard.removeObject(forKey: key)
    }
}

/// The signed-in account as `/v1/me` last described it, so a cold launch with no signal still
/// opens on Events (with the cached list) instead of the sign-in screen. Cleared with everything
/// else on sign-out.
enum MeCache {
    private static let url: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return base.appendingPathComponent("me-cache.json")
    }()

    static func save(_ me: MeResponse) {
        guard let data = try? JSONEncoder().encode(me) else { return }
        try? data.write(to: url, options: .atomic)
    }

    static func load() -> MeResponse? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONDecoder().decode(MeResponse.self, from: data)
    }

    static func clear() {
        try? FileManager.default.removeItem(at: url)
    }
}
