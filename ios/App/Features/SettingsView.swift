import ScanmeKit
import SwiftUI

/// Account + deployment settings. The load-bearing piece for a self-hosted
/// OSS tool is the **server URL** — before this there was no in-app way to point the app at your own
/// backend. Also the home for account info, sign-out, and about.
struct SettingsView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.dismiss) private var dismiss
    @State private var counts = (leads: 0, unsynced: 0, pendingEdits: 0)
    @State private var confirmingSignOut = false
    @State private var pendingServerURL: URL?

    @State private var serverURL = BackendConfig.url?.absoluteString ?? ""
    @State private var urlError: String?
    @State private var urlSaved = false
    @State private var privacyPolicyURL: URL?
    @State private var showingHowItWorks = false

    var body: some View {
        NavigationStack {
            Form {
                accountSection
                if env.session.me != nil { deviceSection }
                serverSection
                helpSection
                aboutSection
                // Sign-out only makes sense once credentials exist — this screen is also reachable
                // pre-auth (from the sign-in screen) so a self-hoster can point at their backend
                // first. Gate on stored tokens, not session.me: /me hydration can fail while tokens
                // persist, and the user still needs a way to clear them.
                if env.session.me != nil || env.tokenStore.accessToken != nil {
                    Section {
                        Button("Sign Out", role: .destructive) {
                            counts = sync.localCounts()  // fresh: a capture may have landed since this screen opened
                            confirmingSignOut = true
                        }
                            .accessibilityIdentifier("settings.signOut")
                    }
                }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .task {
                // Opening Settings is one of the refresh points for company details (the
                // others are sign-in and returning to the foreground).
                if env.session.isSignedIn { await env.refreshCompany() }
                await loadPrivacyPolicy()
            }
            .onAppear { counts = sync.localCounts() }
            // Personal phones hold the team's data only while signed in. Say what goes before it goes.
            .confirmationDialog("Sign out and remove this device's data?", isPresented: $confirmingSignOut, titleVisibility: .visible) {
                Button("Sign Out and Remove Data", role: .destructive) {
                    let wiped = sync.wipeLocalData()
                    env.signOut(notice: wiped ? nil : AppEnvironment.wipeFailedNotice)
                    dismiss()
                }
                .accessibilityIdentifier("settings.signOut.confirm")
            } message: {
                lossMessage
            }
            .confirmationDialog(
                "Switch server and remove this device's data?",
                isPresented: Binding(get: { pendingServerURL != nil }, set: { if !$0 { pendingServerURL = nil } }),
                titleVisibility: .visible
            ) {
                Button("Switch and Remove Data", role: .destructive) {
                    if let url = pendingServerURL { applyServerURL(url) }
                    pendingServerURL = nil
                }
                .accessibilityIdentifier("settings.switchServer.confirm")
            } message: {
                lossMessage
            }
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .sheet(isPresented: $showingHowItWorks) { HowItWorksView() }
        }
    }

    private var helpSection: some View {
        Section("Help") {
            Button {
                showingHowItWorks = true
            } label: {
                Label("How scanme works", systemImage: "questionmark.circle")
            }
            .accessibilityIdentifier("settings.howItWorks")
        }
    }

    private var accountSection: some View {
        Section {
            if let me = env.session.me {
                LabeledContent("Organization", value: env.session.orgName ?? me.orgName)
                    .accessibilityIdentifier("settings.organization")
                if let support = env.session.company?.supportEmail,
                   let url = URL(string: "mailto:\(support)") {
                    Link(destination: url) {
                        LabeledContent("Support", value: support)
                    }
                    .accessibilityIdentifier("settings.support")
                }
                LabeledContent("Signed in as", value: me.email)
                LabeledContent("Role", value: me.role.capitalized)
                    .accessibilityIdentifier("settings.role")
                if Role.isAdmin(me.role) {
                    NavigationLink {
                        TeamView()
                    } label: {
                        Label("Team", systemImage: "person.2")
                    }
                    .accessibilityIdentifier("settings.team")
                }
            }
        } header: {
            Text("Account")
        } footer: {
            if env.session.me != nil {
                Text("Company details are set by your admins and appear here when this device reconnects.")
            }
        }
    }

    /// What a wipe loses right now: leads never sent, edits not yet sent, or nothing.
    @ViewBuilder
    private var lossMessage: some View {
        switch (counts.unsynced, counts.pendingEdits) {
        case (0, 0):
            Text("Leads on this device are removed. They stay on the server for the team.")
        case (let leads, 0):
            Text("^[\(leads) unsynced lead](inflect: true) will be lost. Everything else is already on the server.")
        case (0, let edits):
            Text("^[\(edits) unsynced edit](inflect: true) will be lost. Everything else is already on the server.")
        case (let leads, let edits):
            Text("^[\(leads) unsynced lead](inflect: true) and ^[\(edits) unsynced edit](inflect: true) will be lost. Everything else is already on the server.")
        }
    }

    private var deviceSection: some View {
        Section {
            LabeledContent("Leads on this device", value: "\(counts.leads) (\(counts.unsynced) unsynced)")
                .accessibilityIdentifier("settings.deviceLeads")
            Text("Leads belong to the team and live on the server. Signing out removes this device's copy.")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        } header: {
            Text("On this device")
        }
    }

    private var serverSection: some View {
        Section {
            HStack {
                TextField("https://your-backend.example.com", text: $serverURL)
                    .textContentType(.URL)
                    .keyboardType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .accessibilityIdentifier("settings.serverURL")
                    .onChange(of: serverURL) { _, _ in urlSaved = false; urlError = nil }
                if !serverURL.isEmpty {
                    Button { serverURL = "" } label: {
                        Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                            .frame(minWidth: 44, minHeight: 44)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Clear server URL")
                    .accessibilityIdentifier("settings.serverURL.clear")
                }
            }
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
        // otherwise the next launch would send the old server's bearer tokens to the new one. The
        // device's leads belong to the old deployment, so they go too; if any are unsynced, say so
        // first, like sign-out does.
        let switching = BackendConfig.url.map(BackendConfig.normalized) != BackendConfig.normalized(url)
        counts = sync.localCounts()
        if switching, counts.unsynced > 0 || counts.pendingEdits > 0 {
            pendingServerURL = url
            return
        }
        applyServerURL(url)
    }

    private func applyServerURL(_ url: URL) {
        if BackendConfig.url.map(BackendConfig.normalized) != BackendConfig.normalized(url) {
            let wiped = sync.wipeLocalData()
            env.signOut(notice: wiped ? nil : AppEnvironment.wipeFailedNotice)
            guard wiped, env.tokenStore.accessToken == nil, env.tokenStore.refreshToken == nil else {
                urlError = "The previous server's data or sign-in could not be removed. The server was not changed. Restart the app and try again."
                return
            }
        }
        BackendConfig.saved = url
        urlError = nil
        urlSaved = true
        counts = sync.localCounts()
        // The link belongs to the deployment, so it follows the server the user just chose.
        Task { await loadPrivacyPolicy() }
    }

    /// The deployment publishes its privacy policy with its sign-in config (public). Signed in,
    /// the company details already carry it, including the offline copy.
    private func loadPrivacyPolicy() async {
        privacyPolicyURL = nil
        let raw: String?
        if let company = env.session.company {
            raw = company.privacyPolicyUrl
        } else {
            raw = try? await env.api.authConfig().privacyPolicyUrl
        }
        if let raw, let url = URL(string: raw), url.scheme?.lowercased() == "https", url.host != nil {
            privacyPolicyURL = url
        }
    }

    static var appVersion: String {
        let v = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
        let b = Bundle.main.infoDictionary?["CFBundleVersion"] as? String ?? "?"
        return "\(v) (\(b))"
    }
}
