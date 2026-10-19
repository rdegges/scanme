import UIKit
import XCTest
@testable import Scanme

/// The "How scanme works" tour outside UI tests: UI tests always force it on or off with
/// `UITEST_TOUR`, so the first-run rule (show until seen) and the card data are only checked here.
@MainActor
final class HowItWorksTourTests: XCTestCase {
    func testFirstRunShowsTheTourUntilItHasBeenSeen() {
        XCTAssertTrue(HowItWorksTour.shouldShow(isUITest: false, seen: false), "A first sign-in shows the tour.")
        XCTAssertFalse(HowItWorksTour.shouldShow(isUITest: false, seen: true), "A seen tour never comes back on its own.")
    }

    /// The pager tags each card with its id and prints "Step id+1 of count", so the ids must run
    /// 0, 1, 2, … with no gap or repeat, or Next would land on a missing page.
    func testCardsAreNumberedInOrder() {
        let steps = HowItWorksView.steps
        XCTAssertEqual(steps.map(\.id), Array(0..<steps.count))
        XCTAssertEqual(steps.count, 4)
        XCTAssertEqual(Set(steps.map(\.title)).count, steps.count, "Each card has its own title.")
    }

    /// An unknown SF Symbol name renders nothing, with no error, so a typo would silently drop the
    /// card's art or its note icon.
    func testEveryCardIconIsARealSymbol() {
        for step in HowItWorksView.steps {
            XCTAssertNotNil(UIImage(systemName: step.icon), "\(step.title): \(step.icon) is not an SF Symbol")
            XCTAssertNotNil(UIImage(systemName: step.noteIcon), "\(step.title): \(step.noteIcon) is not an SF Symbol")
        }
    }
}
