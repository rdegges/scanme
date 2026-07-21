import AuthenticationServices
import CryptoKit
import ScanmeKit
import SwiftUI

/// Sign-in screen (BUILD_PLAN §6.1): two passwordless paths — Sign in with Apple via the
/// native nonce round-trip, and email OTP. Both converge on a server-minted session JWT and
/// then `env.loadMe()`, which RootView observes to re-route off the sign-in screen.
struct SignInView: View {
    @Environment(AppEnvironment.self) private var env
    @State private var model = SignInModel()
    /// Raw nonce for the in-flight SIWA request; we send its SHA-256 to Apple and the raw
    /// value to our backend, which re-derives the hash to verify the token.
    @State private var currentNonce: String?
    @State private var showingSettings = false
    @FocusState private var focusedField: Field?

    private enum Field { case email, code }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.lg) {
                header

                emailSection

                divider

                SignInWithAppleButton(.signIn) { request in
                    let nonce = randomNonceString()
                    currentNonce = nonce
                    request.nonce = sha256(nonce)
                    request.requestedScopes = [.fullName, .email]
                } onCompletion: { result in
                    handleAppleCompletion(result)
                }
                .signInWithAppleButtonStyle(.black)
                .frame(maxWidth: .infinity, minHeight: 50)
                .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.md))
                .accessibilityLabel("Sign in with Apple")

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

    // MARK: - Apple sign-in completion

    private func handleAppleCompletion(_ result: Result<ASAuthorization, Error>) {
        switch result {
        case .success(let authorization):
            guard
                let credential = authorization.credential as? ASAuthorizationAppleIDCredential,
                let tokenData = credential.identityToken,
                let identityToken = String(data: tokenData, encoding: .utf8),
                let rawNonce = currentNonce
            else {
                model.errorMessage = "Couldn't read the Apple credential. Please try again."
                return
            }
            let authorizationCode = credential.authorizationCode.flatMap { String(data: $0, encoding: .utf8) }
            model.isLoading = true
            model.errorMessage = nil
            Task {
                defer {
                    model.isLoading = false
                    currentNonce = nil
                }
                do {
                    _ = try await env.api.appleAuth(
                        identityToken: identityToken,
                        rawNonce: rawNonce,
                        authorizationCode: authorizationCode
                    )
                    try await env.loadMe()
                } catch let e as APIError {
                    model.errorMessage = e.message
                } catch {
                    model.errorMessage = error.localizedDescription
                }
            }
        case .failure(let error):
            currentNonce = nil
            // A user-initiated cancel isn't an error worth surfacing.
            if (error as? ASAuthorizationError)?.code == .canceled { return }
            model.errorMessage = error.localizedDescription
        }
    }
}

// MARK: - Nonce helpers (native Sign in with Apple round-trip)

/// Cryptographically random nonce string. Apple's reference recipe; we set its SHA-256 on the
/// request and hand the raw value to the backend for re-derivation (BUILD_PLAN §6.1).
private func randomNonceString(length: Int = 32) -> String {
    precondition(length > 0)
    let charset: [Character] = Array("0123456789ABCDEFGHIJKLMNOPQRSTUVXYZabcdefghijklmnopqrstuvwxyz-._")
    var result = ""
    var remaining = length
    while remaining > 0 {
        var random: UInt8 = 0
        let status = SecRandomCopyBytes(kSecRandomDefault, 1, &random)
        guard status == errSecSuccess else {
            fatalError("Unable to generate secure random nonce: SecRandomCopyBytes failed (\(status)).")
        }
        if random < charset.count {
            result.append(charset[Int(random)])
            remaining -= 1
        }
    }
    return result
}

private func sha256(_ input: String) -> String {
    let hashed = SHA256.hash(data: Data(input.utf8))
    return hashed.map { String(format: "%02x", $0) }.joined()
}
