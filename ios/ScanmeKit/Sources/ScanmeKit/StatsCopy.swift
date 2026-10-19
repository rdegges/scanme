import Foundation

/// The words and small derivations the Stats screen shows, kept here so the package checks cover
/// them. Every number comes straight from the server's rollup (`server/app/core/stats.py`): "leads"
/// always means the rep's primary leads (`total_leads`, the same count as `/stats/me`), and the
/// score is the server's weighted sum, never recomputed here.
public enum StatsCopy {
    /// "1 lead", "2 leads". English-only, like the rest of the app's copy.
    public static func count(_ n: Int, _ singular: String, _ plural: String? = nil) -> String {
        "\(n) \(n == 1 ? singular : (plural ?? singular + "s"))"
    }

    /// The score as shown: "29 pts".
    public static func points(_ n: Int) -> String { "\(n) pts" }

    /// The score as VoiceOver reads it: "29 points", "1 point".
    public static func spokenPoints(_ n: Int) -> String { count(n, "point") }

    /// True when another rep on the same board shares this rank (the server ranks ties 1, 1, 3).
    public static func isTied(_ standing: LeaderboardStanding, in board: [LeaderboardStanding]) -> Bool {
        board.contains { $0.rank == standing.rank && $0.userId != standing.userId }
    }

    /// The rank to chase: the nearest rank above `rank` that exists on the board. Ties skip ranks,
    /// so a rep at #4 behind two reps tied at #2 chases #2, not a #3 that does not exist.
    public static func rankAbove(_ rank: Int, in board: [LeaderboardStanding]) -> LeaderboardStanding? {
        board.filter { $0.rank < rank }.max { $0.rank < $1.rank }
    }

    /// The hero card's line under "Your rank": how far ahead, or how many points to the next place.
    public static func chaseLine(me: UUID?, board: [LeaderboardStanding]) -> String {
        guard let mine = board.first(where: { $0.userId == me }) else {
            return "Capture leads to join the board."
        }
        if mine.rank == 1 {
            if isTied(mine, in: board) { return "Tied for first. One more point takes the lead." }
            guard let next = board.first(where: { $0.rank > 1 }) else { return "Top of the board. Keep it up!" }
            // The server breaks an equal score by notes, so the lead can be notes alone.
            let gap = mine.score - next.score
            if gap <= 0 { return "Ahead of #\(next.rank) on notes. Keep it up!" }
            return "\(points(gap)) ahead of #\(next.rank). Keep it up!"
        }
        guard let above = rankAbove(mine.rank, in: board) else { return "Keep capturing to climb the board." }
        // The server breaks equal scores by notes, so an equal score still needs one more point.
        let gap = max(0, above.score - mine.score) + 1
        return "\(count(gap, "pt", "pts")) to catch #\(above.rank)."
    }

    /// How the score is earned, in the server's own terms (`_score_expr`): a lead earns its points
    /// once per condition, and "custom" counts leads with at least one answered event question.
    /// Terms with a zero weight are left out.
    public static func pointsRule(_ w: LeaderboardWeights) -> String {
        let terms = [
            (w.scorable, "each lead with an email, or a name and company"),
            (w.notes, "each lead with notes"),
            (w.hot, "each hot lead"),
            (w.custom, "each lead with an answered event question"),
        ].filter { $0.0 > 0 }.map { "\($0.0) for \($0.1)" }
        guard !terms.isEmpty else { return "Points are turned off for this event." }
        return "How points work: " + terms.joined(separator: ", ") + "."
    }

    /// The rows' supporting line on the score board: lead count, then notes, pluralized.
    public static func scoreDetail(_ s: LeaderboardStanding) -> String {
        "\(count(s.totalLeads, "lead")) · \(s.leadsWithNotes) with notes"
    }
}

extension LeadsOverTimeBucket {
    /// True when the buckets cover more than one event-local day, so the chart must say which day
    /// each hour belongs to.
    public static func spansDays(_ buckets: [LeadsOverTimeBucket]) -> Bool {
        Set(buckets.map { $0.hour.prefix(10) }).count > 1
    }

    /// The bucket's event-local day ("Oct 5"), read on a fixed UTC calendar like `hourLabel`.
    public static func dayLabel(_ hour: String) -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        let parse = DateFormatter()
        parse.locale = Locale(identifier: "en_US_POSIX")
        parse.calendar = calendar
        parse.timeZone = calendar.timeZone
        parse.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        guard let date = parse.date(from: hour) else { return String(hour.prefix(10)) }
        let show = DateFormatter()
        show.locale = Locale(identifier: "en_US_POSIX")
        show.calendar = calendar
        show.timeZone = calendar.timeZone
        show.dateFormat = "MMM d"
        return show.string(from: date)
    }

    /// What one bar is called: the hour alone for a one-day chart ("10"), or the day and hour when
    /// the chart spans days ("Oct 5, 10"), so two days' 10:00 bars never read the same.
    public static func barLabel(_ hour: String, multiDay: Bool) -> String {
        multiDay ? "\(dayLabel(hour)), \(hourLabel(hour))" : hourLabel(hour)
    }
}
