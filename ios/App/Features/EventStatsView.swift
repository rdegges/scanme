import ScanmeKit
import SwiftUI

/// In-app Stats & Leaderboard for one event (BUILD_PLAN §12/§13). Read-only view over the
/// server-computed rollup: the rep's own numbers, the booth's totals "as of last sync", and the
/// quality-weighted leaderboard with its three categories. Scores are authoritative server-side
/// (§13.3); this screen just renders the latest snapshot.
struct EventStatsView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @State private var model = Model()
    @State private var category: Category = .mostLeads

    enum Category: String, CaseIterable, Identifiable {
        case mostLeads = "Most Leads"
        case bestNotes = "Best Notes"
        case mostHot = "Most Hot"
        var id: String { rawValue }
    }

    var body: some View {
        List {
            if model.isLoading {
                loadingRow
            } else if let message = model.errorMessage {
                Text(message)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(Theme.Palette.error)
            } else {
                personalSection
                eventSection
                leaderboardSection
            }
        }
        .navigationTitle("Stats")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await model.load(eventID: eventID, api: env.api) }
        .task { await model.load(eventID: eventID, api: env.api) }
    }

    private var loadingRow: some View {
        HStack {
            ProgressView()
            Text("Loading stats…").font(Theme.Typography.secondary).foregroundStyle(.secondary)
        }
    }

    // MARK: - Personal

    @ViewBuilder
    private var personalSection: some View {
        if let me = model.personal {
            Section("My event") {
                HStack(spacing: Theme.Spacing.sm) {
                    StatTile(value: "\(me.myLeads)", label: "Leads", id: "stats.myLeads")
                    StatTile(value: "\(me.myLeadsToday)", label: "Today", id: "stats.today")
                    StatTile(value: "\(me.myNotes)", label: "Notes", id: "stats.myNotes")
                    StatTile(value: "\(me.myHotLeads)", label: "Hot", id: "stats.myHot",
                             tint: Theme.Palette.hot)
                }
                .listRowInsets(EdgeInsets(top: Theme.Spacing.sm, leading: Theme.Spacing.md,
                                          bottom: Theme.Spacing.sm, trailing: Theme.Spacing.md))
                LabeledContent("My note rate", value: Self.percent(me.noteRate))
                    .accessibilityIdentifier("stats.myNoteRate")
            }
        }
    }

    // MARK: - Event totals

    @ViewBuilder
    private var eventSection: some View {
        if let s = model.stats {
            Section {
                LabeledContent("Total leads", value: "\(s.totalLeads)")
                    .accessibilityIdentifier("stats.totalLeads")
                LabeledContent("Reps", value: "\(s.uniqueReps)")
                LabeledContent("Hot leads", value: "\(s.hotLeads)")
                LabeledContent("Note rate", value: Self.percent(s.noteRate))
            } header: {
                Text("Event")
            } footer: {
                Text("As of \(Self.asOf(s.computedAt))")
            }
        }
    }

    // MARK: - Leaderboard

    @ViewBuilder
    private var leaderboardSection: some View {
        if let board = model.board {
            if board.enabled {
                Section {
                    Picker("Category", selection: $category) {
                        ForEach(Category.allCases) { Text($0.rawValue).tag($0) }
                    }
                    .pickerStyle(.segmented)
                    .accessibilityIdentifier("leaderboard.category")
                    .listRowInsets(EdgeInsets(top: Theme.Spacing.sm, leading: Theme.Spacing.md,
                                              bottom: Theme.Spacing.sm, trailing: Theme.Spacing.md))

                    if let rank = board.myRank {
                        LabeledContent("Your rank", value: "#\(rank)")
                            .font(Theme.Typography.heading)
                            .accessibilityIdentifier("leaderboard.myRank")
                    }

                    ForEach(standings(board)) { row in
                        StandingRow(standing: row, category: category,
                                    isMe: row.userId == env.session.me?.id)
                    }
                } header: {
                    Text("Leaderboard")
                } footer: {
                    Text("Score = scorable + \(board.weights.notes)×notes + "
                         + "\(board.weights.hot)×hot + \(board.weights.custom)×custom fields.")
                }
            } else {
                Section("Leaderboard") {
                    Text("The leaderboard is turned off for this event.")
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("leaderboard.disabled")
                }
            }
        }
    }

    private func standings(_ board: LeaderboardResponse) -> [LeaderboardStanding] {
        switch category {
        case .mostLeads: board.mostLeads
        case .bestNotes: board.bestNotes
        case .mostHot: board.mostHot
        }
    }

    // MARK: - Formatting

    static func percent(_ rate: Double?) -> String {
        guard let rate else { return "—" }
        return rate.formatted(.percent.precision(.fractionLength(0)))
    }

    /// Parse the server's ISO-8601 `computed_at` for a friendly "as of" time, falling back to
    /// the raw string so we never hide the value.
    static func asOf(_ iso: String) -> String {
        let withFractional = ISO8601DateFormatter()
        withFractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let date = withFractional.date(from: iso) ?? ISO8601DateFormatter().date(from: iso)
        return date.map { $0.formatted(date: .abbreviated, time: .shortened) } ?? iso
    }
}

