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
}
