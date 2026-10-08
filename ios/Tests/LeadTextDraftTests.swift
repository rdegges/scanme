import ScanmeKit
import XCTest
@testable import Scanme

/// The lead screen can open before extraction lands (rdegges/scanme#136). Save must write only
/// what the rep changed there, and extracted values that arrive later fill only untouched fields.
@MainActor
final class LeadTextDraftTests: XCTestCase {
    private let blankRecord: [LeadField: String?] = [
        .firstName: nil, .lastName: nil, .company: nil, .jobTitle: nil,
        .email: nil, .phoneRaw: nil, .country: nil, .notes: nil,
    ]
    private let extracted: [LeadField: String?] = [
        .firstName: "Ada", .lastName: "Lovelace", .company: "Analytical Engines", .jobTitle: nil,
        .email: "ada@analyticalengines.example", .phoneRaw: nil, .country: "United Kingdom", .notes: nil,
    ]

    func testUntouchedBlankFieldsAreNotWrittenOnSave() {
        var draft = LeadTextDraft(record: blankRecord)
        XCTAssertTrue(draft.edits.isEmpty, "an untouched form writes nothing")
        draft[.notes] = "Wants a demo"
        XCTAssertEqual(draft.edits, [.notes: "Wants a demo"], "only the edited field is written")
    }

    func testRepClearedFieldIsWrittenAsNil() {
        var draft = LeadTextDraft(record: extracted)
        draft[.company] = ""
        draft[.email] = "   "
        let edits = draft.edits
        XCTAssertEqual(edits.count, 2)
        XCTAssertEqual(edits[.company], .some(nil), "a cleared field is sent as an explicit null")
        XCTAssertEqual(edits[.email], .some(nil), "a field cleared to whitespace is a clear too")
    }

    func testValuesArrivingAfterOpenFillOnlyUntouchedFields() {
        var draft = LeadTextDraft(record: blankRecord)
        draft[.jobTitle] = "Countess"
        draft.absorb(record: extracted)
        XCTAssertEqual(draft[.firstName], "Ada")
        XCTAssertEqual(draft[.lastName], "Lovelace")
        XCTAssertEqual(draft[.company], "Analytical Engines")
        XCTAssertEqual(draft[.email], "ada@analyticalengines.example")
        XCTAssertEqual(draft[.jobTitle], "Countess", "the rep's own value stays")
        XCTAssertEqual(draft.edits, [.jobTitle: "Countess"], "absorbed values are not edits, so Save leaves them alone")
    }

    func testRepEditedFieldIsNotOverwrittenByALateExtraction() {
        var draft = LeadTextDraft(record: blankRecord)
        draft[.firstName] = "Augusta"
        draft[.company] = "x"
        draft[.company] = ""  // typed, then cleared back to how it opened: untouched again
        draft.absorb(record: extracted)
        XCTAssertEqual(draft[.firstName], "Augusta", "rep edits win over a late extraction")
        XCTAssertEqual(draft[.company], "Analytical Engines")
        XCTAssertEqual(draft.edits, [.firstName: "Augusta"])

        // A field the rep cleared after extraction landed stays cleared through a later refresh.
        draft[.email] = ""
        draft.absorb(record: extracted)
        XCTAssertEqual(draft[.email], "")
        XCTAssertEqual(draft.edits[.email], .some(nil))
    }

    func testClearingAFieldEditedBeforeExtractionLandedIsStillAClear() {
        var draft = LeadTextDraft(record: blankRecord)
        draft[.company] = "Northwind"
        draft.absorb(record: extracted)  // lands while the rep has their own company typed in
        XCTAssertEqual(draft[.company], "Northwind")
        draft[.company] = ""
        XCTAssertEqual(draft.edits[.company], .some(nil), "the record now has a company, so an empty field clears it")
        draft.absorb(record: extracted)
        XCTAssertEqual(draft[.company], "", "a later refresh does not refill a field the rep cleared")
    }

    // MARK: - Tester additions (PR #20)

    func testTypingAFieldBackToTheExtractedValueIsNotAnEdit() {
        var draft = LeadTextDraft(record: blankRecord)
        draft.absorb(record: extracted)
        draft[.firstName] = "Augusta"
        draft[.firstName] = "Ada"  // typed back to what extraction filled in
        XCTAssertFalse(draft.isEdited(.firstName))
        XCTAssertTrue(draft.edits.isEmpty, "a field typed back to the record's value writes nothing")

        // The rep typed exactly what extraction later finds: nothing left to write.
        var early = LeadTextDraft(record: blankRecord)
        early[.company] = "Analytical Engines"
        early.absorb(record: extracted)
        XCTAssertEqual(early[.company], "Analytical Engines")
        XCTAssertTrue(early.edits.isEmpty)
    }

