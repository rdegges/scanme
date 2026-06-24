import ScanmeKit
import SwiftUI

/// Shown when signed in but with no active org. Explains that the user is creating their
/// organization (M0 has no self-serve join — admins add members server-side), takes an org
/// name, and on success reloads `me` so RootView re-routes to the events home.
struct OrgSetupView: View {
    @Environment(AppEnvironment.self) private var env
    @State private var model = OrgSetupModel()
    @FocusState private var nameFocused: Bool

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.lg) {
                header
                nameField

                if let errorMessage = model.errorMessage {
                    Text(errorMessage)
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(Theme.Palette.error)
                        .accessibilityLabel("Error: \(errorMessage)")
                }

                createButton
            }
            .padding(Theme.Spacing.lg)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .scrollDismissesKeyboard(.interactively)
        .safeAreaInset(edge: .bottom) { accountBar }
        .onAppear { nameFocused = true }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
            Text("Create your organization")
                .font(Theme.Typography.display)
            Text("Set up an organization to start capturing leads. You can add teammates later — invites are managed by an admin.")
                .font(Theme.Typography.secondary)
                .foregroundStyle(.secondary)
        }
        .padding(.top, Theme.Spacing.xl)
    }

    private var nameField: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            Text("Organization name")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
            TextField("Acme Inc.", text: $model.name)
                .textContentType(.organizationName)
                .textInputAutocapitalization(.words)
                .submitLabel(.go)
                .focused($nameFocused)
                .disabled(model.isLoading)
                .onSubmit(submit)
                .padding(Theme.Spacing.md)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: Theme.Radius.md))
                .accessibilityLabel("Organization name")
        }
    }

    private var createButton: some View {
        Button(action: submit) {
            if model.isLoading {
                ProgressView().tint(.white)
            } else {
                Text("Create")
            }
        }
        .buttonStyle(PrimaryButtonStyle())
        .disabled(!model.canSubmit)
        .opacity(model.canSubmit ? 1 : 0.5)
        .accessibilityLabel("Create organization")
    }

    /// Signed-in identity and a way out, pinned to the bottom so it's always reachable.
    private var accountBar: some View {
        HStack(spacing: Theme.Spacing.md) {
            if let email = env.session.me?.email {
                Text(email)
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .accessibilityLabel("Signed in as \(email)")
            }
            Spacer(minLength: Theme.Spacing.sm)
            Button("Sign out") { env.signOut() }
                .font(Theme.Typography.secondary)
                .disabled(model.isLoading)
                .accessibilityLabel("Sign out")
        }
        .padding(.horizontal, Theme.Spacing.lg)
        .padding(.vertical, Theme.Spacing.md)
        .background(.bar)
    }

    private func submit() {
        Task {
            await model.create(api: env.api) {
                try await env.loadMe()
            }
        }
    }
}
