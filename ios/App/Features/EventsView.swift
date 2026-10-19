import ScanmeKit
import SwiftUI

/// Events home (BUILD_PLAN §6.3): the landing screen after org setup. Lists the team's events,
/// supports pull-to-refresh, a create sheet, and surfaces sync/org status in the toolbar.
struct EventsView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @State private var model = EventsModel()
    @State private var showingCreate = false
    @State private var showingSettings = false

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
                .task { await model.load(api: env.api) }
                .refreshable { await model.load(api: env.api) }
        }
        .environment(model)
    }

    private var canManage: Bool { Role.isAdmin(env.session.role) }

    @ViewBuilder
    private var content: some View {
        VStack(spacing: 0) {
            Picker("Show", selection: $model.scope) {
                ForEach(EventScope.allCases) { Text($0.title).tag($0) }
            }
            .pickerStyle(.segmented)
            .padding(.horizontal, Theme.Spacing.md)
            .padding(.vertical, Theme.Spacing.xs)
            .accessibilityIdentifier("events.scope")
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
            } label: {
                Label(orgName, systemImage: "building.2")
                    .font(Theme.Typography.secondary)
            }
            .accessibilityLabel("Organization \(orgName) and account menu")
            .accessibilityIdentifier("events.accountMenu")
        }

        ToolbarItem(placement: .topBarTrailing) {
            if sync.failedCount > 0 {
                let queued = sync.pendingCount > 0 ? "\(sync.pendingCount) queued · " : ""
                Label("\(queued)\(sync.failedCount) failed", systemImage: "exclamationmark.triangle")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(Theme.Palette.error)
                    .accessibilityLabel("\(sync.failedCount) leads failed to sync; open the event's lead list to retry")
                    .accessibilityIdentifier("events.failed")
            } else if sync.pendingCount > 0 {
                Label("\(sync.pendingCount) queued", systemImage: "arrow.triangle.2.circlepath")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(Theme.Palette.warning)
                    .accessibilityLabel("\(sync.pendingCount) leads queued to sync")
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