    func testSaveTrimsTheRepsTextAndWhitespaceOnABlankFieldWritesNil() {
        var draft = LeadTextDraft(record: blankRecord)
        draft[.firstName] = "  Zoë  "
        draft[.jobTitle] = "   "
        let edits = draft.edits
        XCTAssertEqual(edits[.firstName], .some("Zoë"), "Save writes the trimmed text")
        XCTAssertEqual(edits[.jobTitle], .some(nil), "whitespace on a blank field is a nil write, which Save skips")
        XCTAssertEqual(edits.count, 2)
    }

    func testUntouchedFieldsFollowEveryLaterRecordChangeIncludingAClear() {
        var draft = LeadTextDraft(record: extracted)
        var teammate = extracted
        teammate[.company] = "Difference Engines"
        teammate[.country] = .some(nil)  // a teammate cleared the country on the server
        draft.absorb(record: teammate)
        XCTAssertEqual(draft[.company], "Difference Engines", "an untouched field shows the record's newest value")
        XCTAssertEqual(draft[.country], "", "an untouched field follows a clear too")
        XCTAssertTrue(draft.edits.isEmpty, "following the record is never an edit, so Save cannot write back stale text")
    }

    func testAbsorbingTheSameRecordTwiceChangesNothing() {
        var once = LeadTextDraft(record: blankRecord)
        once[.notes] = "Wants a demo"
        once[.email] = ""
        once.absorb(record: extracted)
        var twice = once
        twice.absorb(record: extracted)
        for field in blankRecord.keys {
            XCTAssertEqual(twice[field], once[field], "\(field)")
            XCTAssertEqual(twice.isEdited(field), once.isEdited(field), "\(field)")
        }
        XCTAssertEqual(twice.edits, once.edits)
    }

    func testAFieldTheRecordNeverHadReadsEmptyAndIsNotAnEdit() {
        let draft = LeadTextDraft(record: [:])
        XCTAssertEqual(draft[.company], "")
        XCTAssertFalse(draft.isEdited(.company))
        XCTAssertTrue(draft.edits.isEmpty)
    }

    func testUnicodeTextRoundTripsThroughAbsorbAndSave() {
        var draft = LeadTextDraft(record: blankRecord)
        draft[.lastName] = "Ångström-李 👩🏽‍💻"
        draft.absorb(record: [.lastName: "Ångström-李 👩🏽‍💻", .company: "Société Générale"])
        XCTAssertFalse(draft.isEdited(.lastName), "the same grapheme sequence from the record is not an edit")
        XCTAssertEqual(draft[.company], "Société Générale")
        draft[.company] = "Société Générale "
        XCTAssertEqual(draft.edits, [.company: "Société Générale"])
    }

    /// Random interleavings of rep typing and records arriving (seeded, so a failure replays).
    /// Invariants: an untouched field always shows the latest record value; an edited field keeps
    /// the rep's text through any absorb; Save writes exactly the edited fields, trimmed.
    func testRandomTypingAndArrivalsKeepRepEditsAndTrackTheRecord() {
        let fields: [LeadField] = [.firstName, .lastName, .company, .jobTitle, .email, .phoneRaw, .country, .notes]
        let pool: [String?] = [nil, "", " ", "Ada", "Ada ", "Zoë", "李", "x"]
        for seed in UInt64(1)...200 {
            var rng = SplitMix64(seed: seed)
            var latest: [LeadField: String] = Dictionary(uniqueKeysWithValues: fields.map { ($0, "") })
            var draft = LeadTextDraft(record: blankRecord)
            for step in 0..<40 {
                let context = "seed \(seed) step \(step)"
                if rng.next() % 3 == 0 {
                    var record: [LeadField: String?] = [:]
                    for field in fields { record[field] = pool[Int(rng.next() % UInt64(pool.count))] }
                    let before = Dictionary(uniqueKeysWithValues: fields.map { ($0, (draft[$0], draft.isEdited($0))) })
                    draft.absorb(record: record)
                    for field in fields {
                        let value = (record[field] ?? nil) ?? ""
                        latest[field] = value
                        let (text, edited) = before[field]!
                        XCTAssertEqual(draft[field], edited ? text : value, "\(context) \(field)")
                    }
                } else {
                    let field = fields[Int(rng.next() % UInt64(fields.count))]
                    draft[field] = pool[Int(rng.next() % UInt64(pool.count))] ?? ""
                }
                for field in fields {
                    XCTAssertEqual(draft.isEdited(field), draft[field] != latest[field], "\(context) \(field)")
                }
                let want = Dictionary(uniqueKeysWithValues: fields.filter { draft[$0] != latest[$0] }.map { field in
                    let trimmed = draft[field].trimmingCharacters(in: .whitespaces)
                    return (field, trimmed.isEmpty ? String?.none : trimmed)
                })
                XCTAssertEqual(draft.edits, want, context)
            }
        }
    }
}

/// A small seeded generator so the randomized test replays exactly.
private struct SplitMix64 {
    private var state: UInt64
    init(seed: UInt64) { state = seed }
    mutating func next() -> UInt64 {
        state &+= 0x9E37_79B9_7F4A_7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
        z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
        return z ^ (z >> 31)
    }
}
