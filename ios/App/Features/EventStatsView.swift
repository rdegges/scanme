import Charts
import ScanmeKit
import SwiftUI

/// In-app Stats & Leaderboard for one event (BUILD_PLAN §6.7). A read-only
/// view over the server-computed rollup, but presented as the competitive hook it needs to be: a hero
/// rank card, a medal podium, a leads-over-time chart, and a celebration when the rep takes #1. Scores
/// stay authoritative server-side (BUILD_PLAN §6.7); this screen renders the latest snapshot.
struct EventStatsView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.scenePhase) private var scenePhase
    @State private var model = Model()
    @State private var category: Category = .mostLeads
    @State private var celebrated = false
    @State private var showConfetti = false

    /// The three boards. The first ranks by the server's weighted score, not by lead count, so it
    /// is called what it is ("Top Score", in points); the case keeps its wire name, `most_leads`.
    enum Category: String, CaseIterable, Identifiable {
        case mostLeads = "Top Score"
        case bestNotes = "Best Notes"
        case mostHot = "Most Hot"
        var id: String { rawValue }

        /// The number this board ranks by, so the podium and the rows lead with it.
        func measure(_ s: LeaderboardStanding) -> String {
            switch self {
            case .mostLeads: StatsCopy.points(s.score)
            case .bestNotes: EventStatsView.percent(s.noteRate)
            case .mostHot: "\(s.hotLeads) hot"
            }
        }

        /// `measure` with its unit, for VoiceOver.
        func spokenMeasure(_ s: LeaderboardStanding) -> String {
            switch self {
            case .mostLeads: StatsCopy.spokenPoints(s.score)
            case .bestNotes: "note rate \(EventStatsView.percent(s.noteRate))"
            case .mostHot: StatsCopy.count(s.hotLeads, "hot lead")
            }
        }

        /// Best Notes and Most Hot rank only reps who qualify, so they can be empty while Top Score
        /// is not; Top Score is empty only before the event's first lead. The Best Notes copy leaves
        /// out the minimum lead count: it is a server setting the leaderboard response does not carry.
        var empty: (icon: String, title: String, message: String) {
            switch self {
            case .mostLeads: ("person.crop.rectangle.badge.plus", "No leads yet",
                              "Scan a badge or add a lead to start the board.")
            case .bestNotes: ("note.text", "No one qualifies yet",
                              "Reps need a few leads, including at least one with notes.")
            case .mostHot: ("flame", "No hot leads yet", "Flag a lead as hot to put a rep on this board.")
            }
        }
    }

    var body: some View {
        ScrollView {
            if model.isLoading {
                ScanmeLoadingState(label: "Loading stats…").padding(.top, Theme.Spacing.xxl)
            } else if let message = model.errorMessage {
                ScanmeErrorState(message: message) { Task { await model.load(eventID: eventID, api: env.api) } }
                    .padding(.top, Theme.Spacing.xl)
            } else {
                VStack(spacing: Theme.Spacing.md) {
                    if model.refreshFailed {
                        RefreshFailedNotice(
                            message: "Couldn't refresh the stats. Showing the last numbers.",
                            lastRefreshed: model.lastLoaded, isLoading: model.isRefreshing, id: "stats"
                        ) { Task { await model.load(eventID: eventID, api: env.api) } }
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                    }
                    heroRankCard
                    personalCard
                    trendCard
                    leaderboardCard
                    eventTotalsCard
                }
                .padding(Theme.Spacing.md)
            }
        }
        .background(Theme.Palette.background)
        .overlay { if showConfetti, !reduceMotion { ConfettiView().allowsHitTesting(false).transition(.opacity) } }
        .navigationTitle("Stats")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await model.load(eventID: eventID, api: env.api) }
        // Teammates capture while this is open: read the board again while it is on screen and
        // the app is in front, and after the rep's own sync. SwiftUI cancels the loop otherwise.
        .task(id: scenePhase == .active) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                await model.load(eventID: eventID, api: env.api)
                maybeCelebrate()
                do { try await Task.sleep(for: SyncService.teamRefreshInterval) } catch { return }
            }
        }
        .onChange(of: sync.completedSyncs) { Task { await model.load(eventID: eventID, api: env.api) } }
    }

    // MARK: - Hero rank

    @ViewBuilder
    private var heroRankCard: some View {
        if let board = model.board, board.enabled, let rank = board.myRank {
            Card {
                HStack(spacing: Theme.Spacing.lg) {
                    VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                        Text(rank == 1 ? "You're in the lead" : "Your rank by score")
                            .font(Theme.Typography.secondary).foregroundStyle(.secondary)
                        HStack(alignment: .firstTextBaseline, spacing: Theme.Spacing.xs) {
                            Text("#\(rank)")
                                .font(Theme.Typography.metricLarge)
                                .foregroundStyle(Theme.Palette.accent)
                            if rank == 1 {
                                Image(systemName: "trophy.fill")
                                    .font(.title)
                                    .foregroundStyle(Theme.Palette.gold)
                                    // Reduce Motion: the value never changes, so the trophy stays still.
                                    .symbolEffect(.bounce, value: Self.celebrates(reduceMotion: reduceMotion) && celebrated)
                            }
                        }
                        Text(StatsCopy.chaseLine(me: env.session.me?.id, board: board.mostLeads))
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                }
            }
            .accessibilityIdentifier("leaderboard.myRank")
            .accessibilityElement(children: .combine)
            .accessibilityLabel("Your rank by score: number \(rank). "
                                + StatsCopy.chaseLine(me: env.session.me?.id, board: board.mostLeads))
        }
    }

    // MARK: - Personal

    @ViewBuilder
    private var personalCard: some View {
        if let me = model.personal {
            Card {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    SectionHeader(title: "Your event", systemImage: "person.fill")
                    personalLayout {
                        StatTile(value: "\(me.myLeads)", label: "Leads", systemImage: "person.crop.rectangle",
                                 id: "stats.myLeads")
                        StatTile(value: "\(me.myLeadsToday)", label: "Today", systemImage: "sun.max",
                                 id: "stats.today")
                        StatTile(value: "\(me.myNotes)", label: "Notes", systemImage: "note.text",
                                 id: "stats.myNotes")
                        StatTile(value: "\(me.myHotLeads)", label: "Hot", systemImage: "flame.fill",
                                 tint: Theme.Palette.hot, id: "stats.myHot")
                    }
                    LabeledContent("Note rate", value: Self.percent(me.noteRate))
                        .font(Theme.Typography.secondary)
                        .accessibilityIdentifier("stats.myNoteRate")
                }
            }
        }
    }

    private var personalLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(spacing: Theme.Spacing.sm))
    }

    // MARK: - Trend chart

    @ViewBuilder
    private var trendCard: some View {
        if let s = model.stats, !s.leadsOverTime.isEmpty {
            Card {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    SectionHeader(title: "Leads over time", systemImage: "chart.bar.fill")
                    // The x value is the full event-local date and hour, so 10:00 on two days are two
                    // bars in order; only the labels are shortened.
                    let multiDay = LeadsOverTimeBucket.spansDays(s.leadsOverTime)
                    Chart(s.leadsOverTime) { bucket in
                        BarMark(
                            x: .value("Hour", bucket.hour),
                            y: .value("Leads", bucket.count)
                        )
                        .foregroundStyle(Theme.Palette.accent.gradient)
                        .cornerRadius(4)
                        .accessibilityLabel(LeadsOverTimeBucket.barLabel(bucket.hour, multiDay: multiDay))
                        .accessibilityValue("\(bucket.count)")
                    }
                    .chartXAxis {
                        AxisMarks { value in
                            AxisValueLabel {
                                if let hour = value.as(String.self) { axisLabel(hour, in: s.leadsOverTime, multiDay: multiDay) }
                            }
                        }
                    }
                    .chartYAxis { AxisMarks(position: .leading) }
                    .frame(height: 160)
                    .accessibilityLabel("Leads captured per hour")
                    Text(multiDay ? "Hours are in the event's time zone. Each day starts with its date."
                                  : "Hours are in the event's time zone.")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    /// The hour, with the day under the first bar of each day when the chart spans days.
    @ViewBuilder
    private func axisLabel(_ hour: String, in buckets: [LeadsOverTimeBucket], multiDay: Bool) -> some View {
        let day = hour.prefix(10)
        let firstOfDay = buckets.first { $0.hour.prefix(10) == day }?.hour == hour
        VStack(spacing: 0) {
            Text(LeadsOverTimeBucket.hourLabel(hour))
            if multiDay, firstOfDay { Text(LeadsOverTimeBucket.dayLabel(hour)).fontWeight(.semibold) }
        }
    }

    // MARK: - Leaderboard

    @ViewBuilder
    private var leaderboardCard: some View {
        if let board = model.board {
            Card {
                VStack(alignment: .leading, spacing: Theme.Spacing.md) {
                    SectionHeader(title: "Leaderboard", systemImage: "trophy.fill")
                    if board.enabled {
                        Picker("Category", selection: $category) {
                            ForEach(Category.allCases) { Text($0.rawValue).tag($0) }
                        }
                        .pickerStyle(.segmented)
                        .accessibilityIdentifier("leaderboard.category")

                        let rows = standings(board)
                        if rows.isEmpty {
                            ScanmeEmptyState(icon: category.empty.icon, title: category.empty.title,
                                             message: category.empty.message) { EmptyView() }
                                .accessibilityElement(children: .combine)
                                .accessibilityIdentifier("leaderboard.empty")
                        } else {
                            let layout = PodiumLayout(rows, showsPodium: !dynamicTypeSize.isAccessibilitySize)
                            if !layout.columns.isEmpty {
                                Podium(columns: layout.columns, board: rows, category: category, meId: env.session.me?.id)
                            }
                            ForEach(layout.rows) { row in
                                StandingRow(standing: row, category: category, isMe: row.userId == env.session.me?.id,
                                            tied: StatsCopy.isTied(row, in: rows))
                            }
                            if rows.contains(where: { StatsCopy.isTied($0, in: rows) }) {
                                Text("Tied reps share a place, so the next place is skipped.")
                                    .font(Theme.Typography.caption)
                                    .foregroundStyle(.secondary)
                                    .accessibilityIdentifier("leaderboard.tieNote")
                            }
                        }
                        // Only Top Score shows points; the other boards lead with their own measure.
                        if category == .mostLeads {
                            Text(StatsCopy.pointsRule(board.weights))
                                .font(Theme.Typography.caption)
                                .foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityIdentifier("leaderboard.pointsRule")
                        }
                    } else {
                        Text("The leaderboard is turned off for this event.")
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("leaderboard.disabled")
                    }
                }
            }
        }
    }

    // MARK: - Event totals

    @ViewBuilder
    private var eventTotalsCard: some View {
        if let s = model.stats {
            Card {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    SectionHeader(title: "Event totals", systemImage: "building.2.fill")
                    row("Total leads", "\(s.totalLeads)", id: "stats.totalLeads")
                    row("Reps", "\(s.uniqueReps)")
                    row("Hot leads", "\(s.hotLeads)")
                    row("Note rate", Self.percent(s.noteRate))
                    // The event screen's "Captured" counts this phone's copy, so say what this counts.
                    Text("Counts leads on the server. Two scans with the same email count as one person. "
                         + "Leads still on a phone count after they sync. As of \(Self.asOf(s.computedAt)).")
                        .font(Theme.Typography.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("stats.totalsNote")
                }
            }
        }
    }

    private func row(_ label: String, _ value: String, id: String? = nil) -> some View {
        LabeledContent(label, value: value)
            .font(Theme.Typography.body)
            .accessibilityIdentifier(id ?? "")
    }

    private func standings(_ board: LeaderboardResponse) -> [LeaderboardStanding] {
        switch category {
        case .mostLeads: board.mostLeads
        case .bestNotes: board.bestNotes
        case .mostHot: board.mostHot
        }
    }

    /// Whether the #1 moment animates (confetti, a bouncing trophy). With Reduce Motion the rep
    /// gets the static trophy and the haptic only.
    static func celebrates(reduceMotion: Bool) -> Bool { !reduceMotion }

    private func maybeCelebrate() {
        guard !celebrated, model.board?.enabled == true, model.board?.myRank == 1 else { return }
        celebrated = true
        Haptics.celebrate()
        guard Self.celebrates(reduceMotion: reduceMotion) else { return }
        withAnimation(Theme.Motion.standard) { showConfetti = true }
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.4) {
            withAnimation(Theme.Motion.standard) { showConfetti = false }
        }
    }

    // MARK: - Formatting

    static func percent(_ rate: Double?) -> String {
        guard let rate else { return "—" }
        return rate.formatted(.percent.precision(.fractionLength(0)))
    }

    static func asOf(_ iso: String) -> String {
        let withFractional = ISO8601DateFormatter()
        withFractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let date = withFractional.date(from: iso) ?? ISO8601DateFormatter().date(from: iso)
        return date.map { $0.formatted(date: .abbreviated, time: .shortened) } ?? iso
    }
}

// MARK: - Podium

/// Splits a board between the podium and the rows below it.
///
/// Rule: the podium shows the first three standings in server order (1st center, 2nd left, 3rd
/// right) and the rows show the rest, so every ranked rep appears exactly once. The server ranks
/// ties 1, 1, 3, so a column can hold a shared rank: it shows its own rep's rank, and its medal and
/// height follow that rank, so tied reps stand on the same step. With fewer than three reps the
/// remaining columns stay empty. Without a podium (accessibility text sizes) every standing is a row.
struct PodiumLayout {
    /// Left, center, right; nil is an empty column. Empty when there is no podium.
    let columns: [LeaderboardStanding?]
    let rows: [LeaderboardStanding]

    init(_ standings: [LeaderboardStanding], showsPodium: Bool) {
        guard showsPodium else {
            columns = []
            rows = standings
            return
        }
        let top = Array(standings.prefix(3))
        columns = [1, 0, 2].map { top.indices.contains($0) ? top[$0] : nil }
        rows = Array(standings.dropFirst(3))
    }
}

/// Top-three medal podium — gold center (tallest), silver left, bronze right; tied reps share a
/// medal and height (`PodiumLayout`). The competitive centerpiece; each column carries
/// `standing.<rank>` so it's the primary rank surface.
private struct Podium: View {
    let columns: [LeaderboardStanding?]
    /// The whole board, to tell a shared rank from a lone one.
    let board: [LeaderboardStanding]
    let category: EventStatsView.Category
    let meId: UUID?

    var body: some View {
        HStack(alignment: .bottom, spacing: Theme.Spacing.sm) {
            ForEach(columns.indices, id: \.self) { column(columns[$0]) }
        }
        .frame(maxWidth: .infinity)
    }

    @ViewBuilder
    private func column(_ standing: LeaderboardStanding?) -> some View {
        if let s = standing {
            let rank = s.rank
            let tied = StatsCopy.isTied(s, in: board)
            VStack(spacing: Theme.Spacing.xs) {
                Avatar(name: s.displayName, medal: medal(rank), isMe: s.userId == meId)
                Text(s.displayName + (s.userId == meId ? " (you)" : ""))
                    .font(Theme.Typography.caption.weight(.semibold))
                    .lineLimit(1).minimumScaleFactor(0.7)
                Text(category.measure(s))
                    .font(Theme.Typography.heading.monospacedDigit())
                    .foregroundStyle(Theme.Palette.accent)
                RoundedRectangle(cornerRadius: Theme.Radius.sm, style: .continuous)
                    .fill(medal(rank).opacity(0.22))
                    .frame(height: height(rank))
                    .overlay {
                        VStack(spacing: 0) {
                            Text("#\(rank)").font(Theme.Typography.title).foregroundStyle(medal(rank))
                            if tied {
                                Text("Tie").font(Theme.Typography.caption.weight(.semibold)).foregroundStyle(.secondary)
                            }
                        }
                    }
            }
            .frame(maxWidth: .infinity)
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("standing.\(rank)")
            .accessibilityLabel("\(tied ? "Tied for rank" : "Rank") \(rank), \(s.displayName)\(s.userId == meId ? " (you)" : ""), "
                                + category.spokenMeasure(s))
        } else {
            Color.clear.frame(maxWidth: .infinity)
        }
    }

    private func height(_ rank: Int) -> CGFloat {
        switch rank {
        case 1: 108
        case 2: 84
        default: 68
        }
    }

    private func medal(_ rank: Int) -> Color {
        switch rank {
        case 1: Theme.Palette.gold
        case 2: Theme.Palette.silver
        default: Theme.Palette.bronze
        }
    }
}

/// A circular initials avatar ringed in the rep's medal color; a small badge marks "you".
private struct Avatar: View {
    let name: String
    let medal: Color
    let isMe: Bool

    var body: some View {
        ZStack {
            Circle().fill(medal.opacity(0.18))
            Circle().stroke(medal, lineWidth: 2.5)
            Text(initials).font(.headline).foregroundStyle(.primary)
        }
        .frame(width: 56, height: 56)
        .overlay(alignment: .bottomTrailing) {
            if isMe {
                Image(systemName: "person.fill.checkmark")
                    .font(.caption2).foregroundStyle(Theme.Palette.accent)
                    .padding(3).background(Theme.Palette.surface, in: Circle())
            }
        }
    }

    private var initials: String {
        let parts = name.split(separator: " ").prefix(2)
        let letters = parts.compactMap { $0.first }.map(String.init).joined()
        return letters.isEmpty ? "?" : letters.uppercased()
    }
}

/// One below-the-podium leaderboard row: rank, name, supporting detail, and the category's measure.
/// Internal, not private, so unit tests can check the caption.
struct StandingRow: View {
    let standing: LeaderboardStanding
    let category: EventStatsView.Category
    let isMe: Bool
    var tied = false
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        standingLayout {
            VStack(alignment: .leading, spacing: 0) {
                Text("#\(standing.rank)")
                    .font(Theme.Typography.heading.monospacedDigit())
                if tied { Text("Tie").font(Theme.Typography.caption) }
            }
            .foregroundStyle(.secondary)
            .frame(minWidth: 36, alignment: .leading)
            VStack(alignment: .leading, spacing: 2) {
                Text(standing.displayName + (isMe ? " (you)" : ""))
                    .font(Theme.Typography.heading).lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 1)
                Text(metric).font(Theme.Typography.caption).foregroundStyle(.secondary)
            }
            Spacer(minLength: Theme.Spacing.sm)
            Text(category.measure(standing))
                .font(Theme.Typography.title.monospacedDigit())
                .foregroundStyle(Theme.Palette.accent)
        }
        .padding(.vertical, Theme.Spacing.xs)
        .padding(.horizontal, Theme.Spacing.sm)
        .background(
            isMe ? Theme.Palette.accentSoft : Color.clear,
            in: RoundedRectangle(cornerRadius: Theme.Radius.sm, style: .continuous)
        )
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("standing.\(standing.rank)")
        .accessibilityLabel("\(tied ? "Tied for rank" : "Rank") \(standing.rank), \(standing.displayName)\(isMe ? " (you)" : ""), "
                            + "\(category.spokenMeasure(standing)), \(metric)")
    }

    var metric: String {
        switch category {
        case .mostLeads: StatsCopy.scoreDetail(standing)
        case .bestNotes: standing.totalLeads == 1
            ? "\(standing.leadsWithNotes) of 1 lead has notes"
            : "\(standing.leadsWithNotes) of \(standing.totalLeads) leads have notes"
        case .mostHot: standing.totalLeads == 1
            ? "\(standing.hotLeads) of 1 lead is hot"
            : "\(standing.hotLeads) of \(standing.totalLeads) leads are hot"
        }
    }

    private var standingLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(spacing: Theme.Spacing.md))
    }
}

