import ScanmeKit
import SwiftUI

/// Account + deployment settings. The load-bearing piece for a self-hosted
/// OSS tool is the **server URL** — before this there was no in-app way to point the app at your own
/// backend. Also the home for account info, sign-out, and about.
struct SettingsView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(\.dismiss) private var dismiss

    @State private var serverURL = BackendConfig.url?.absoluteString ?? ""
    @State private var urlError: String?
    @State private var urlSaved = false
    @State private var privacyPolicyURL: URL?

    var body: some View {
        NavigationStack {
            Form {
                accountSection
                serverSection
                aboutSection
                // Sign-out only makes sense once credentials exist — this screen is also reachable
                // pre-auth (from the sign-in screen) so a self-hoster can point at their backend
                // first. Gate on stored tokens, not session.me: /me hydration can fail while tokens
                // persist, and the user still needs a way to clear them.
                if env.session.me != nil || env.tokenStore.accessToken != nil {
                    Section {
                        Button("Sign Out", role: .destructive) {
                            env.signOut()
                            dismiss()
                        }
                        .accessibilityIdentifier("settings.signOut")
                    }
                }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .task { await loadPrivacyPolicy() }
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
    }

    private var accountSection: some View {
        Section("Account") {
            if let me = env.session.me {
                LabeledContent("Organization", value: me.orgName)
                LabeledContent("Signed in as", value: me.email)
                LabeledContent("Role", value: me.role.capitalized)
            }
        }
    }

    private var serverSection: some View {
        Section {
            TextField("https://your-backend.example.com", text: $serverURL)
                .textContentType(.URL)
                .keyboardType(.URL)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .accessibilityIdentifier("settings.serverURL")
                .onChange(of: serverURL) { _, _ in urlSaved = false; urlError = nil }
            if let urlError {
                Text(urlError).font(Theme.Typography.caption).foregroundStyle(Theme.Palette.error)
            }
            Button("Save server URL", action: saveServerURL)
                .disabled(serverURL.trimmingCharacters(in: .whitespaces).isEmpty)
            if urlSaved {
                Label("Saved — scanme now talks to this server.", systemImage: "checkmark.circle.fill")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(Theme.Palette.success)
            }
        } header: {
            Text("Server")
        } footer: {
            Text("The backend this app syncs to. Self-hosters point this at their own deployment; a "
                 + "packaged build ships with one baked in. Applies immediately; you are signed out.")
        }
    }

    private var aboutSection: some View {
        Section("About") {
            LabeledContent("Version", value: Self.appVersion)
            if let privacyPolicyURL {
                Link(destination: privacyPolicyURL) {
                    Label("Privacy policy", systemImage: "hand.raised")
                }
                .accessibilityIdentifier("settings.privacy")
            }
            Link(destination: URL(string: "https://github.com/rdegges/scanme")!) {
                Label("Source & docs on GitHub", systemImage: "book.closed")
            }
            Text("Open-source event lead capture · MIT-licensed.")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        }
    }

    private func saveServerURL() {
        guard let url = BackendConfig.serverURL(serverURL) else {
            urlError = "Enter a full URL, e.g. https://scanme.acme.com"
            return
        }
        // iOS blocks plain http off the local network anyway; refuse it here rather than "save"
        // a server that every request will then fail to reach.
        guard url.scheme?.lowercased() == "https" || BackendConfig.isLocal(url) else {
            urlError = "Use https:// for a server outside your local network."
            return
        }
        // Switching deployments invalidates the session AND must drop the stored tokens —
        // otherwise the next launch would send the old server's bearer tokens to the new one.
        if url != BackendConfig.url {
            env.signOut()
        }
        BackendConfig.saved = url
        urlError = nil
        urlSaved = true
        // The link belongs to the deployment, so it follows the server the user just chose.
        Task { await loadPrivacyPolicy() }
    }

    /// The deployment publishes its privacy policy with its sign-in config (public).
    private func loadPrivacyPolicy() async {
        privacyPolicyURL = nil
        if let raw = try? await env.api.authConfig().privacyPolicyUrl,
           let url = URL(string: raw), url.scheme?.lowercased() == "https", url.host != nil {
            privacyPolicyURL = url
        }
    }

    static var appVersion: String {
        let v = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
        let b = Bundle.main.infoDictionary?["CFBundleVersion"] as? String ?? "?"
        return "\(v) (\(b))"
    }
}
