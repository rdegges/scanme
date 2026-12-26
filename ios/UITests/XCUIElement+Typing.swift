import XCTest

/// The only way UI tests type text. `typeText` fails at once with "Neither element nor any
/// descendant has keyboard focus" when focus has not landed yet, which happens on slow hosted
/// runners after a tap or a keyboard Next. These helpers wait for focus first.
///
/// They also wait until the field shows the typed text before they return. On a slow runner
/// `typeText` can return before the app has applied every key, and the next step (a submit or a
/// save) then sends a partial value: in one CI run a label typed as "Budget (USD)" was saved as
/// "B". See `typeAndConfirm` for what counts as the text having landed.
extension XCUIElement {
    // Reading hasKeyboardFocus on a missing element fails the test at once, and a row that Next
    // scrolls to can join the tree a moment late. So check `exists` first. Hittability has its own
    // wait, `waitUntilHittable` in XCUIElement+Tapping.swift.
    private static let focused = "exists == true AND hasKeyboardFocus == true"

    /// Types `text` once this element has keyboard focus, then waits until the field shows it. It
    /// never taps; the caller gives focus, so a tap that misses still fails the test.
    func typeOnceFocused(_ text: String, file: StaticString = #filePath, line: UInt = #line) {
        guard waitUntil(Self.focused, "get keyboard focus", file: file, line: line) else { return }
        typeAndConfirm(text, file: file, line: line)
    }

    /// Taps `key` (such as the keyboard's Next key) to move focus to this element, then types
    /// `text` once focus arrives and waits until the field shows it. It never taps this element,
    /// so the test still proves that the key moved focus.
    func typeAfterMovingFocus(with key: XCUIElement, _ text: String,
                              file: StaticString = #filePath, line: UInt = #line) {
        // A key tapped while it has no hit point (mid keyboard update) sends the tap nowhere.
        guard key.waitUntilHittable(file: file, line: line) else { return }
        key.tap()
        guard waitUntil(Self.focused, "get keyboard focus after tapping \(key)",
                        file: file, line: line) else { return }
        typeAndConfirm(text, file: file, line: line)
    }

    /// Types `text` into this focused field and polls for up to `.dataSettled` until the field
    /// shows it. If it never does, it fails the test once, at the caller's line.
    ///
    /// - A trailing "\n" (Return) is typed only after the rest has landed, because Return can
    ///   submit the form, move focus, or clear the field.
    /// - The field's value before typing is the base, so text appended to existing text must show
    ///   up next to it. An empty field reports its placeholder as its value; that counts as empty.
    /// - Delete keys (`XCUIKeyboardKey.delete`) remove characters from the end of the base.
    /// - Only letters and digits are compared, without case, so a field that trims, lowercases, or
    ///   groups its input (an email, a phone number) still matches. Typed text without delete keys
    ///   may land anywhere in the base, because a tap can place the cursor inside existing text.
    /// - A secure field shows one bullet per character, so only the length is compared.
    ///
    /// A field that drops or rewrites letters or digits cannot match, so the helper fails there
    /// loudly. The sign-in code field keeps only the first six digits, for example: type only
    /// text that such a field keeps, and check the result with `waitForValue`.
    private func typeAndConfirm(_ text: String, file: StaticString, line: UInt) {
        let submits = text.hasSuffix("\n")
        let body = submits ? String(text.dropLast()) : text
        if !body.isEmpty {
            let before = shownText()
            typeText(body)
            guard waitForTyped(body, onto: before?.text ?? "", secure: before?.secure ?? false,
                               file: file, line: line) else { return }
        }
        if submits { typeText("\n") }
    }

    /// The field's text from one snapshot, which throws instead of failing the test if the element
    /// is gone. An empty field reports its placeholder as its value, so that reads as "".
    private func shownText() -> (text: String, secure: Bool)? {
        guard let snap = try? snapshot() else { return nil }
        let value = snap.value as? String ?? ""
        return (value == snap.placeholderValue ? "" : value, snap.elementType == .secureTextField)
    }

    private func waitForTyped(_ typed: String, onto before: String, secure: Bool,
                              file: StaticString, line: UInt) -> Bool {
        let timeout = TimeInterval.dataSettled
        let deadline = Date().addingTimeInterval(timeout)
        var last = before
        while true {
            if let now = shownText()?.text {
                last = now
                if Self.landed(typed, onto: before, shows: now, secure: secure) { return true }
            }
            guard Date() < deadline else {
                let shown = secure ? "\(last.count) characters" : "\"\(last)\""
                XCTFail("\(self) did not show the typed text within \(Int(timeout)) s; it shows \(shown)",
                        file: file, line: line)
                return false
            }
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
        }
    }

    private static let deleteKey = Character(XCUIKeyboardKey.delete.rawValue)

    /// True if a field that held `before` shows `shown` once all of `typed` has landed.
    private static func landed(_ typed: String, onto before: String, shows shown: String, secure: Bool) -> Bool {
        let hasDeletes = typed.contains(deleteKey)
        var expected = before
        for character in typed {
            if character == deleteKey {
                if !expected.isEmpty { expected.removeLast() }
            } else {
                expected.append(character)
            }
        }
        if secure { return shown.count == expected.count }
        let got = lettersAndDigits(shown)
        if hasDeletes { return got == lettersAndDigits(expected) }
        let added = lettersAndDigits(typed)
        return got.count == lettersAndDigits(before).count + added.count && (added.isEmpty || got.contains(added))
    }

    private static func lettersAndDigits(_ text: String) -> String {
        String(text.unicodeScalars.filter(CharacterSet.alphanumerics.contains)).lowercased()
    }

    /// True once this element's `value` equals `expected`, polling for up to `timeout`. A value
    /// read right after typing or tapping can still be the old one on a slow runner, because the
    /// app has not finished applying the input: in one CI run a field
    /// still held a partial value after 5 s and the whole text a moment later. The wait ends as
    /// soon as the value matches, so only a failing run pays for the long timeout. Unlike
    /// `waitUntil`, it does not fail the test, so the caller's assertion keeps its own message.
    func waitForValue(_ expected: String, timeout: TimeInterval = 20) -> Bool {
        let predicate = NSPredicate(format: "exists == true AND value == %@", expected)
        if predicate.evaluate(with: self) { return true }
        let met = XCTNSPredicateExpectation(predicate: predicate, object: self)
        return XCTWaiter().wait(for: [met], timeout: timeout) == .completed
    }

    /// Checks `format` at once, then polls it for up to `timeout`. Fails the test if it never holds.
    /// Do not pass it a predicate on `isHittable`: that read can fail the test instead of returning
    /// false. Use `waitUntilHittable` instead.
    func waitUntil(_ format: String, _ goal: String, timeout: TimeInterval = .screenTransition,
                   file: StaticString, line: UInt) -> Bool {
        let predicate = NSPredicate(format: format)
        if predicate.evaluate(with: self) { return true }
        let met = XCTNSPredicateExpectation(predicate: predicate, object: self)
        if XCTWaiter().wait(for: [met], timeout: timeout) == .completed { return true }
        XCTFail("\(self) did not \(goal) within \(Int(timeout)) s", file: file, line: line)
        return false
    }
}
