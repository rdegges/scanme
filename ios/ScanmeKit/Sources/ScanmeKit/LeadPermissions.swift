import Foundation

/// Who may delete a lead, mirroring the server: its capturer, or an admin or the owner. A lead that
/// never reached the server exists only on this phone, so its owner may always discard it.
public enum LeadPermissions {
    public static func canDelete(role: String?, capturedBy: UUID?, me: UUID?, synced: Bool) -> Bool {
        if !synced { return true }
        if role == "admin" || role == "owner" { return true }
        guard let capturedBy, let me else { return false }
        return capturedBy == me
    }
}
