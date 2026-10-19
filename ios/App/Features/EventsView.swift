import ScanmeKit
import SwiftUI

/// Events home (BUILD_PLAN §6.3): the landing screen after org setup. Lists the team's events,
/// supports pull-to-refresh, a create sheet, and surfaces sync/org status in the toolbar.
struct EventsView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @State private var model = EventsModel()
    @State private var showingCreate = false
    @State private var showingSettings = false
    @State private var showingHowItWorks = false
    @State private var explainingSync = false

    var body: some View {
        NavigationStack {
            content
                .navigationTitle("Events")
                .navigationDestination(for: EventOut.self) { event in
                    EventDetailView(event: event)
                }
                .toolbar { toolbarContent }
                .sheet(isPresented: $showingCreate) {
                    CreateEventSheet(model: model)
                }
                .sheet(isPresented: $showingSettings) {
                    SettingsView()
                }
                .sheet(isPresented: $showingHowItWorks) { HowItWorksView() }
                .alert(syncAlertTitle, isPresented: $explainingSync) {
                    Button("OK", role: .cancel) { }
                } message: {
                    Text(syncAlertMessage)
                }
                .task { await model.load(api: env.api) }
                .refreshable { await model.load(api: env.api) }
        }
        .environment(model)
    }

    private var canManage: Bool { Role.isAdmin(env.session.role) }

    @ViewBuilder
    private var content: some View {
        VStack(spacing: 0) {
            scopePicker
            .padding(.horizontal, Theme.Spacing.md)
            .padding(.vertical, Theme.Spacing.xs)
            .accessibilityIdentifier("events.scope")
            if sync.failedCount > 0 { failedSyncBanner }
            if model.events.isEmpty, model.isLoading {
                ScanmeLoadingState(label: "Loading events…")
            } else if model.events.isEmpty, let message = model.errorMessage {
                // Nothing at all and the load failed: the error, with a retry, not an empty state
                // that tells an admin to create an event or a member to ask for one.
                ScanmeErrorState(message: message) { Task { await model.load(api: env.api) } }
                    .scrollableState()
            } else if model.visible.isEmpty {
                if let message = model.errorMessage {
                    Text(message)  // a refresh failed; the scope is empty for its own reason
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(Theme.Palette.error)
                        .padding(.horizontal, Theme.Spacing.md)
                        .accessibilityIdentifier("events.error")
                }
                switch model.scope {
                case .active where canManage: emptyState
                case .active: memberEmptyState
                case .past: pastEmptyState
                }
            } else {
                eventList
            }
        }
    }

    /// Segments keep their system height at every text size, so accessibility sizes clip their
    /// labels. There, a native menu shows the full label at the reader's size (as the lead list does).
    @ViewBuilder
    private var scopePicker: some View {
        if dynamicTypeSize.isAccessibilitySize {
            Picker("Show events", selection: $model.scope) {
                ForEach(EventScope.allCases) { Text($0.title).tag($0) }
            }
            .pickerStyle(.menu)
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
        } else {
            Picker("Show", selection: $model.scope) {
                ForEach(EventScope.allCases) { Text($0.title).tag($0) }
            }
            .pickerStyle(.segmented)
        }
    }

    private var eventList: some View {
        List {
            if model.showingCached {
                Label("Couldn't reach the server. Showing the events from your last connection.", systemImage: "wifi.slash")
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("events.cached")
            }
            if let message = model.errorMessage {
                Text(message)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(Theme.Palette.error)
            }
            ForEach(model.visible) { event in
                NavigationLink(value: event) {
                    EventRow(event: event)
                }
            }
        }
        .listStyle(.insetGrouped)
    }

    private var emptyState: some View {
        ScanmeEmptyState(
            icon: "calendar.badge.plus",
            title: "No events yet",
            message: "Create an event to start capturing leads."
        ) {
            Button("Create event") { showingCreate = true }
                .buttonStyle(PrimaryButtonStyle())
                .frame(maxWidth: 280)
                .accessibilityIdentifier("events.empty.create")
        }
        .scrollableState()
    }

    /// A rep whose admin has not created the event yet. Members cannot create one.
    private var memberEmptyState: some View {
        ScanmeEmptyState(
            icon: "calendar",
            title: "No active events",
            message: "Ask an admin to create one. It appears here as soon as they do."
        ) { EmptyView() }
            .scrollableState()
            .accessibilityIdentifier("events.memberEmpty")
    }

    private var pastEmptyState: some View {
        ScanmeEmptyState(
            icon: "archivebox",
            title: "No past events",
            message: "Events an admin archives move here."
        ) { EmptyView() }
            .scrollableState()
            .accessibilityIdentifier("events.pastEmpty")
    }

    @ToolbarContentBuilder
    private var toolbarContent: some ToolbarContent {
        ToolbarItem(placement: .topBarLeading) {
            Menu {
                if let email = env.session.me?.email {
                    Section(orgName) { Text(email) }
                }
                Button("Settings", systemImage: "gearshape") { showingSettings = true }
                Button("How scanme works", systemImage: "questionmark.circle") { showingHowItWorks = true }
            } label: {
                // A person, not a building: this is the rep's account, with the company named inside.
                Label("Account", systemImage: "person.crop.circle")
                    .font(Theme.Typography.secondary)
            }
            .accessibilityLabel("Account and settings")
            .accessibilityHint("Signed in to \(orgName)")
            .accessibilityIdentifier("events.accountMenu")
        }

        ToolbarItem(placement: .topBarTrailing) {
            // A failed sync is a red row above the events (`failedSyncBanner`): the iOS 26 glass bar
            // draws only a toolbar item's icon, in its own color, so a red warning there said nothing.
            if sync.pendingCount > 0 {
                Button { explainingSync = true } label: {
                    Label("\(StatsCopy.count(sync.pendingCount, "lead")) to sync", systemImage: "arrow.triangle.2.circlepath")
                        .labelStyle(.titleAndIcon)
                        .font(Theme.Typography.caption.weight(.semibold))
                        .foregroundStyle(Theme.Palette.warning)
                }
                .accessibilityIdentifier("events.queued")
            }
        }

        if canManage {
            ToolbarItem(placement: .topBarTrailing) {
                Button {
                    showingCreate = true
                } label: {
                    Label("Create Event", systemImage: "plus")
                }
                .accessibilityIdentifier("events.create")
            }
        }
    }

    /// Leads the server did not take: the words and the error color, full width, where the rep
    /// looks first. Tapping it explains what to do.
    private var failedSyncBanner: some View {
        Button { explainingSync = true } label: {
            HStack(spacing: Theme.Spacing.sm) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .accessibilityHidden(true)
                Text("\(StatsCopy.count(sync.failedCount, "lead")) not synced")
                    .font(Theme.Typography.secondary.weight(.semibold))
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: Theme.Spacing.sm)
                Text("What to do")
                    .font(Theme.Typography.caption.weight(.semibold))
                Image(systemName: "chevron.right")
                    .font(Theme.Typography.caption.weight(.semibold))
                    .accessibilityHidden(true)
            }
            .foregroundStyle(Theme.Palette.error)
            .padding(.horizontal, Theme.Spacing.md)
            .padding(.vertical, Theme.Spacing.sm)
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
            .background(Theme.Palette.error.opacity(0.12),
                        in: RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .padding(.horizontal, Theme.Spacing.md)
        .padding(.bottom, Theme.Spacing.xs)
        .accessibilityLabel("\(StatsCopy.count(sync.failedCount, "lead")) not synced")
        .accessibilityHint("Explains how to fix them")
        .accessibilityIdentifier("events.failed")
    }

    private var syncAlertTitle: String {
        sync.failedCount > 0 ? "\(StatsCopy.count(sync.failedCount, "lead")) didn't sync" : "Leads waiting to sync"
    }

    private var syncAlertMessage: String {
        let waiting = sync.pendingCount > 0
            ? "\(StatsCopy.count(sync.pendingCount, "lead")) \(sync.pendingCount == 1 ? "is" : "are") saved on this iPhone and will sync on their own. "
            : ""
        guard sync.failedCount > 0 else { return waiting + "Nothing is lost. Keep capturing." }
        return waiting + "The server didn't accept \(sync.failedCount == 1 ? "one lead" : "some leads"). "
            + "Open the event, tap View leads, check the lead marked Failed, then swipe left on it and tap Retry."
    }

    /// The deployment's company name (from /me), falling back before /me resolves.
    private var orgName: String {
        env.session.orgName ?? "Organization"
    }
}