/// A compact metric card for the personal-stats row.
private struct StatTile: View {
    let value: String
    let label: String
    let id: String
    var tint: Color = Theme.Palette.accent

    var body: some View {
        VStack(spacing: 2) {
            Text(value).font(Theme.Typography.title).foregroundStyle(tint)
            Text(label).font(Theme.Typography.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, Theme.Spacing.sm)
        .background(tint.opacity(0.10), in: RoundedRectangle(cornerRadius: Theme.Radius.md))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label): \(value)")
        .accessibilityIdentifier(id)
    }
}

/// One leaderboard row: rank, name, the category's headline metric, and the raw score.
private struct StandingRow: View {
    let standing: LeaderboardStanding
    let category: EventStatsView.Category
    let isMe: Bool

    var body: some View {
        HStack(spacing: Theme.Spacing.md) {
            Text("#\(standing.rank)")
                .font(Theme.Typography.heading.monospacedDigit())
                .foregroundStyle(.secondary)
                .frame(minWidth: 36, alignment: .leading)
            VStack(alignment: .leading, spacing: 2) {
                Text(standing.displayName + (isMe ? " (you)" : ""))
                    .font(Theme.Typography.heading)
                    .lineLimit(1)
                Text(metric).font(Theme.Typography.caption).foregroundStyle(.secondary)
            }
            Spacer(minLength: Theme.Spacing.sm)
            Text("\(standing.score)")
                .font(Theme.Typography.title.monospacedDigit())
                .foregroundStyle(Theme.Palette.accent)
        }
        .padding(.vertical, Theme.Spacing.xs)
        .listRowBackground(isMe ? Theme.Palette.accent.opacity(0.12) : nil)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("standing.\(standing.rank)")
    }

    /// The headline number for the selected category (score is always shown trailing).
    private var metric: String {
        switch category {
        case .mostLeads: "\(standing.scorableLeads) leads · \(standing.leadsWithNotes) notes"
        case .bestNotes: "\(EventStatsView.percent(standing.noteRate)) note rate"
        case .mostHot: "\(standing.hotLeads) hot"
        }
    }
}

extension EventStatsView {
    /// Loads the three read endpoints concurrently and publishes a single snapshot.
    @MainActor
    @Observable
    final class Model {
        var stats: EventStatsOut?
        var personal: PersonalStatsOut?
        var board: LeaderboardResponse?
        var isLoading = false
        var errorMessage: String?

        func load(eventID: UUID, api: any ScanmeAPI) async {
            isLoading = true
            errorMessage = nil
            defer { isLoading = false }
            do {
                async let s = api.eventStats(eventId: eventID)
                async let p = api.myStats(eventId: eventID)
                async let b = api.leaderboard(eventId: eventID)
                (stats, personal, board) = try await (s, p, b)
            } catch let e as APIError {
                errorMessage = e.message
            } catch {
                errorMessage = error.localizedDescription
            }
        }
    }
}
