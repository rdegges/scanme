import Foundation
import ObjectiveC
import XCTest

/// The test bundle's principal class (`NSPrincipalClass` in ios/project.yml). XCTest makes one
/// instance when it loads the bundle, before the first test, so every tap goes through the guard.
@objc(ScanmeUITestsPrincipal)
final class ScanmeUITestsPrincipal: NSObject {
    override init() {
        super.init()
        MainActor.assumeIsolated { DroppedTapGuard.installFromEnvironment() }
    }
}

/// Taps once more when the simulator dropped a tap before the app could see it, and only then.
///
/// On hosted runners, backboardd (the simulator's touch router) sometimes splits one synthesized
/// tap. XCTest makes a new virtual touch screen for each tap. When the tap's first event reaches
/// backboardd before it has registered that touch screen, it keeps two states for it: the touch
/// down goes to one, and the rest of the tap goes to the other, which drops each event with
/// "didn't see a previous touch down or range-in event for pathIndex:2; skipping event". The app
/// sees a touch that starts and is then cancelled, so nothing happens, while XCTest reports the
/// tap as done. In run 51945188923 a Back tap was lost that way: 1 of the 389 taps in shard 4's
/// simulator log.
///
/// CI streams those backboardd messages into a file (ios.yml, "Run XCUITests") and names it in
/// `SCANME_DROPPED_TAP_LOG`. After each `tap()`, the guard reads the new lines. If one is from
/// during this tap, it taps once more and records that. Why this cannot hide an app bug: only
/// backboardd writes that message, when it throws away the rest of a touch that the app never
/// receives. A slow, hung, or wrong app does not cause it, so a tap on such an app is not
/// repeated. The guard taps again at most once per tap, and the test still checks the result.
/// If a control acted on the touch down alone, the repeat would act a second time, and the test
/// would fail. So a repeat cannot make a broken control pass. It covers `tap()` on
/// elements and coordinates only, not double taps, presses, or swipes.
/// Without the variable (local runs), the guard is not installed and taps are unchanged.
@MainActor
enum DroppedTapGuard {
    /// The backboardd messages, one JSON object per line, from `log stream --style ndjson`. While
    /// it is nil, a tap is XCTest's own tap only.
    static var log: DroppedTapLog?
    private static var depth = 0
    private static var installed = false

    static func installFromEnvironment() {
        guard let path = ProcessInfo.processInfo.environment["SCANME_DROPPED_TAP_LOG"], !path.isEmpty else { return }
        guard FileManager.default.isReadableFile(atPath: path) else {
            print("Dropped-tap guard: cannot read \(path), so dropped taps are not tapped again")
            return
        }
        install(DroppedTapLog(path: path))
        print("Dropped-tap guard: on, reading \(path)")
    }

    /// Reads drops from `newLog` from now on. The first call routes every tap through the guard.
    static func install(_ newLog: DroppedTapLog?) {
        log = newLog
        guard !installed else { return }
        installed = true
        swap(XCUIElement.self, NSSelectorFromString("tap"), #selector(XCUIElement.scanme_guardedTap))
        swap(XCUICoordinate.self, NSSelectorFromString("tap"), #selector(XCUICoordinate.scanme_guardedTap))
    }

    private static func swap(_ cls: AnyClass, _ original: Selector, _ guarded: Selector) {
        guard let a = class_getInstanceMethod(cls, original), let b = class_getInstanceMethod(cls, guarded) else {
            print("Dropped-tap guard: \(cls).\(original) not found, so its taps are not guarded")
            return
        }
        method_exchangeImplementations(a, b)
    }

    /// Runs `tap` and runs it once more if backboardd dropped events during it. `what` names the
    /// target in the test's activity log.
    static func tap(_ what: @autoclosure () -> String, _ tap: () -> Void) {
        // A tap inside a guarded tap (if XCTest builds one tap from another) is not checked twice.
        guard let log, depth == 0 else { return tap() }
        depth += 1
        defer { depth -= 1 }
        _ = log.dropTimes()  // Messages from before this tap belong to an earlier event.
        let started = Date()
        tap()
        let drops = log.dropTimes().filter { $0 >= started }
        guard let first = drops.first else { return }
        let note = "backboardd dropped \(drops.count) events of the tap on \(what()) at \(first); tapping once more"
        log.record(note)
        XCTContext.runActivity(named: "Dropped-tap guard: \(note)") { _ in tap() }
    }
}

/// Reads the lines that `log stream --style ndjson` appends to `path`, from where the last read
/// stopped.
@MainActor
final class DroppedTapLog {
    /// The form of `log stream --style ndjson` timestamps, such as "2026-12-26 12:41:25.987654+0000".
    nonisolated static let timestampFormat = "yyyy-MM-dd HH:mm:ss.SSSSSSZ"
    let path: String
    private var offset: UInt64 = 0
    private var partial = Data()
    private let formatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = DroppedTapLog.timestampFormat
        return f
    }()

    init(path: String) {
        self.path = path
    }

    /// The times of the messages written since the last call. Lines that are not log entries,
    /// such as the "Filtering the log data" header, are skipped.
    func dropTimes() -> [Date] {
        guard let file = FileHandle(forReadingAtPath: path) else { return [] }
        defer { try? file.close() }
        guard (try? file.seek(toOffset: offset)) != nil, let data = try? file.readToEnd() else { return [] }
        offset += UInt64(data.count)
        partial.append(data)
        var times: [Date] = []
        while let end = partial.firstIndex(of: UInt8(ascii: "\n")) {
            let line = partial[partial.startIndex..<end]
            partial.removeSubrange(partial.startIndex...end)
            guard let entry = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any],
                  let stamp = entry["timestamp"] as? String,
                  let time = formatter.date(from: stamp) else { continue }
            times.append(time)
        }
        return times
    }

    /// Appends `note` to `<path>.retaps`, which the CI log summary counts.
    func record(_ note: String) {
        print("Dropped-tap guard: \(note)")
        let url = URL(fileURLWithPath: path + ".retaps")
        let line = Data((note + "\n").utf8)
        if let file = try? FileHandle(forWritingTo: url) {
            defer { try? file.close() }
            _ = try? file.seekToEnd()
            try? file.write(contentsOf: line)
        } else {
            try? line.write(to: url)
        }
    }
}

@MainActor
extension XCUIElement {
    /// After the swap in `DroppedTapGuard`, this runs for every `tap()`, and calling it here runs
    /// XCTest's own tap.
    @objc func scanme_guardedTap() {
        DroppedTapGuard.tap(String(describing: self)) { self.scanme_guardedTap() }
    }
}

@MainActor
extension XCUICoordinate {
    @objc func scanme_guardedTap() {
        DroppedTapGuard.tap("a point (\(screenPoint.x), \(screenPoint.y))") { self.scanme_guardedTap() }
    }
}
