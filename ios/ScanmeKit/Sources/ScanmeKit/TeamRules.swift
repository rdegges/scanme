import Foundation

/// A teammate as the server lists them (admins and the owner may list and change them).
public struct UserOut: Codable, Sendable, Equatable, Identifiable {
    public let id: UUID
    public let email: String
    public let fullName: String?
    public let role: String
    public let disabledAt: String?
    public let createdAt: String

    public init(id: UUID, email: String, fullName: String?, role: String, disabledAt: String?, createdAt: String) {
        self.id = id
        self.email = email
        self.fullName = fullName
        self.role = role
        self.disabledAt = disabledAt
        self.createdAt = createdAt
    }

    public var isDisabled: Bool { disabledAt != nil }
    public var displayName: String { (fullName?.isEmpty == false ? fullName : nil) ?? email }
}

/// A partial change to one teammate: a new role, or (de)activation. Only set fields are sent.
public struct UserPatch: Encodable, Sendable, Equatable {
    public var role: String?
    public var disabled: Bool?

    public init(role: String? = nil, disabled: Bool? = nil) {
        self.role = role
        self.disabled = disabled
    }
}

/// What an admin can do to a teammate from the Team screen.
public enum TeamAction: String, Sendable, Identifiable {
    case makeAdmin, makeMember, deactivate, reactivate, reactivateAsMember, transferOwnership

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .makeAdmin: "Make admin"
        case .makeMember: "Make member"
        case .deactivate: "Deactivate"
        case .reactivate: "Reactivate"
        case .reactivateAsMember: "Reactivate as member"
        case .transferOwnership: "Transfer ownership"
        }
    }

    /// The request that performs the action.
    public var patch: UserPatch {
        switch self {
        case .makeAdmin: UserPatch(role: "admin")
        case .makeMember: UserPatch(role: "member")
        case .deactivate: UserPatch(disabled: true)
        case .reactivate: UserPatch(disabled: false)
        case .reactivateAsMember: UserPatch(role: "member", disabled: false)  // one request: no admin window
        case .transferOwnership: UserPatch(role: "owner")
        }
    }

    /// Actions that change access or ownership ask twice.
    public var needsConfirmation: Bool { self == .deactivate || self == .transferOwnership }
}

/// Mirrors the server's rules (`server/app/api/users.py`) so the screen offers only what will
/// succeed: nobody changes themselves; only the owner touches ownership; the owner is never
/// demoted or deactivated; a deactivated teammate can only be reactivated.
public enum TeamRules {
    public static func actions(actorId: UUID, actorRole: String?, target: UserOut) -> [TeamAction] {
        guard Role.isAdmin(actorRole), target.id != actorId else { return [] }
        if target.isDisabled {
            // A former admin can come back as a member in one request, with no window of admin access.
            return target.role == "admin" ? [.reactivate, .reactivateAsMember] : [.reactivate]
        }
        let transfer: [TeamAction] = actorRole == "owner" ? [.transferOwnership] : []
        switch target.role {
        case "owner": return []
        case "admin": return [.makeMember, .deactivate] + transfer
        case "member": return [.makeAdmin, .deactivate] + transfer
        default: return []  // a role this build does not know: change nothing
        }
    }

    public static func roleTitle(_ role: String) -> String {
        switch role {
        case "owner": "Owner"
        case "admin": "Admin"
        case "member": "Member"
        default: role.capitalized
        }
    }
}
