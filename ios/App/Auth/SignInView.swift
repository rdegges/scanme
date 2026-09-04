import ScanmeKit
import SwiftUI

/// Sign-in screen (BUILD_PLAN §6.1): passwordless email OTP. A successful verify yields a
/// server-minted session JWT and then `env.loadMe()`, which RootView observes to re-route off
/// the sign-in screen.
struct SignInView: View {
    @Environment(AppEnvironment.self) private var env
    @State private var model = SignInModel()
    @State private var showingSettings = false
    @FocusState private var focusedField: Field?

    private enum Field { case email, code }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.lg) {
                header

                emailSection

                if let errorMessage = model.errorMessage {
                    Text(errorMessage)
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(Theme.Palette.error)
                        .accessibilityLabel("Error: \(errorMessage)")
                }
            }
            .padding(Theme.Spacing.lg)
        }
        .scrollDismissesKeyboard(.interactively)
        .disabled(model.isLoading)
        .overlay {
            if model.isLoading {
                ProgressView().controlSize(.large)
            }
        }
        // Pre-auth entry to Settings so a self-hoster can point the app at their backend BEFORE
        // signing in — otherwise the app is stuck trying to authenticate against an unreachable
        // default server with no way to change it (the server URL field lives in Settings).
        .overlay(alignment: .topTrailing) {
            Button { showingSettings = true } label: {
                Image(systemName: "gearshape")
                    .font(.title3)
                    .foregroundStyle(.secondary)
                    .padding(Theme.Spacing.md)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Server settings")
            .accessibilityIdentifier("signin.settings")
        }
        .sheet(isPresented: $showingSettings) { SettingsView() }
    }

    private var header: some View {
        VStack(spacing: Theme.Spacing.sm) {
            ZStack {
                RoundedRectangle(cornerRadius: 24, style: .continuous)
                    .fill(Theme.Palette.accentSoft)
                    .frame(width: 92, height: 92)
                Image(systemName: "qrcode.viewfinder")
                    .font(.system(size: 46, weight: .semibold))
                    .foregroundStyle(Theme.Palette.accent)
            }
            .accessibilityHidden(true)
            Text("scanme")
                .font(Theme.Typography.hero)
            Text("Capture booth leads in seconds — scan a badge, ship a clean lead.")
                .font(Theme.Typography.secondary)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            // Always show which deployment receives the credentials entered below — on a shared
            // booth device, a silently repointed server URL must be visible, not discoverable
            // only by opening Settings.
            Text("Server: \(BackendConfig.url.host() ?? BackendConfig.url.absoluteString)")
                .font(Theme.Typography.caption)
                .foregroundStyle(.tertiary)
                .accessibilityIdentifier("signin.server")
        }
        .frame(maxWidth: .infinity)
        .padding(.top, Theme.Spacing.xl)
        .padding(.bottom, Theme.Spacing.sm)
    }

    @ViewBuilder
    private var emailSection: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.md) {
            TextField("Email", text: $model.email)
                .textContentType(.emailAddress)
                .keyboardType(.emailAddress)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .focused($focusedField, equals: .email)
                .submitLabel(.next)
                .padding(Theme.Spacing.md)
                .background(.quaternary, in: RoundedRectangle(cornerRadius: Theme.Radius.md))
                .disabled(model.codeRequested)
                .accessibilityLabel("Email address")

            if model.codeRequested {
                TextField("6-digit code", text: $model.code)
                    .textContentType(.oneTimeCode)
                    .keyboardType(.numberPad)
                    .focused($focusedField, equals: .code)
                    .padding(Theme.Spacing.md)
                    .background(.quaternary, in: RoundedRectangle(cornerRadius: Theme.Radius.md))
                    .accessibilityLabel("Verification code")
                    .onChange(of: model.code) { _, newValue in
                        // Keep to six digits — the keypad shouldn't allow non-digits, but guard anyway.
                        let digits = String(newValue.filter(\.isNumber).prefix(6))
                        if digits != newValue { model.code = digits }
                    }

                Button("Verify") {
                    Task {
                        await model.verify(api: env.api, loadMe: { try await env.loadMe() })
                    }
                }
                .buttonStyle(PrimaryButtonStyle())
                .disabled(!model.canVerify)

                Button("Use a different email") {
                    model.authRequestId = nil
                    model.code = ""
                    model.errorMessage = nil
                    focusedField = .email
                }
                .font(Theme.Typography.secondary)
                .frame(maxWidth: .infinity)
            } else {
                Button("Send code") {
                    focusedField = nil
                    Task {
                        await model.sendCode(api: env.api)
                        if model.codeRequested { focusedField = .code }
                    }
                }
                .buttonStyle(PrimaryButtonStyle())
                .disabled(!model.canSendCode)
            }
        }
    }
}
