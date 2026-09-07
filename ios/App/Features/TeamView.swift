import ScanmeKit
import SwiftUI
import UIKit

/// Settings > Team: who is on the deployment and what they may do. Admins promote, demote, and
/// deactivate; only the owner hands ownership over. The screen offers only actions the server will
/// accept (`TeamRules`), and asks twice before removing access or changing who owns the account.
struct TeamView: View {
    @Environment(AppEnvironment.self) private var env
    @State private var model = TeamModel()
    @State private var selected: UserOut?
    @State private var pending: PendingAction?

    struct PendingAction: Identifiable {
        let action: TeamAction
        let user: UserOut
        var id: String { "\(action.rawValue)-\(user.id)" }
    }

    var body: some View {
        List {
            if let message = model.errorMessage {
                Label(message, systemImage: "exclamationmark.triangle")
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(Theme.Palette.error)
                    .accessibilityIdentifier("team.error")
            }
            Section("Active") {
                ForEach(model.users.filter { !$0.isDisabled }) { user in row(user) }
            }
            let disabled = model.users.filter(\.isDisabled)
            if !disabled.isEmpty {
                Section {
                    ForEach(disabled) { user in row(user) }
                } header: {
                    Text("Deactivated")
                } footer: {
                    Text("Deactivated teammates cannot sign in.")
                }
            }
        }
        .listStyle(.insetGrouped)
        .disabled(model.isBusy)
        .navigationTitle("Team")
        .navigationBarTitleDisplayMode(.inline)
        .onChange(of: model.errorMessage) { _, message in
            if let message { UIAccessibility.post(notification: .announcement, argument: message) }
        }
        .task {
            // My role first: it decides which actions this screen may offer, and an owner change
            // made on another device must not leave stale "Transfer ownership" buttons here.
            try? await env.loadMe()
            await model.load(api: env.api)
        }
        .refreshable {
            try? await env.loadMe()
            await model.load(api: env.api)
        }
        .overlay {
            if model.isBusy { ProgressView().controlSize(.large) }
        }
        .confirmationDialog(
            selected.map(Self.identity) ?? "",
            isPresented: Binding(get: { selected != nil }, set: { if !$0 { selected = nil } }),
            titleVisibility: .visible
        ) {
            if let user = selected {
                ForEach(actions(for: user)) { action in
                    Button(action.title, role: action == .deactivate ? .destructive : nil) {
                        selected = nil
                        if action.needsConfirmation {
                            pending = PendingAction(action: action, user: user)
                        } else {
                            Task { await apply(action, to: user) }
                        }
                    }
                    .accessibilityIdentifier("team.action.\(action.rawValue)")
                }
            }
        }
        // An alert, not a second dialog: it presents reliably right after the first one dismisses.
        .alert(item: $pending) { pending in
            Alert(
                title: Text(confirmTitle(pending.action, pending.user)),
                message: Text(confirmMessage(pending.action, pending.user)),
                primaryButton: pending.action == .deactivate
                    ? .destructive(Text(pending.action.title)) { Task { await apply(pending.action, to: pending.user) } }
                    : .default(Text(pending.action.title)) { Task { await apply(pending.action, to: pending.user) } },
                secondaryButton: .cancel()
            )
        }
    }

    @ViewBuilder
    private func row(_ user: UserOut) -> some View {
        if actions(for: user).isEmpty {
            rowContent(user)  // nothing to do here: not a button, so nothing announces as one
        } else {
            Button {
                selected = user
            } label: {
                rowContent(user)
            }
            .accessibilityIdentifier("team.member.\(user.email)")
            .accessibilityHint("Opens actions")
        }
    }

