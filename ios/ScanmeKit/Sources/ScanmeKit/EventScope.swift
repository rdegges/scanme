import Foundation

/// The events home shows what the booth needs now (active) or what is done (past, archived).
public enum EventScope: String, CaseIterable, Sendable, Identifiable {
    case active, past

    public var id: String { rawValue }
    public var title: String { self == .active ? "Active" : "Past" }

    public func matches(status: String) -> Bool {
        self == .active ? status == "active" : status == "archived"
    }
}
