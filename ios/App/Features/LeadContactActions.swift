import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// Quick actions always use saved contact details, never a partially edited draft.
struct LeadContactActions: View {
    let email: String?
    let phone: String?
    let linkedIn: String?
    /// How long "Copied" stays up; nil is the release 1.5 s. Only UI tests set it.
    var confirmHold: Duration? = nil

    @Environment(\.openURL) private var openURL
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.layoutDirection) private var layoutDirection
    @State private var failedLink: ContactLink?
    @State private var copied = false

    var body: some View {
        ContactActionsLayout(singleColumn: dynamicTypeSize.isAccessibilitySize,
                             spacing: Theme.Spacing.sm, direction: layoutDirection) {
            if let link = ContactLink.phone(phone) { linkButton(link) }
            if let link = ContactLink.email(email) {
                linkButton(link)
                actionButton(copied ? "Copied" : "Copy email", copied ? "checkmark" : "doc.on.doc",
                             id: "lead.action.copy", reservedTitle: "Copy email") {
                    copy(link)
                }
            }
            if let link = ContactLink.linkedIn(linkedIn) { linkButton(link) }
        }
        .alert(failedLink?.failureTitle ?? "Couldn't open link", isPresented: Binding(
            get: { failedLink != nil }, set: { if !$0 { failedLink = nil } }
        ), presenting: failedLink) { link in
            Button(link.copyTitle) { copy(link) }
                .accessibilityIdentifier("lead.action.failure.copy")
            Button("Cancel", role: .cancel) { }
        } message: { link in
            Text(link.failureMessage)
        }
        .task(id: copied) {
            guard copied else { return }
            do { try await Task.sleep(for: confirmHold ?? .seconds(1.5)) } catch { return }
            copied = false
        }
    }

    private func linkButton(_ link: ContactLink) -> some View {
        actionButton(link.title, link.symbol, id: "lead.action.\(link.id)") {
            openURL(link.url) { accepted in
                if !accepted { failedLink = link }
            }
        }
    }

    private func actionButton(_ title: String, _ symbol: String, id: String,
                              reservedTitle: String? = nil, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            ZStack {
                // Confirmation must not resize the button or switch the entire row's layout.
                if let reservedTitle { Label(reservedTitle, systemImage: "doc.on.doc").hidden() }
                Label(title, systemImage: symbol)
            }
            .font(Theme.Typography.caption.weight(.semibold))
            .labelStyle(.titleAndIcon)
            .multilineTextAlignment(.center)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, minHeight: 28)
        }
        .buttonStyle(.bordered)
        .controlSize(.large)
        .tint(Theme.Palette.accent)
        .accessibilityIdentifier(id)
    }

    private func copy(_ link: ContactLink) {
        // Keep contact data off Universal Clipboard and expire it after two minutes.
        UIPasteboard.general.setItems(
            [[UTType.plainText.identifier: link.copyValue]],
            options: [.expirationDate: Date().addingTimeInterval(120), .localOnly: true]
        )
        if link.id == "email" { copied = true }
    }
}

struct ContactLink {
    let id: String
    let title: String
    let symbol: String
    let url: URL
    let copyValue: String
    let copyTitle: String
    let failureTitle: String
    let failureMessage: String

    static func email(_ raw: String?) -> ContactLink? {
        guard let address = raw?.trimmingCharacters(in: .whitespacesAndNewlines) else { return nil }
        let parts = address.split(separator: "@", omittingEmptySubsequences: false)
        guard parts.count == 2, !parts[0].isEmpty, parts[1].contains("."),
              !parts[1].hasPrefix("."), !parts[1].hasSuffix("."),
              !address.contains(where: { $0.isWhitespace || $0.isNewline || ",;<>\"".contains($0) }) else { return nil }
        // Encode the recipient, not an entire mailto URL: a legal +, ? or # in the local part
        // must not become a query, fragment, or additional mail header.
        let allowed = CharacterSet.urlPathAllowed.subtracting(CharacterSet(charactersIn: "?#%&+,;"))
        guard let recipient = address.addingPercentEncoding(withAllowedCharacters: allowed),
              let url = URL(string: "mailto:\(recipient)") else { return nil }
        return ContactLink(id: "email", title: "Email", symbol: "envelope.fill", url: url,
                           copyValue: address, copyTitle: "Copy email", failureTitle: "Couldn't open an email app",
                           failureMessage: "This device couldn't open an email app. Copy the address to use it elsewhere.")
    }