    private func rowContent(_ user: UserOut) -> some View {
        HStack(spacing: Theme.Spacing.sm) {
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: Theme.Spacing.xs) {
                    Text(user.displayName)
                        .font(Theme.Typography.heading)
                        .foregroundStyle(.primary)
                    if user.id == env.session.me?.id {
                        Text("you").font(Theme.Typography.caption).foregroundStyle(.secondary)
                    }
                }
                if user.fullName?.isEmpty == false {
                    Text(user.email)
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Spacer()
            Text(TeamRules.roleTitle(user.role))
                .font(Theme.Typography.caption.weight(.semibold))
                .padding(.horizontal, Theme.Spacing.sm)
                .padding(.vertical, Theme.Spacing.xs)
                .foregroundStyle(user.role == "owner" ? Theme.Palette.accent : .secondary)
                .background((user.role == "owner" ? Theme.Palette.accent : Color.secondary).opacity(0.15), in: Capsule())
                .accessibilityIdentifier("team.role.\(user.email)")
        }
        .padding(.vertical, Theme.Spacing.xs)
    }

    private func actions(for user: UserOut) -> [TeamAction] {
        guard let me = env.session.me else { return [] }
        return TeamRules.actions(actorId: me.id, actorRole: me.role, target: user)
    }

    /// Name and email together, so two "Alex Smith"s are never confused in an irreversible step.
    private static func identity(_ user: UserOut) -> String {
        user.fullName?.isEmpty == false ? "\(user.displayName) (\(user.email))" : user.email
    }

    private func confirmTitle(_ action: TeamAction, _ user: UserOut) -> String {
        action == .deactivate ? "Deactivate \(Self.identity(user))?" : "Make \(Self.identity(user)) the owner?"
    }

    private func confirmMessage(_ action: TeamAction, _ user: UserOut) -> String {
        action == .deactivate
            ? "They are signed out on every device and lose access. Their leads stay with the team."
            : "You become an admin. Only \(user.displayName) can transfer ownership after this."
    }

    private func apply(_ action: TeamAction, to user: UserOut) async {
        guard !model.isBusy else { return }
        let changedOwnership = await model.apply(action, to: user, api: env.api)
        if changedOwnership {
            do {
                try await env.loadMe()  // my role changed to admin
            } catch {
                model.errorMessage = "Ownership moved to \(user.displayName). Reopen Settings to refresh your own role."
            }
        }
    }
}

@MainActor
@Observable
final class TeamModel {
    var users: [UserOut] = []
    var isBusy = false
    var errorMessage: String?

    func load(api: any ScanmeAPI) async {
        isBusy = true
        defer { isBusy = false }
        do {
            users = try await api.listUsers()
            errorMessage = nil
        } catch let e as APIError {
            errorMessage = e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    /// Returns true when ownership moved. The PATCH result lands in the list at once, so a refresh
    /// that then fails cannot make a committed change look like a failure.
    func apply(_ action: TeamAction, to user: UserOut, api: any ScanmeAPI) async -> Bool {
        isBusy = true
        defer { isBusy = false }
        let updated: UserOut
        do {
            updated = try await api.patchUser(user.id, action.patch)
            errorMessage = nil
        } catch let e as APIError {
            errorMessage = e.status == 403
                ? "\(e.message). Your role may have changed; the list was refreshed."
                : e.message
            users = (try? await api.listUsers()) ?? users  // a rejection often means the team changed elsewhere
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
        if let idx = users.firstIndex(where: { $0.id == updated.id }) { users[idx] = updated }
        if action == .transferOwnership {
            // The previous owner (me) is an admin now; the server's list confirms it below.
            users = users.map { $0.role == "owner" && $0.id != updated.id ? $0.with(role: "admin") : $0 }
        }
        if let fresh = try? await api.listUsers() {
            users = fresh
        } else {
            errorMessage = "Saved. The team list could not be refreshed; pull down to retry."
        }
        return action == .transferOwnership
    }
}

private extension UserOut {
    func with(role: String) -> UserOut {
        UserOut(id: id, email: email, fullName: fullName, role: role, disabledAt: disabledAt, createdAt: createdAt)
    }
}
