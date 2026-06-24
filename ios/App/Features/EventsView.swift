import ScanmeKit
import SwiftUI

/// Events home (BUILD_PLAN §6.3): the landing screen after org setup. Lists the team's events,
/// supports pull-to-refresh, a create sheet, and surfaces sync/org status in the toolbar.
struct EventsView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @State private var model = EventsModel()
    @State private var showingCreate = false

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
                .task { await model.load(api: env.api) }
                .refreshable { await model.load(api: env.api) }
        }
    }

    @ViewBuilder
    private var content: some View {
        if model.events.isEmpty, model.isLoading {
            ProgressView()
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if model.events.isEmpty {
            emptyState
        } else {
            eventList
        }
    }

    private var eventList: some View {
        List {
            if let message = model.errorMessage {
                Text(message)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(Theme.Palette.error)
            }
            ForEach(model.events) { event in
                NavigationLink(value: event) {
                    EventRow(event: event)
                }
            }
        }
        .listStyle(.insetGrouped)
    }

    private var emptyState: some View {
        ContentUnavailableView {
            Label("No events yet", systemImage: "calendar.badge.plus")
        } description: {
            Text("Create your first event to start capturing leads.")
        } actions: {
            Button("Create Event") { showingCreate = true }
                .buttonStyle(PrimaryButtonStyle())
                .frame(maxWidth: 260)
                .accessibilityIdentifier("events.empty.create")
        }
    }

    @ToolbarContentBuilder
    private var toolbarContent: some ToolbarContent {
        ToolbarItem(placement: .topBarLeading) {
            Menu {
                if let email = env.session.me?.email {
                    Section(orgName) { Text(email) }
                }
                Button("Sign Out", role: .destructive) { env.signOut() }
            } label: {
                Label(orgName, systemImage: "building.2")
                    .font(Theme.Typography.secondary)
            }
            .accessibilityLabel("Organization \(orgName) and account menu")
        }

        ToolbarItem(placement: .topBarTrailing) {
            if sync.pendingCount > 0 {
                Label("\(sync.pendingCount) queued", systemImage: "arrow.triangle.2.circlepath")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(Theme.Palette.warning)
                    .accessibilityLabel("\(sync.pendingCount) leads queued to sync")
            }
        }

        ToolbarItem(placement: .topBarTrailing) {
            Button {
                showingCreate = true
            } label: {
                Label("Create Event", systemImage: "plus")
            }
            .accessibilityIdentifier("events.create")
        }
    }

    /// Active tenant's display name, falling back to a neutral label before `/me` resolves.
    private var orgName: String {
        let me = env.session.me
        return me?.memberships.first { $0.teamId == env.session.activeTenantId }?.name ?? "Organization"
    }
}

/// One event row: name plus a formatted start date and optional location.
private struct EventRow: View {
    let event: EventOut

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            Text(event.name)
                .font(Theme.Typography.heading)
            HStack(spacing: Theme.Spacing.sm) {
                Text(Self.displayDate(event.startsAt))
                if let location = event.location, !location.isEmpty {
                    Text("·")
                    Text(location)
                }
            }
            .font(Theme.Typography.secondary)
            .foregroundStyle(.secondary)
        }
        .padding(.vertical, Theme.Spacing.xs)
    }

    /// Parse the ISO-8601 `startsAt` string for display; fall back to the raw string if it
    /// doesn't parse (the DTO keeps timestamps as strings).
    private static func displayDate(_ iso: String) -> String {
        guard let date = isoParser.date(from: iso) else { return iso }
        return date.formatted(date: .abbreviated, time: .shortened)
    }

    private static let isoParser: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()
}

/// Create-event sheet: name, timezone (defaults to the device zone), and a start-date picker
/// serialized to an ISO-8601 string for `EventCreate.startsAt`.
private struct CreateEventSheet: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(\.dismiss) private var dismiss
    let model: EventsModel

    @State private var name = ""
    @State private var timezone = TimeZone.current.identifier
    @State private var startsAt = Date.now

    var body: some View {
        NavigationStack {
            Form {
                Section("Event") {
                    TextField("Name", text: $name)
                        .textInputAutocapitalization(.words)
                        .accessibilityIdentifier("createEvent.name")
                    TextField("Timezone", text: $timezone)
                        .autocorrectionDisabled()
                        .textInputAutocapitalization(.never)
                }
                Section("Start") {
                    DatePicker(
                        "Starts",
                        selection: $startsAt,
                        displayedComponents: [.date, .hourAndMinute]
                    )
                }
                if let message = model.errorMessage {
                    Section {
                        Text(message)
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(Theme.Palette.error)
                    }
                }
            }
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
            }
            .overlay {
                if model.isLoading {
                    ProgressView().controlSize(.large)
                }
            }
        }
    }

    private var canSubmit: Bool {
        !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !timezone.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !model.isLoading
    }

    private func submit() {
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedTimezone = timezone.trimmingCharacters(in: .whitespacesAndNewlines)
        let iso = ISO8601DateFormatter().string(from: startsAt)
        Task {
            let ok = await model.create(
                name: trimmedName,
                timezone: trimmedTimezone,
                startsAt: iso,
                api: env.api
            )
            if ok { dismiss() }
        }
    }
}
