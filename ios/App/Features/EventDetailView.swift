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
    @Environment(SyncService.self) private var sync
    @Environment(EventsModel.self) private var eventsModel
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase
    @Query private var leads: [LeadRecord]
    @State private var model = Model()
    @State private var showingEdit = false
    @State private var showingExport = false
    @State private var showingHowItWorks = false
    /// True once the in-content title has scrolled under the bar, so the bar shows the name instead.
    @State private var titleScrolledAway = false

    init(event: EventOut) {
        _event = State(initialValue: event)
        let id = event.id
        _leads = Query(filter: #Predicate<LeadRecord> { $0.eventID == id })
    }

    var body: some View {
        ScrollView {
            VStack(spacing: Theme.Spacing.md) {
                if let state = sync.pullStates[event.id], state.failed {
                    RefreshFailedNotice(
                        message: "Couldn't refresh the team's leads. These counts are what's on this phone.",
                        lastRefreshed: state.lastRefreshed, isLoading: state.isLoading, id: "event"
                    ) { Task { await sync.pullLeads(eventID: event.id) } }
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                }
                // The system large title is one line, so long names ("KubeCon NA 2026 Booth Review")
                // were cut off. The full name wraps here instead; the bar shows it once this scrolls away.
                Text(event.name)
                    .font(dynamicTypeSize.isAccessibilitySize ? .title.bold() : Theme.Typography.display)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityAddTraits(.isHeader)
                    .accessibilityIdentifier("event.title")
                captureCard
                statStrip
                detailsCard
            }
            .padding(Theme.Spacing.md)
        }
        .refreshable { await sync.pullLeads(eventID: event.id) }
        .onScrollGeometryChange(for: Bool.self) { geometry in
            geometry.contentOffset.y + geometry.contentInsets.top > 56
        } action: { _, scrolled in
            titleScrolledAway = scrolled
        }
        .background(Theme.Palette.background)
        .navigationTitle(dynamicTypeSize.isAccessibilitySize ? "Event" : event.name)
        .navigationBarTitleDisplayMode(.inline)
        .task { await model.load(eventID: event.id, api: env.api) }
        // The strip reads the local store; this keeps it the team's. Read the event's leads on
        // appear, then every few seconds while the screen is visible and the app is in front, and
        // after a local sync. SwiftUI cancels the loop when the screen goes or the app leaves.
        .task(id: scenePhase == .active) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                await sync.pullLeads(eventID: event.id)
                do { try await Task.sleep(for: SyncService.teamRefreshInterval) } catch { return }
            }
        }
        .onChange(of: sync.completedSyncs) { Task { await sync.pullLeads(eventID: event.id) } }
        .toolbar {
            ToolbarItem(placement: .principal) {
                // The name is already on screen in full; repeat it in the bar only once it scrolls off.
                Text(dynamicTypeSize.isAccessibilitySize ? "Event" : event.name)
                    .font(Theme.Typography.heading)
                    .lineLimit(1)
                    .opacity(titleScrolledAway ? 1 : 0)
                    .accessibilityHidden(!titleScrolledAway)
            }
            ToolbarItem(placement: .topBarTrailing) {
                Button { showingHowItWorks = true } label: {
                    Label("How scanme works", systemImage: "questionmark.circle")
                }
                .accessibilityIdentifier("event.howItWorks")
            }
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
                Task { await eventsModel.load(api: env.api) }
                if archivedChanged { dismiss() }  // the event changed lists, so go back to them
            }
        }
        .sheet(isPresented: $showingExport) { ExportSheet(event: event) }
        .sheet(isPresented: $showingHowItWorks) { HowItWorksView() }
    }

    // MARK: - Capture (the money action)

    private var captureCard: some View {
        Card {
            VStack(alignment: .leading, spacing: Theme.Spacing.md) {
                VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                    Text("Capture a connection")
                        .font(Theme.Typography.title)
                    Text("Scan a badge, then add your conversation notes.")
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(.secondary)
                }
                NavigationLink {
                    BadgeCaptureView(eventID: event.id)
                } label: {
                    Label("Scan a badge", systemImage: "camera.viewfinder")
                }
                .buttonStyle(PrimaryButtonStyle())
                .accessibilityIdentifier("event.scan")

                NavigationLink {
                    CaptureView(eventID: event.id)
                } label: {
                    Label("Enter manually", systemImage: "square.and.pencil")
                }
                .buttonStyle(SecondaryButtonStyle())
                .accessibilityIdentifier("event.capture")
            }
        }
    }

    // MARK: - Live local stats

    private var statStrip: some View {
        Card {
            VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                Text("At a glance")
                    .font(Theme.Typography.heading)
                    .accessibilityAddTraits(.isHeader)
                actionLayout {
                    StatTile(value: "\(leads.count)", label: "Captured", systemImage: "person.2.fill",
                             id: "event.count", understated: true)
                    StatTile(value: "\(leads.filter(\.hotFlag).count)", label: "Hot",
                             systemImage: "flame.fill", tint: Theme.Palette.hot, understated: true)
                    StatTile(value: "\(leads.filter(\.needsReview).count)", label: "To review",
                             systemImage: "exclamationmark.triangle.fill", tint: Theme.Palette.warning, understated: true)
                }
                if unsynced > 0 {
                    // "Captured" counts this phone's copy; Stats counts what reached the server.
                    Text("\(StatsCopy.count(unsynced, "lead")) on this iPhone \(unsynced == 1 ? "hasn't" : "haven't") synced yet. Stats count \(unsynced == 1 ? "it" : "them") once \(unsynced == 1 ? "it reaches" : "they reach") the server.")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("event.unsynced")
                }
                NavigationLink {
                    LeadListView(eventID: event.id)
                } label: {
                    Label("View leads", systemImage: "person.crop.rectangle.stack")
                }
                .buttonStyle(SecondaryButtonStyle())
                .accessibilityIdentifier("event.viewLeads")

                NavigationLink {
                    EventStatsView(eventID: event.id)
                } label: {
                    HStack(spacing: Theme.Spacing.sm) {
                        Label("Leaderboard & stats", systemImage: "trophy")
                            .font(Theme.Typography.secondary.weight(.medium))
                        Spacer(minLength: 0)
                        Image(systemName: "chevron.right")
                            .font(Theme.Typography.caption.weight(.semibold))
                            .accessibilityHidden(true)
                    }
                    .foregroundStyle(Theme.Palette.accent)
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("event.stats")
            }
        }
    }

    /// This event's leads the server does not have yet (never sent, or rejected).
    private var unsynced: Int { leads.filter { $0.status != .synced }.count }

    // MARK: - Collapsed details

    private var actionLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(spacing: Theme.Spacing.sm))
    }

    private var detailsCard: some View {
        Card {
            DisclosureGroup {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    detailRow("When", EventDay.summary(start: event.startsAt, end: event.endsAt, timezone: event.timezone))
                    detailRow("Time zone", event.timezone)
                    if let location = event.location, !location.isEmpty {
                        detailRow("Location", location)
                    }
                    if let description = event.description, !description.isEmpty {
                        detailRow("Description", description)
                    }
                    if let campaign = event.campaignName, !campaign.isEmpty {
                        detailRow("Campaign", campaign)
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

}

extension EventDetailView {
    /// Loads the full event detail (including custom fields) on appear.
    @MainActor
    @Observable
    final class Model {
        var detail: EventDetail?
        var errorMessage: String?

        func load(eventID: UUID, api: any ScanmeAPI) async {
            errorMessage = nil
            if detail == nil { detail = EventDetailCache.load(eventID) }
            do {
                let fresh = try await api.event(eventID)
                guard !Task.isCancelled else { return }
                detail = fresh
                EventDetailCache.save(fresh)
            } catch let e as APIError {
                errorMessage = e.message
            } catch {
                errorMessage = error.localizedDescription
            }
        }
    }
}