/// One event row: name plus a formatted start date and optional location.
private struct EventRow: View {
    let event: EventOut

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            Text(event.name)
                .font(Theme.Typography.heading)
            VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                Text(EventDay.summary(start: event.startsAt, end: event.endsAt, timezone: event.timezone))
                if let location = event.location, !location.isEmpty {
                    Text(location)
                }
            }
            .font(Theme.Typography.secondary)
            .foregroundStyle(.secondary)
        }
        .padding(.vertical, Theme.Spacing.xs)
    }

}

/// Date-only event creation with optional metadata and an explicit single-day default.
private struct CreateEventSheet: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(\.dismiss) private var dismiss
    let model: EventsModel

    @State private var draft = EventFormDraft()

    var body: some View {
        NavigationStack {
            Form {
                EventFormFields(draft: $draft, prefix: "createEvent")
                if let message = model.errorMessage {
                    Section {
                        Text(message)
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(Theme.Palette.error)
                    }
                }
            }
            .scrollDismissesKeyboard(.interactively)
            .disabled(model.isLoading)
            .navigationTitle("New Event")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Create") { submit() }
                        .disabled(!canSubmit)
                        .accessibilityIdentifier("createEvent.submit")
                }
                ToolbarItemGroup(placement: .keyboard) {
                    Spacer()
                    Button("Done") { FormKeyboard.dismiss() }
                        .accessibilityIdentifier("createEvent.keyboardDone")
                }
            }
            .overlay {
                if model.isLoading {
                    ProgressView().controlSize(.large)
                }
            }
        }
    }

    private var canSubmit: Bool {
        draft.valid && !model.isLoading
    }

    private func submit() {
        let event = draft.create
        let account = env.session.me?.id
        Task {
            let ok = await model.create(
                event: event,
                api: env.api,
                stillCurrent: { [env] in account != nil && env.session.me?.id == account }
            )
            if ok { dismiss() }
        }
    }
}
