import UIKit
import XCTest

@MainActor
final class EventPhotoUITests: XCTestCase {
    private var app: XCUIApplication!
    override func setUp() { continueAfterFailure = false }

    private func create(_ name: String, offline: Bool = false, remotePhoto: Bool = false, largeText: Bool = false) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if offline { app.launchEnvironment["UITEST_OFFLINE"] = "1" }
        if remotePhoto { app.launchEnvironment["UITEST_REMOTE_PHOTOS"] = "1" }
        if largeText {
            app.launchArguments += ["-UIPreferredContentSizeCategoryName", UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue]
        }
        app.launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tap()
        XCTAssertTrue(app.textFields["createEvent.name"].waitForExistence(timeout: .screenTransition))
        if largeText { reveal(app.staticTexts["Single-day event"]) }
        XCTAssertTrue(app.staticTexts["Single-day event"].exists)
        XCTAssertFalse(app.datePickers["createEvent.end"].exists)
        shot("new-event")
        for _ in 0..<10 {
            if app.textFields["createEvent.name"].isHittableNow { break }
            app.swipeDown()
        }
        app.textFields["createEvent.name"].tap()
        app.textFields["createEvent.name"].typeOnceFocused(name)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(name)
    }

    func testEventOptionalDatesAndMetadataPersistAndClear() {
        create("Calendar QA")
        app.buttons["event.edit"].tap()
        XCTAssertTrue(app.switches["editEvent.multiDay"].waitForExistence(timeout: .screenTransition))
        app.switches["editEvent.multiDay"].switches.firstMatch.tap()
        XCTAssertTrue(app.staticTexts["2-day event"].waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(app.datePickers["editEvent.end"].exists)
        shot("event-dates")
        let description = app.textFields["editEvent.description"]
        reveal(description)
        description.tap()
        description.typeOnceFocused("Meet developers at booth 4.")
        app.buttons["editEvent.keyboardDone"].tapWhenHittable()
        let campaign = app.textFields["editEvent.campaignName"]
        reveal(campaign)
        campaign.tap()
        campaign.typeOnceFocused("FY27 Community")
        app.buttons["editEvent.save"].tap()
        XCTAssertTrue(app.buttons["event.edit"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.edit"].tapWhenHittable()
        XCTAssertTrue(app.datePickers["editEvent.end"].waitForExistence(timeout: .screenTransition))
        app.switches["editEvent.multiDay"].switches.firstMatch.tap()
        XCTAssertTrue(app.staticTexts["Single-day event"].exists)
        reveal(description)
        XCTAssertEqual(description.value as? String, "Meet developers at booth 4.")
        reveal(campaign)
        XCTAssertEqual(campaign.value as? String, "FY27 Community")
        shot("event-metadata")
        app.buttons["editEvent.save"].tap()
        app.buttons["event.edit"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Single-day event"].waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(app.datePickers["editEvent.end"].exists)
    }

    func testCapturedOriginalRemainsReviewableAfterSync() { reviewPhoto(offline: false) }
    func testCapturedOriginalCanBeReviewedOffline() { reviewPhoto(offline: true) }
    func testOriginalLoadsFromServerWhenNotOnThisPhone() { reviewPhoto(offline: false, remotePhoto: true) }
    func testDateFormAndPhotoReviewAtLargestTextSize() { reviewPhoto(offline: false, largeText: true) }

    private func reviewPhoto(offline: Bool, remotePhoto: Bool = false, largeText: Bool = false) {
        create(offline ? "Offline Photo QA" : "Photo QA", offline: offline, remotePhoto: remotePhoto, largeText: largeText)
        reveal(app.buttons["event.scan"])
        app.buttons["event.scan"].tap()
        XCTAssertTrue(app.buttons["capture.shutter"].waitForExistence(timeout: .screenTransition))
        app.buttons["capture.shutter"].tap()
        let review = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(review.waitForExistence(timeout: 10))
        review.tap()
        if !offline {
            if largeText { reveal(app.staticTexts["Sync status: Synced"].firstMatch) }
            XCTAssertTrue(app.staticTexts["Sync status: Synced"].firstMatch.waitForExistence(timeout: 10))
        }
        let open = app.buttons["lead.photo.open"]
        reveal(open)
        open.tap()
        XCTAssertTrue(app.buttons["lead.photo.done"].waitForExistence(timeout: .screenTransition))
        shot(offline ? "original-offline" : "original-synced")
        app.buttons["lead.photo.zoomIn"].tap()
        shot("original-zoomed")
        app.buttons["lead.photo.done"].tap()
        XCTAssertTrue(open.waitForExistence(timeout: .screenTransition))
        app.buttons["lead.close"].tapWhenHittable()
        review.tapWhenHittable()
        reveal(open)
        XCTAssertTrue(open.isHittableNow, "reopening a synced lead must not discard the original")
    }

    private func reveal(_ element: XCUIElement) {
        for _ in 0..<10 {
            if element.exists && element.isHittableNow { return }
            app.swipeUp()
        }
        XCTFail("Could not reveal \(element)")
    }
    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
