import ScanmeKit
import SwiftUI

/// Event home for the booth: shows the event's vitals (dates, location, shareable join code)
/// and its configured custom fields, then routes into the two primary booth flows —
/// capturing a lead and reviewing captured leads.
struct EventDetailView: View {
    let event: EventOut

    @Environment(AppEnvironment.self) private var env
    @State private var model = Model()

    var body: some View {
        List {
            Section {
                LabeledContent("When") {
                    Text(Self.dateRange(startsAt: event.startsAt, endsAt: event.endsAt))
                        .multilineTextAlignment(.trailing)
                }
                LabeledContent("Time zone", value: event.timezone)
                if let location = event.location, !location.isEmpty {
                    LabeledContent("Location", value: location)
                }
            }

            Section("Join code") {
                // The join code is what teammates type to join the event, so surface it big
                // and make it shareable for quick distribution at the booth.
                ShareLink(item: event.joinCode) {
                    HStack {
                        Text(event.joinCode)
                            .font(Theme.Typography.title)
                            .monospaced()
                            .textSelection(.enabled)
                        Spacer()
                        Image(systemName: "square.and.arrow.up")
                            .foregroundStyle(Theme.Palette.accent)
                    }
                }
                .accessibilityLabel("Share join code \(event.joinCode)")
            }

            customFieldsSection

            Section {
                NavigationLink {
                    BadgeCaptureView(eventID: event.id)
                } label: {
                    Label("Scan a badge", systemImage: "camera.viewfinder")
                }
                .buttonStyle(PrimaryButtonStyle())
                .listRowInsets(EdgeInsets())
                .listRowBackground(Color.clear)
                .accessibilityIdentifier("event.scan")

                NavigationLink("Enter manually") {
                    CaptureView(eventID: event.id)
                }
                .accessibilityIdentifier("event.capture")

                NavigationLink("View leads") {
                    LeadListView(eventID: event.id)
                }
                .accessibilityIdentifier("event.viewLeads")

                NavigationLink("Leaderboard & stats") {
                    EventStatsView(eventID: event.id)
                }
                .accessibilityIdentifier("event.stats")
            }
        }
        .navigationTitle(event.name)
        .navigationBarTitleDisplayMode(.large)
        .task { await model.load(eventID: event.id, api: env.api) }
    }

    @ViewBuilder
    private var customFieldsSection: some View {
        Section("Custom fields") {
            if model.isLoading {
                HStack {
                    ProgressView()
                    Text("Loading custom fields…")
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(.secondary)
                }
            } else if let errorMessage = model.errorMessage {
                Text(errorMessage)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(Theme.Palette.error)
            } else if let fields = model.detail?.customFields, !fields.isEmpty {
                ForEach(fields) { field in
                    LabeledContent {
                        Text(field.fieldType)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                    } label: {
                        HStack(spacing: Theme.Spacing.xs) {
                            Text(field.label)
                            if field.required {
                                Text("Required")
                                    .font(Theme.Typography.caption)
                                    .foregroundStyle(Theme.Palette.warning)
                            }
                        }
                    }
                }
            } else {
                Text("No custom fields")
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(.secondary)
            }
        }
    }

    /// Parse the backend's ISO-8601 timestamps for display, falling back to the raw string
    /// when parsing fails so we never hide information from the user at the booth.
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
        var isLoading = false
        var errorMessage: String?

        func load(eventID: UUID, api: any ScanmeAPI) async {
            isLoading = true
            errorMessage = nil
            defer { isLoading = false }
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