    static func phone(_ raw: String?) -> ContactLink? {
        guard let number = raw?.trimmingCharacters(in: .whitespacesAndNewlines) else { return nil }
        let digits = number.filter { $0.isASCII && $0.isNumber }
        guard digits.count >= 6, let url = URL(string: "tel:\(number.hasPrefix("+") ? "+" : "")\(digits)") else { return nil }
        return ContactLink(id: "call", title: "Call", symbol: "phone.fill", url: url,
                           copyValue: number, copyTitle: "Copy number", failureTitle: "Couldn't start a call",
                           failureMessage: "This device couldn't start a phone call. Copy the number to use it elsewhere.")
    }

    static func linkedIn(_ raw: String?) -> ContactLink? {
        guard let raw, let url = URL(string: raw), let scheme = url.scheme?.lowercased(),
              scheme == "https" || scheme == "http", let host = url.host?.lowercased(),
              host == "linkedin.com" || host.hasSuffix(".linkedin.com") else { return nil }
        return ContactLink(id: "linkedin", title: "LinkedIn", symbol: "link", url: url,
                           copyValue: url.absoluteString, copyTitle: "Copy link", failureTitle: "Couldn't open LinkedIn",
                           failureMessage: "This device couldn't open the profile. Copy the link to use it elsewhere.")
    }
}

/// At most two equal-width columns. Measure the actual native buttons, including their
/// padding and Dynamic Type labels; never create unused columns on wider iPhones.
struct ContactActionsLayout: Layout {
    var singleColumn = false
    var spacing: CGFloat = 12
    var direction: LayoutDirection = .leftToRight

    func columnCount(width: CGFloat, idealWidths: [CGFloat]) -> Int {
        guard !singleColumn, idealWidths.count > 1,
              let widest = idealWidths.max(), width >= ceil(widest) * 2 + spacing else { return 1 }
        return 2
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let metrics = measurements(width: proposal.width, subviews: subviews)
        return CGSize(width: metrics.width, height: metrics.heights.reduce(0, +)
                      + CGFloat(max(0, metrics.heights.count - 1)) * spacing)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let metrics = measurements(width: bounds.width, subviews: subviews)
        let cellWidth = max(0, (metrics.width - CGFloat(metrics.columns - 1) * spacing) / CGFloat(metrics.columns))
        var y = bounds.minY
        for (row, height) in metrics.heights.enumerated() {
            for column in 0..<metrics.columns {
                let index = row * metrics.columns + column
                guard index < subviews.count else { break }
                let offset = CGFloat(column) * (cellWidth + spacing)
                let x = direction == .rightToLeft ? bounds.maxX - offset - cellWidth : bounds.minX + offset
                subviews[index].place(at: CGPoint(x: x, y: y), anchor: .topLeading,
                                     proposal: ProposedViewSize(width: cellWidth, height: height))
            }
            y += height + spacing
        }
    }

    private func measurements(width proposedWidth: CGFloat?, subviews: Subviews)
        -> (width: CGFloat, columns: Int, heights: [CGFloat]) {
        guard !subviews.isEmpty else { return (0, 1, []) }
        let idealWidths = subviews.map { $0.sizeThatFits(.unspecified).width }
        let idealColumns = singleColumn ? 1 : min(2, subviews.count)
        let idealWidth = (idealWidths.max() ?? 0) * CGFloat(idealColumns) + CGFloat(idealColumns - 1) * spacing
        let width = max(0, proposedWidth.flatMap { $0.isFinite ? $0 : nil } ?? idealWidth)
        let columns = columnCount(width: width, idealWidths: idealWidths)
        let cellWidth = max(0, (width - CGFloat(columns - 1) * spacing) / CGFloat(columns))
        var heights: [CGFloat] = []
        for start in stride(from: 0, to: subviews.count, by: columns) {
            let height = (start..<min(start + columns, subviews.count)).map {
                subviews[$0].sizeThatFits(ProposedViewSize(width: cellWidth, height: nil)).height
            }.max() ?? 0
            heights.append(ceil(height))
        }
        return (width, columns, heights)
    }
}
