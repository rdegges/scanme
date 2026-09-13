import ScanmeKit
import SwiftUI
import UIKit
import XCTest
@testable import Scanme

@MainActor
final class ContactActionsTests: XCTestCase {
    // Logical portrait widths spanning SE/mini through Plus, Air and Pro Max. Also exercise
    // narrower Display Zoom and landscape proposals; layout must not depend on model names.
    private let phoneWidths: [CGFloat] = [320, 375, 390, 393, 402, 414, 420, 428, 430, 440]

    func testEmailRecipientIsEncodedWithoutCreatingHeaders() throws {
        for address in ["ada@example.com", "ada+events@example.com", "a?subject=other@example.com",
                        "a#tag@example.com", "a%20b&c@example.com"] {
            let link = try XCTUnwrap(ContactLink.email(" \(address)\n"))
            let parts = try XCTUnwrap(URLComponents(url: link.url, resolvingAgainstBaseURL: false))
            XCTAssertEqual(parts.scheme, "mailto")
            XCTAssertEqual(parts.path, address)
            XCTAssertNil(parts.query)
            XCTAssertNil(parts.fragment)
            XCTAssertEqual(link.copyValue, address)
        }
    }

    func testInvalidContactsDoNotOfferBrokenActions() {
        for address in ["", "no-at-sign", "@example.com", "a@.com", "a@example.",
                        "a\nb@example.com", "a b@example.com", "a,b@example.com"] {
            XCTAssertNil(ContactLink.email(address), address)
        }
        XCTAssertNil(ContactLink.email(nil))
        XCTAssertNil(ContactLink.phone("123"))
        XCTAssertNil(ContactLink.linkedIn("https://linkedin.com.example.com/a"))
        XCTAssertNil(ContactLink.linkedIn("javascript:alert(1)"))
    }

    func testCallAndProfileLinksRetainUsefulCopyFallbacks() throws {
        let call = try XCTUnwrap(ContactLink.phone(" +1 (415) 555-0100 "))
        XCTAssertEqual(call.url.absoluteString, "tel:+14155550100")
        XCTAssertEqual(call.copyValue, "+1 (415) 555-0100")
        XCTAssertEqual(call.copyTitle, "Copy number")
        let profile = try XCTUnwrap(ContactLink.linkedIn("https://www.linkedin.com/in/example"))
        XCTAssertEqual(profile.copyValue, profile.url.absoluteString)
        XCTAssertEqual(profile.copyTitle, "Copy link")
    }

    func testDemoContactDetailsSurviveIngestExtractionAndEdits() async throws {
        let api = FakeAPI()
        let event = try await api.createEvent(EventCreate(name: "Contact QA", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"))
        let record = LeadRecord(eventID: event.id, firstName: "Ada", phoneRaw: "+14155550100")
        record.linkedinUrl = "https://www.linkedin.com/in/example"
        record.imageObjectKey = "synthetic/badge.jpg"
        let created = try await api.ingestLead(eventId: event.id, lead: record.toLeadCreate())
        XCTAssertEqual(created.phoneRaw, record.phoneRaw)
        XCTAssertEqual(created.linkedinUrl, record.linkedinUrl)
        let extracted = try await api.lead(created.id)
        XCTAssertEqual(extracted.phoneRaw, record.phoneRaw)
        XCTAssertEqual(extracted.linkedinUrl, record.linkedinUrl)
        var edit = LeadPatch()
        edit.phoneRaw = .set("+14155550101")
        edit.linkedinUrl = .set("https://www.linkedin.com/in/updated-example")
        let updated = try await api.patchLead(created.id, edit)
        XCTAssertEqual(updated.phoneRaw, "+14155550101")
        XCTAssertEqual(updated.linkedinUrl, "https://www.linkedin.com/in/updated-example")
        var hot = LeadPatch()
        hot.hotFlag = .set(true)
        let flagged = try await api.patchLead(created.id, hot)
        XCTAssertEqual(flagged.phoneRaw, updated.phoneRaw)
        XCTAssertEqual(flagged.linkedinUrl, updated.linkedinUrl)
        edit.phoneRaw = .set(nil)
        edit.linkedinUrl = .set(nil)
        _ = try await api.patchLead(created.id, edit)
        let cleared = try await api.lead(created.id)
        XCTAssertNil(cleared.phoneRaw)
        XCTAssertNil(cleared.linkedinUrl)
    }

    func testColumnChoiceUsesContentAndNeverCreatesAThirdColumn() {
        let layout = ContactActionsLayout()
        for width in stride(from: CGFloat(200), through: 1000, by: 1) {
            XCTAssertEqual(layout.columnCount(width: width, idealWidths: [100]), 1)
            for count in 2...4 {
                XCTAssertEqual(layout.columnCount(width: width, idealWidths: Array(repeating: 120, count: count)),
                               width >= 252 ? 2 : 1)
            }
            XCTAssertEqual(ContactActionsLayout(singleColumn: true)
                .columnCount(width: width, idealWidths: [100, 120]), 1)
        }
        XCTAssertEqual(layout.columnCount(width: 400, idealWidths: [100, 210]), 1,
                       "a longer label must stack instead of being compressed")
    }

    func testActualEmailButtonsUseOneRowAcrossStandardPhoneWidths() {
        let host = UIHostingController(rootView: actions().environment(\.dynamicTypeSize, .large))
        let reference = host.sizeThatFits(in: CGSize(width: 600, height: 2000))
        XCTAssertGreaterThanOrEqual(reference.height, 44)
        for phoneWidth in phoneWidths {
            let width = phoneWidth - 72 // form margins + contact-card padding
            let size = host.sizeThatFits(in: CGSize(width: width, height: 2000))
            XCTAssertLessThanOrEqual(size.width, width + 1, "\(phoneWidth)pt phone")
            // Display Zoom's 320pt width may legitimately need a vertical stack.
            if phoneWidth >= 375 {
                XCTAssertEqual(size.height, reference.height, accuracy: 1, "\(phoneWidth)pt phone")
            }
        }
    }

    func testActualFourActionsUseTwoRowsAndScaleWithoutOverflow() {
        for textSize in [DynamicTypeSize.small, .large, .xxxLarge, .accessibility1, .accessibility5] {
            let host = UIHostingController(rootView: actions(all: true).environment(\.dynamicTypeSize, textSize))
            for phoneWidth in phoneWidths + [667, 956] {
                let width = phoneWidth - 72
                let size = host.sizeThatFits(in: CGSize(width: width, height: 4000))
                XCTAssertTrue(size.height.isFinite && size.height >= 88, "\(phoneWidth), \(textSize)")
                XCTAssertLessThanOrEqual(size.width, width + 1, "\(phoneWidth), \(textSize)")
            }
        }
        let pair = UIHostingController(rootView: actions().environment(\.dynamicTypeSize, .large))
        let four = UIHostingController(rootView: actions(all: true).environment(\.dynamicTypeSize, .large))
        let oneRow = pair.sizeThatFits(in: CGSize(width: 368, height: 2000)).height
        XCTAssertEqual(four.sizeThatFits(in: CGSize(width: 368, height: 2000)).height,
                       oneRow * 2 + Theme.Spacing.sm, accuracy: 1)
    }

    private func actions(all: Bool = false) -> LeadContactActions {
        LeadContactActions(email: "ada@example.com", phone: all ? "+1 415 555 0100" : nil,
                           linkedIn: all ? "https://www.linkedin.com/in/example" : nil)
    }
}
