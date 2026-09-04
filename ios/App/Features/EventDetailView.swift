import ScanmeKit
import SwiftData
import SwiftUI

/// Event home for the booth: action-first. A rep opening an event wants
/// two things — capture the next lead, and see how they're doing — not timezone/config. So the big
/// **Scan** CTA and a live local stat strip lead; the dates and configured fields are
/// demoted into a collapsed "Event details". The stat strip reads the on-device store (`@Query`), so
/// it's instant and correct offline.
struct EventDetailView: View {
    @State private var event: EventOut

    @Environment(AppEnvironment.self) private var env
    @Environment(EventsModel.self) private var eventsModel: EventsModel?
    @Environment(\.dismiss) private var dismiss
    @Query private var leads: [LeadRecord]
    @State private var model = Model()
    @State private var showingEdit = false
    @State private var showingExport = false

    init(event: EventOut) {
        _event = State(initialValue: event)
        let id = event.id
        _leads = Query(filter: #Predicate<LeadRecord> { $0.eventID == id })
    }

    var body: some View {
        ScrollView {
            VStack(spacing: Theme.Spacing.md) {
                captureCard
                statStrip
                detailsCard
            }
            .padding(Theme.Spacing.md)
        }
        .background(Theme.Palette.background)
        .navigationTitle(event.name)
        .navigationBarTitleDisplayMode(.large)
        .task { await model.load(eventID: event.id, api: env.api) }
        .toolbar {
            if Role.isAdmin(env.session.role) {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Edit") { showingEdit = true }
                        .accessibilityIdentifier("event.edit")
                }
            }
            // The handoff to marketing ops: a bulk PII extract, so admins and the owner only. The
            // trailing share icon is where iOS puts "get this out of the app".
            if env.session.role == "admin" || env.session.role == "owner" {
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        showingExport = true
                    } label: {
                        Label("Export leads", systemImage: "square.and.arrow.up")
                    }
                    .accessibilityIdentifier("event.export")
                }
            }
        }
        .sheet(isPresented: $showingEdit, onDismiss: {
            // Custom fields commit on their own screen, so the details card refreshes after any visit.
            Task { await model.load(eventID: event.id, api: env.api) }
        }) {
            EditEventSheet(event: event) { updated in
                let archivedChanged = updated.status != event.status
                event = updated
                Task { await eventsModel?.load(api: env.api) }  // not awaited before leaving: never strand the admin here
                if archivedChanged { dismiss() }  // the event changed lists, so go back to them
            }
        }
        .sheet(isPresented: $showingExport) { ExportSheet(event: event) }
    }

    // MARK: - Capture (the money action)

    private var captureCard: some View {
        Card {
            VStack(spacing: Theme.Spacing.sm) {
                NavigationLink {
                    BadgeCaptureView(eventID: event.id)
                } label: {
                    Label("Scan a badge", systemImage: "camera.viewfinder")
                }
                .buttonStyle(PrimaryButtonStyle())
                .accessibilityIdentifier("event.scan")

                HStack(spacing: Theme.Spacing.sm) {
                    NavigationLink {
                        CaptureView(eventID: event.id)
                    } label: {
                        Label("Enter manually", systemImage: "square.and.pencil")
                    }
                    .buttonStyle(SecondaryButtonStyle())
                    .accessibilityIdentifier("event.capture")

                    NavigationLink {
                        LeadListView(eventID: event.id)
                    } label: {
                        Label("View leads", systemImage: "list.bullet.rectangle")
                    }
                    .buttonStyle(SecondaryButtonStyle())
                    .accessibilityIdentifier("event.viewLeads")
                }
            }
        }
    }

    // MARK: - Live local stats

    private var statStrip: some View {
        Card {
            VStack(spacing: Theme.Spacing.sm) {
                HStack(spacing: Theme.Spacing.sm) {
                    StatTile(value: "\(leads.count)", label: "Captured", systemImage: "person.2.fill",
                             id: "event.count")
                    StatTile(value: "\(leads.filter(\.hotFlag).count)", label: "Hot",
                             systemImage: "flame.fill", tint: Theme.Palette.hot)
                    StatTile(value: "\(leads.filter(\.needsReview).count)", label: "To review",
                             systemImage: "exclamationmark.triangle.fill", tint: Theme.Palette.warning)
                }
                NavigationLink {
                    EventStatsView(eventID: event.id)
                } label: {
                    Label("Leaderboard & stats", systemImage: "trophy.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(SecondaryButtonStyle())
                .accessibilityIdentifier("event.stats")
            }
        }
    }

    // MARK: - Collapsed details

    private var detailsCard: some View {
        Card {
            DisclosureGroup {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    detailRow("When", Self.dateRange(startsAt: event.startsAt, endsAt: event.endsAt))
                    detailRow("Time zone", event.timezone)
                    if let location = event.location, !location.isEmpty {
                        detailRow("Location", location)
                    }
                    customFields
                }
                .padding(.top, Theme.Spacing.sm)
            } label: {
                SectionHeader(title: "Event details", systemImage: "info.circle")
            }
        }
    }

    private func detailRow(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(label).font(Theme.Typography.caption).foregroundStyle(.secondary)
            Text(value).font(Theme.Typography.body)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private var customFields: some View {
        if let fields = model.detail?.customFields, !fields.isEmpty {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                Text("Custom fields").font(Theme.Typography.caption).foregroundStyle(.secondary)
                // Booth-facing: show the field labels the rep will fill, not the internal type/config.
                ForEach(fields) { field in
                    HStack(spacing: Theme.Spacing.xs) {
                        Image(systemName: "circle.fill").font(.system(size: 5)).foregroundStyle(.secondary)
                        Text(field.label).font(Theme.Typography.body)
                        if field.required {
                            Text("required").font(Theme.Typography.caption).foregroundStyle(Theme.Palette.warning)
                        }
                    }
                }
            }
        }
    }

    // MARK: - Date formatting

    private static func dateRange(startsAt: String, endsAt: String?) -> String {
        let start = parse(startsAt).map { $0.formatted(date: .abbreviated, time: .shortened) } ?? startsAt
        guard let endsAt, !endsAt.isEmpty else { return start }
        let end = parse(endsAt).map { $0.formatted(date: .abbreviated, time: .shortened) } ?? endsAt
        return "\(start) – \(end)"
    }

    private static func parse(_ iso: String) -> Date? {
        let withFractional = ISO8601DateFormatter()
        withFractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = withFractional.date(from: iso) { return date }
        return ISO8601DateFormatter().date(from: iso)
    }
}

extension EventDetailView {
    /// Loads the full event detail (including custom fields) on appear.
    @MainActor
    @Observable
    final class Model {
        var detail: EventDetail?
        var errorMessage: String?

        func load(eventID: UUID, api: any ScanmeAPI) async {
            do {
                detail = try await api.event(eventID)
            } catch let e as APIError {
                errorMessage = e.message
            } catch {
                errorMessage = error.localizedDescription
            }
        }
    }
}
