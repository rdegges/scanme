import ScanmeKit
import SwiftUI

/// Sign-in screen, rendered from the server's `GET /v1/auth/config`: single sign-on when the
/// deployment has an identity provider, an email code when it allows one, and a developer
/// sign-in on a local stack. A successful sign-in yields a server-minted session and then
/// `env.loadMe()`, which RootView observes to re-route off this screen.
struct SignInView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(\.openURL) private var openURL
    @State private var model = SignInModel()
    @State private var showingSettings = false
    @FocusState private var focusedField: Field?

    private enum Field { case email, code }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.lg) {
                header

                if let notice = env.session.notice {
                    Label(notice, systemImage: "info.circle")
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("signin.notice")
                }

                switch model.configState {
                case .loading:
                    ProgressView("Connecting…")
                        .frame(maxWidth: .infinity)
                        .padding(.top, Theme.Spacing.lg)
                        .accessibilityIdentifier("signin.loading")
                case .needsServer:
                    needsServer
                case .unreachable(let message):
                    unreachable(message)
                case .ready(let config):
                    methods(config)
                }

                if let errorMessage = model.errorMessage {
                    Text(errorMessage)
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(Theme.Palette.error)
                        .accessibilityLabel("Error: \(errorMessage)")
                        .accessibilityIdentifier("signin.error")
                }
            }
            .padding(Theme.Spacing.lg)
        }
        .scrollDismissesKeyboard(.interactively)
        .onAppear { model.onAccountDisabled = { env.accountDisabled() } }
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
        .sheet(isPresented: $showingSettings, onDismiss: { Task { await model.loadConfig(api: env.api) } }) {
            SettingsView()
        }
        .task { await model.loadConfig(api: env.api) }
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
            Text(model.config?.orgName ?? "Capture booth leads in seconds — scan a badge, ship a clean lead.")
                .font(Theme.Typography.secondary)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .accessibilityIdentifier("signin.org")
            // Always show which deployment receives the credentials entered below — on a shared
            // booth device, a silently repointed server URL must be visible, not discoverable
            // only by opening Settings.
            if let server = BackendConfig.url {
                Text("Server: \(server.host() ?? server.absoluteString)")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.tertiary)
                    .accessibilityIdentifier("signin.server")
            }
        }
        .frame(maxWidth: .infinity)
        .padding(.top, Theme.Spacing.xl)
        .padding(.bottom, Theme.Spacing.sm)
    }

    private var needsServer: some View {
        Card {
            VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                Label("Choose your company's server", systemImage: "server.rack")
                    .font(Theme.Typography.body)
                    .accessibilityIdentifier("signin.needsServer")
                Text("This build is not tied to a deployment. Enter the URL your administrator gave you.")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
                Button("Set server URL") { showingSettings = true }
                    .buttonStyle(PrimaryButtonStyle())
                    .accessibilityIdentifier("signin.chooseServer")
            }
        }
    }

    private func unreachable(_ message: String) -> some View {
        Card {
            VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                Label(message, systemImage: "wifi.exclamationmark")
                    .font(Theme.Typography.body)
                    .accessibilityIdentifier("signin.unreachable")
                Text("Check your connection, or point the app at your company's server in Settings.")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
                HStack {
                    Button("Retry") { Task { await model.loadConfig(api: env.api) } }
                        .buttonStyle(PrimaryButtonStyle())
                        .accessibilityIdentifier("signin.retry")
                    Button("Settings") { showingSettings = true }
                        .buttonStyle(SecondaryButtonStyle())
                }
            }
        }
    }

    @ViewBuilder
    private func methods(_ config: AuthConfigResponse) -> some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.lg) {
            if let oidc = config.oidc {
                Button {
                    Task { await model.signInWithSSO(config: oidc, api: env.api, loadMe: { try await env.loadMe() }) }
                } label: {
                    Label("Continue with single sign-on", systemImage: "person.badge.key")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(PrimaryButtonStyle())
                .accessibilityIdentifier("signin.sso")
            }

            if config.emailOtp || config.devBypass {
                if config.oidc != nil { divider }
                emailSection(config)
            }

            if !config.emailOtp && config.oidc == nil && !config.devBypass {
                Text("This server offers no way to sign in. Ask your administrator to configure one.")
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(.secondary)
            }

            if let policy = config.privacyPolicyUrl, let url = URL(string: policy) {
                Button("Privacy policy") { openURL(url) }
                    .font(Theme.Typography.caption)
                    .frame(maxWidth: .infinity)
                    .accessibilityIdentifier("signin.privacy")
            }
        }
    }

    private var sendCodeButton: some View {
        Button("Send code") {
            focusedField = nil
            Task {
                await model.sendCode(api: env.api)
                if model.codeRequested { focusedField = .code }
            }
        }
        .disabled(!model.canSendCode)
        .accessibilityIdentifier("signin.sendCode")
    }

    private var divider: some View {
        HStack(spacing: Theme.Spacing.md) {
            Rectangle().fill(.quaternary).frame(height: 1)
            Text("or")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
            Rectangle().fill(.quaternary).frame(height: 1)
        }
        .accessibilityHidden(true)
    }

    @ViewBuilder
    private func emailSection(_ config: AuthConfigResponse) -> some View {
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
                .accessibilityIdentifier("signin.email")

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
                    Task { await model.verify(api: env.api, loadMe: { try await env.loadMe() }) }
                }
                .buttonStyle(PrimaryButtonStyle())
                .disabled(!model.canVerify)
                .accessibilityIdentifier("signin.verify")

                Button("Use a different email") {
                    model.authRequestId = nil
                    model.code = ""
                    model.errorMessage = nil
                    focusedField = .email
                }
                .font(Theme.Typography.secondary)
                .frame(maxWidth: .infinity)
            } else {
                if config.emailOtp {
                    // Primary when it is the only way in; secondary under the SSO button.
                    if config.oidc == nil {
                        sendCodeButton.buttonStyle(PrimaryButtonStyle())
                    } else {
                        sendCodeButton.buttonStyle(SecondaryButtonStyle())
                    }
                }
                if config.devBypass {
                    Button("Developer sign-in (no code)") {
                        focusedField = nil
                        Task { await model.devSignIn(api: env.api, loadMe: { try await env.loadMe() }) }
                    }
                    .buttonStyle(SecondaryButtonStyle())
                    .disabled(!model.canSendCode)
                    .accessibilityIdentifier("signin.dev")
                }
            }
        }
    }
}

