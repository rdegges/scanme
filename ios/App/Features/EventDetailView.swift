import ScanmeKit
import SwiftData
import SwiftUI

/// Event home for the booth (ELEVATION_PLAN Wave 5.5): action-first. A rep opening an event wants
/// two things — capture the next lead, and see how they're doing — not timezone/config. So the big
/// **Scan** CTA and a live local stat strip lead; the join code, dates, and configured fields are
/// demoted into a collapsed "Event details". The stat strip reads the on-device store (`@Query`), so
/// it's instant and correct offline.
struct EventDetailView: View {
    let event: EventOut

    @Environment(AppEnvironment.self) private var env
    @Query private var leads: [LeadRecord]
    @State private var model = Model()

    init(event: EventOut) {
        self.event = event
        let id = event.id
        _leads = Query(filter: #Predicate<LeadRecord> { $0.eventID == id })
    }

    var body: some View {
        ScrollView {
            VStack(spacing: Theme.Spacing.md) {
                captureCard
                statStrip
                joinCodeCard
                detailsCard
            }
            .padding(Theme.Spacing.md)
        }
        .background(Theme.Palette.background)
        .navigationTitle(event.name)
        .navigationBarTitleDisplayMode(.large)
        .task { await model.load(eventID: event.id, api: env.api) }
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

    // MARK: - Join code

    private var joinCodeCard: some View {
        Card {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                SectionHeader(title: "Join code", systemImage: "person.badge.plus")
                Text("Share this so teammates can join and capture into the same event.")
                    .font(Theme.Typography.caption).foregroundStyle(.secondary)
                ShareLink(item: event.joinCode) {
                    HStack {
                        Text(event.joinCode)
                            .font(Theme.Typography.title).monospaced().textSelection(.enabled)
                        Spacer()
                        Image(systemName: "square.and.arrow.up").foregroundStyle(Theme.Palette.accent)
                    }
                    .padding(Theme.Spacing.sm)
                    .background(Theme.Palette.accentSoft, in: RoundedRectangle(cornerRadius: Theme.Radius.sm, style: .continuous))
                }
                .accessibilityLabel("Share join code \(event.joinCode)")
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
