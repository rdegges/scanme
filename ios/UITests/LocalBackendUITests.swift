import Foundation
import XCTest

/// Opt-in local integration coverage: the actual API, Keychain, disk, upload and worker.
/// Only the camera and extraction provider are substituted. Never point this at shared data.
@MainActor
final class LocalBackendUITests: XCTestCase {
    private var app: XCUIApplication!
    private var baseURL: URL!
    private var token: String?

    func testCapturePersistenceSharedEditsPhotoExportAndSignOut() async throws {
        let config = ProcessInfo.processInfo.environment
        guard config["SCANME_LOCAL_E2E_CONFIRM"] == "synthetic-data-only",
              let rawURL = config["SCANME_LOCAL_E2E_URL"],
              let email = config["SCANME_LOCAL_E2E_EMAIL"] else {
            throw XCTSkip("Set SCANME_LOCAL_E2E_* for a disposable local stack and simulator.")
        }
        continueAfterFailure = false
        baseURL = try XCTUnwrap(URL(string: rawURL))
        XCTAssertTrue(["localhost", "127.0.0.1", "::1"].contains(baseURL.host ?? ""),
                      "This test is restricted to a local, disposable backend")
        XCTAssertTrue(["http", "https"].contains(baseURL.scheme ?? ""))
        XCTAssertNil(baseURL.user)
        XCTAssertNil(baseURL.password)
        let auth = try await object("/v1/auth/config")
        XCTAssertEqual(auth["dev_bypass"] as? Bool, true)
        let session = try await object("/v1/auth/dev", method: "POST", body: ["email": email])
        token = try XCTUnwrap(session["access_token"] as? String)
        let me = try await object("/v1/me")
        XCTAssertEqual(me["role"] as? String, "owner", "Use the local stack's synthetic owner")

        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "0" // Explicitly do not inject FakeAPI or a seeded session.
        app.launch()
        if app.buttons["events.accountMenu"].waitForExistence(timeout: 3) { signOut() }
        XCTAssertTrue(app.buttons["signin.settings"].waitForExistence(timeout: 30))
        app.buttons["signin.settings"].tap()
        let server = app.textFields["settings.serverURL"]
        XCTAssertTrue(server.waitForExistence(timeout: 5))
        if app.buttons["settings.serverURL.clear"].exists { app.buttons["settings.serverURL.clear"].tap() }
        server.tap()
        server.typeOnceFocused(rawURL)
        app.buttons["Save server URL"].tap()
        app.buttons["Done"].tap()
        signIn(email)

        let suffix = String(UUID().uuidString.prefix(8)).lowercased()
        let title = "Native Local QA " + suffix
        let contactEmail = "native-\(suffix)@example.com"
        let create = app.buttons["events.create"].exists
            ? app.buttons["events.create"] : app.buttons["events.empty.create"]
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused(title)
        app.buttons["createEvent.keyboardDone"].tapWhenHittable()
        app.buttons["createEvent.submit"].tap()
        openEvent(title)
        let events = try JSONSerialization.jsonObject(with: await request("/v1/events")) as? [[String: Any]]
        let event = try XCTUnwrap(events?.first { $0["name"] as? String == title })
        let eventID = try XCTUnwrap(event["id"] as? String)

        // Seed docs/samples_qr_badge.png into a fresh simulator (ahead of its built-in sample photos).
        // Exercise the real system picker and on-device QR decoding, not a parsed-payload seam.
        app.buttons["event.scan"].tap()
        XCTAssertTrue(app.buttons["capture.library"].waitForExistence(timeout: 10))
        app.buttons["capture.library"].tap()
        let libraryPhoto = app.images.matching(NSPredicate(format: "label BEGINSWITH 'Photo,'")).firstMatch
        XCTAssertTrue(libraryPhoto.waitForExistence(timeout: 10), app.debugDescription)
        shot("local-backend-photo-picker")
        // Photos exposes the visible thumbnail's frame but can report an invalid hit point.
        // Tap its observed center; the server assertions below still require the exact QR data.
        XCTAssertTrue(app.frame.contains(libraryPhoto.frame))
        libraryPhoto.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
        // The picker takes several photos, so it confirms the selection with Add.
        XCTAssertTrue(app.buttons["Add"].waitForExistence(timeout: 5), app.debugDescription)
        app.buttons["Add"].tap()
        let qr = try await waitForLead(eventID) { $0["source_type"] as? String == "qr" }
        XCTAssertEqual(qr["first_name"] as? String, "Grace")
        XCTAssertEqual(qr["last_name"] as? String, "Hopper")
        XCTAssertEqual(qr["company"] as? String, "US Navy")
        XCTAssertEqual(qr["has_capture_image"] as? Bool, false, "QR capture must not upload the badge photo")
        shot("local-backend-qr-imported")
        app.buttons["capture.done"].tap()

        app.buttons["event.capture"].tap()
        for (key, value) in [("firstName", "Native"), ("lastName", "Attendee"),
                             ("company", "Synthetic Team"), ("email", contactEmail)] {
            let field = app.textFields["capture." + key]
            let save = app.buttons["capture.save"]
            for _ in 0..<6 {
                if field.exists, field.isHittable, field.frame.maxY < save.frame.minY - 8 { break }
                // Start inside the form, just above its Save bar and the keyboard. A whole-app
                // swipe starts on the keyboard, and a fixed point can land on the bar. Drag
                // slowly: a fling scrolls the field up under the navigation bar.
                let start = app.coordinate(withNormalizedOffset: .zero)
                    .withOffset(CGVector(dx: app.frame.width * 0.8, dy: save.frame.minY - 24))
                start.press(forDuration: 0.05, thenDragTo: start.withOffset(CGVector(dx: 0, dy: -100)),
                            withVelocity: .slow, thenHoldForDuration: 0.2)
            }
            XCTAssertTrue(field.isHittable, "Capture field must be reachable: \(key)")
            field.tap()
            field.typeOnceFocused(value)
        }
        app.buttons["capture.save"].tap()
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: 10))
        let manual = try await waitForLead(eventID) { $0["email"] as? String == contactEmail }
        let manualID = try XCTUnwrap(manual["id"] as? String)
        XCTAssertEqual(manual["company"] as? String, "Synthetic Team")

        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: 10))
        shutter.tap()
        let photo = try await waitForLead(eventID) {
            $0["email"] as? String == "ada@analyticalengines.example"
                && $0["extraction_state"] as? String == "done"
        }
        let photoID = try XCTUnwrap(photo["id"] as? String)
        XCTAssertEqual(photo["has_capture_image"] as? Bool, true)
        let image = try await request("/v1/leads/\(photoID)/image")
        XCTAssertGreaterThan(image.count, 1_000, "The uploaded original is retrievable from real storage")
        shot("local-backend-photo-processed")
        app.buttons["capture.done"].tap()

        // A new process cannot use the simulator's in-memory token fallback.
        app.terminate()
        app.launch()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 30), "Keychain session survives restart")
        openEvent(title)
        openLeads()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 10))
        app.staticTexts["Native Attendee"].tap()
        let company = visible(app.textFields["lead.company"])
        replace(company, with: "Updated on iPhone")
        app.buttons["lead.save"].tap()
        _ = try await waitForLead(eventID) {
            $0["id"] as? String == manualID && $0["company"] as? String == "Updated on iPhone"
        }

        // An independent HTTP editor changes another field; refreshing must preserve both edits.
        _ = try await object("/v1/leads/\(manualID)", method: "PATCH", body: ["job_title": "Updated on server"])
        pullToRefresh()
        XCTAssertTrue(app.staticTexts["Native Attendee"].waitForExistence(timeout: 10))
        app.staticTexts["Native Attendee"].tap()
        let job = visible(app.textFields["lead.jobTitle"])
        XCTAssertEqual(job.value as? String, "Updated on server")
        XCTAssertEqual(app.textFields["lead.company"].value as? String, "Updated on iPhone")
        shot("local-backend-shared-edits")
        app.navigationBars.buttons.firstMatch.tap()
        app.navigationBars.buttons.firstMatch.tap()

        app.buttons["event.export"].tap()
        XCTAssertTrue(app.staticTexts["export.footer"].waitForExistence(timeout: 5))
        app.buttons["export.prepare"].tap()
        XCTAssertTrue(app.buttons["export.share"].waitForExistence(timeout: 15))
        XCTAssertTrue(app.staticTexts["export.footer"].label.contains("This file holds 3 leads."))
        XCTAssertTrue(app.buttons["export.share"].label.hasSuffix(".csv"))
        let csv = String(decoding: try await request("/v1/events/\(eventID)/export?format=csv"), as: UTF8.self)
        XCTAssertTrue(csv.contains(contactEmail))
        XCTAssertTrue(csv.contains("ada@analyticalengines.example"))
        shot("local-backend-export-ready")
        app.buttons["Done"].tap()
        app.navigationBars.buttons.firstMatch.tap()

        // Sign-out removes local originals. Sign in again to prove remote photo review works.
        signOut()
        app.terminate()
        app.launch()
        XCTAssertTrue(app.buttons["signin.dev"].waitForExistence(timeout: 15), "Sign-out survives restart")
        XCTAssertFalse(app.navigationBars["Events"].exists)
        signIn(email)
        openEvent(title)
        openLeads()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 15))
        app.staticTexts["Ada Lovelace"].tap()
        let original = app.buttons["lead.photo.open"]
        XCTAssertTrue(original.waitForExistence(timeout: 15), "Fetch original after local data was removed")
        original.tap()
        XCTAssertTrue(app.buttons["lead.photo.done"].waitForExistence(timeout: 5))
        app.buttons["lead.photo.zoomIn"].tap()
        shot("local-backend-remote-photo")
        app.buttons["lead.photo.done"].tap()
        app.navigationBars.buttons.firstMatch.tap()
        app.staticTexts["Native Attendee"].tap()
        visible(app.buttons["lead.delete"]).tap()
        app.buttons["lead.delete.confirm"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["Native Attendee"].waitForNonExistence(timeout: 10))
        _ = try await request("/v1/leads/\(manualID)", expected: 404)
        app.navigationBars.buttons.firstMatch.tap()

        // Keep the photo as clearly named QA evidence; archive only the event this run created.
        app.buttons["event.edit"].tap()
        visible(app.buttons["editEvent.archive"]).tap()
        app.buttons["editEvent.archive.confirm"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 10))
        let archived = try await object("/v1/events/\(eventID)")
        XCTAssertEqual(archived["status"] as? String, "archived")
        signOut()
    }

    /// The real worker ends a photo lead as `needs_review` when an event's required question is
    /// unanswered. The phone must parse that state, merge the stub extraction, and show the name
    /// in the capture strip and the lead list (the bug: it showed "New lead" and never merged).
    func testNeedsReviewPhotoShowsTheRealExtractedName() async throws {
        let config = ProcessInfo.processInfo.environment
        guard config["SCANME_LOCAL_E2E_CONFIRM"] == "synthetic-data-only",
              let rawURL = config["SCANME_LOCAL_E2E_URL"],
              let email = config["SCANME_LOCAL_E2E_EMAIL"] else {
            throw XCTSkip("Set SCANME_LOCAL_E2E_* for a disposable local stack and simulator.")
        }
        continueAfterFailure = false
        baseURL = try XCTUnwrap(URL(string: rawURL))
        XCTAssertTrue(["localhost", "127.0.0.1", "::1"].contains(baseURL.host ?? ""),
                      "This test is restricted to a local, disposable backend")
        let session = try await object("/v1/auth/dev", method: "POST", body: ["email": email])
        token = try XCTUnwrap(session["access_token"] as? String)

        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "0"
        app.launch()
        if app.buttons["events.accountMenu"].waitForExistence(timeout: 3) { signOut() }
        XCTAssertTrue(app.buttons["signin.settings"].waitForExistence(timeout: 30))
        app.buttons["signin.settings"].tap()
        let server = app.textFields["settings.serverURL"]
        XCTAssertTrue(server.waitForExistence(timeout: 5))
        if app.buttons["settings.serverURL.clear"].exists { app.buttons["settings.serverURL.clear"].tap() }
        server.tap()
        server.typeOnceFocused(rawURL)
        app.buttons["Save server URL"].tap()
        app.buttons["Done"].tap()
        signIn(email)

        let title = "Native Review QA " + String(UUID().uuidString.prefix(8)).lowercased()
        let createdData = try await request("/v1/events", method: "POST",
                                            body: ["name": title, "timezone": "UTC", "starts_at": "2026-09-07"],
                                            expected: 201)
        let created = try XCTUnwrap(JSONSerialization.jsonObject(with: createdData) as? [String: Any])
        let eventID = try XCTUnwrap(created["id"] as? String)
        _ = try await request("/v1/events/\(eventID)/custom-fields", method: "POST",
                              body: ["key": "budget", "label": "Budget", "field_type": "text", "required": true],
                              expected: 201)
        app.terminate()
        app.launch()
        openEvent(title)

        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: 10))
        await fulfillment(of: [expectation(for: NSPredicate(format: "isHittable == true"), evaluatedWith: shutter)], timeout: 10)
        shutter.tap()
        let photo = try await waitForLead(eventID) {
            $0["source_type"] as? String == "photo" && $0["extraction_state"] as? String == "needs_review"
        }
        XCTAssertEqual(photo["first_name"] as? String, "Ada", "The stub extractor filled the server lead")
        XCTAssertEqual(photo["needs_review"] as? Bool, true)
        let chip = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(chip.waitForExistence(timeout: 10))
        let named = expectation(for: NSPredicate(format: "label CONTAINS 'Ada Lovelace'"), evaluatedWith: chip)
        let strip = await XCTWaiter.fulfillment(of: [named], timeout: 20)
        XCTAssertEqual(strip, .completed, "Strip shows \"\(chip.label)\"")
        XCTAssertTrue(chip.label.contains("Tap to review"), chip.label)
        shot("local-backend-needs-review-strip")
        app.buttons["capture.done"].tap()
        openLeads()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["Needs review"].waitForExistence(timeout: 5))
        shot("local-backend-needs-review-list")
        app.navigationBars.buttons.firstMatch.tap()

        // Keep the fictional photo lead as evidence; archive only the event this run created.
        app.buttons["event.edit"].tap()
        visible(app.buttons["editEvent.archive"]).tap()
        app.buttons["editEvent.archive.confirm"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 10))
        let archived = try await object("/v1/events/\(eventID)")
        XCTAssertEqual(archived["status"] as? String, "archived")
        signOut()
    }

    private func signIn(_ email: String) {
        let field = app.textFields["signin.email"]
        XCTAssertTrue(field.waitForExistence(timeout: 15))
        replace(field, with: email)
        app.buttons["signin.dev"].tap()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 20))
    }

    private func signOut() {
        app.buttons["events.accountMenu"].tap()
        app.buttons["Settings"].tap()
        visible(app.buttons["settings.signOut"]).tap()
        app.buttons["settings.signOut.confirm"].firstMatch.tap()
        XCTAssertTrue(app.buttons["signin.settings"].waitForExistence(timeout: 10))
    }

    private func openEvent(_ title: String) {
        let row = app.staticTexts[title]
        XCTAssertTrue(row.waitForExistence(timeout: 15))
        row.tap()
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: 10))
    }

    private func openLeads() {
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: 10))
    }

    @discardableResult
    private func visible(_ element: XCUIElement) -> XCUIElement {
        for _ in 0..<10 {
            if element.exists, element.isHittable { return element }
            app.swipeUp()
        }
        XCTAssertTrue(element.isHittable)
        return element
    }

    private func replace(_ field: XCUIElement, with value: String,
                         file: StaticString = #filePath, line: UInt = #line) {
        field.tap()
        let previous = field.value as? String ?? ""
        field.typeOnceFocused(String(repeating: XCUIKeyboardKey.delete.rawValue, count: previous.count) + value,
                              file: file, line: line)
    }

    private func pullToRefresh() {
        let list = app.collectionViews.firstMatch.exists ? app.collectionViews.firstMatch : app.tables.firstMatch
        list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.3))
            .press(forDuration: 0.1, thenDragTo: list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
    }

    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    private func request(_ path: String, method: String = "GET", body: [String: Any]? = nil,
                         expected: Int = 200) async throws -> Data {
        var request = URLRequest(url: try XCTUnwrap(URL(string: path, relativeTo: baseURL)))
        request.httpMethod = method
        request.timeoutInterval = 15
        if let token { request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization") }
        if let body {
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, response) = try await URLSession.shared.data(for: request)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, expected, "\(method) \(path)")
        return data
    }

    private func object(_ path: String, method: String = "GET", body: [String: Any]? = nil) async throws -> [String: Any] {
        let data = try await request(path, method: method, body: body)
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func waitForLead(_ eventID: String, matching predicate: ([String: Any]) -> Bool) async throws -> [String: Any] {
        let deadline = Date().addingTimeInterval(45)
        repeat {
            let page = try await object("/v1/events/\(eventID)/leads")
            let leads = try XCTUnwrap(page["leads"] as? [[String: Any]])
            if let found = leads.first(where: predicate) { return found }
            try await Task.sleep(for: .milliseconds(500))
        } while Date() < deadline
        XCTFail("Expected lead state did not reach the real backend within 45 seconds")
        throw URLError(.timedOut)
    }
}