// MARK: - Confetti

/// A lightweight, self-dismissing confetti burst for the #1 moment. Deliberately modest (no physics
/// engine): ~24 colored shards fall + spin once. Cosmetic and accessibility-hidden.
private struct ConfettiView: View {
    @State private var fall = false
    private let colors: [Color] = [
        Theme.Palette.accent, Theme.Palette.gold, Theme.Palette.hot, Theme.Palette.info, Theme.Palette.success,
    ]

    var body: some View {
        GeometryReader { geo in
            ZStack {
                ForEach(0..<24, id: \.self) { i in
                    let x = (CGFloat((i * 53) % 100) / 100) * geo.size.width
                    let delay = Double(i % 6) * 0.06
                    RoundedRectangle(cornerRadius: 2)
                        .fill(colors[i % colors.count])
                        .frame(width: 7, height: 12)
                        .position(x: x, y: fall ? geo.size.height + 40 : -40)
                        .rotationEffect(.degrees(fall ? Double((i * 47) % 360) : 0))
                        .opacity(fall ? 0.0 : 1.0)
                        .animation(.easeIn(duration: 1.9).delay(delay), value: fall)
                }
            }
        }
        .onAppear { fall = true }
        .accessibilityHidden(true)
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
        /// A refresh failed while numbers were on screen; they stay, with a note.
        var refreshFailed = false
        /// When a load last succeeded, and whether a refresh behind the numbers is running.
        var lastLoaded: Date?
        var isRefreshing = false
        /// The loop, the after-sync read, pull to refresh, and Retry can overlap. Only the newest
        /// load's answer is applied, so an older one landing late cannot undo it.
        private var generation = 0

        /// Only the very first load (no numbers and no error yet) shows the spinner. A refresh keeps
        /// what is on screen, the numbers or the error, until an answer lands, so a 12 s loop
        /// during an outage does not flash the spinner over the error (no flicker).
        func load(eventID: UUID, api: any ScanmeAPI) async {
            generation += 1
            let mine = generation
            let showing = stats != nil && personal != nil && board != nil
            if !showing, errorMessage == nil {
                isLoading = true
            } else {
                isRefreshing = true
            }
            defer {
                if mine == generation { isLoading = false; isRefreshing = false }
            }
            do {
                async let s = api.eventStats(eventId: eventID)
                async let p = api.myStats(eventId: eventID)
                async let b = api.leaderboard(eventId: eventID)
                let answer = try await (s, p, b)
                guard mine == generation else { return }  // a newer load owns the screen
                (stats, personal, board) = answer
                errorMessage = nil
                refreshFailed = false
                lastLoaded = .now
            } catch {
                guard !Task.isCancelled, !(error is CancellationError) else { return }  // the screen went away
                guard mine == generation else { return }  // a newer load owns the screen
                if showing {
                    refreshFailed = true
                } else {
                    errorMessage = (error as? APIError)?.message ?? error.localizedDescription
                }
            }
        }
    }
}
