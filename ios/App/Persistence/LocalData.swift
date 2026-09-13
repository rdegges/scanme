import Foundation
import ScanmeKit

enum LocalFiles {
    /// Team contacts and pending badge photos belong on this device and the team's server,
    /// not in a personal iCloud/device backup. Keep them accessible after first unlock so
    /// an already-running upload can finish when the phone locks.
    static func prepare() throws {
        var directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try directory.setResourceValues(values)
        try FileManager.default.setAttributes(
            [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: directory.path
        )
    }
}

/// Event definitions contain the required questions needed for offline capture and review.
/// This cache is cleared together with the account's leads on sign-out or a server switch.
enum EventDetailCache {
    private static let directory: URL = {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("EventDefinitions", isDirectory: true)
    }()

    static func save(_ detail: EventDetail) {
        guard let data = try? JSONEncoder().encode(detail) else { return }
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try? data.write(to: directory.appendingPathComponent("\(detail.id).json"), options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    }

    static func load(_ eventID: UUID) -> EventDetail? {
        guard let data = try? Data(contentsOf: directory.appendingPathComponent("\(eventID).json")) else { return nil }
        return try? JSONDecoder().decode(EventDetail.self, from: data)
    }

    static func clear() {
        try? FileManager.default.removeItem(at: directory)
    }
}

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

/// Last-known company details (name, support email, privacy link, defaults) for offline use.
enum CompanyCache {
    private static let url: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return base.appendingPathComponent("company-cache.json")
    }()

    static func save(_ company: CompanyOut) {
        guard let data = try? JSONEncoder().encode(company) else { return }
        try? data.write(to: url, options: .atomic)
    }

    static func load() -> CompanyOut? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONDecoder().decode(CompanyOut.self, from: data)
    }

    static func clear() {
        try? FileManager.default.removeItem(at: url)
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
