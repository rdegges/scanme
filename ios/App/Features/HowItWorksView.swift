import SwiftUI

/// "How scanme works": a four-card tour of the pipeline, from the badge to Marketo. Shown once
/// after the first sign-in and re-opened from Settings, the account menu, and the event screen.
/// It is static copy, so it works offline. Keep it accurate to what the app and server do: the
/// server reads photos only when an AI provider is configured, email lookup runs only when an
/// event turns it on, and Marketo receives leads only when an admin connects it.
struct HowItWorksView: View {
    /// Called when the rep skips or finishes, so the first-run tour does not come back.
    var onFinish: () -> Void = {}

    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @State private var page = 0

    struct Step: Identifiable {
        let id: Int
        let icon: String
        let title: String
        let message: String
        let noteIcon: String
        let note: String
    }

    static let steps: [Step] = [
        Step(id: 0, icon: "camera.viewfinder", title: "Scan a badge",
             message: "Point your camera at a badge or business card and tap. Each scan saves on your phone at once, so the line keeps moving.",
             noteIcon: "wifi.slash",
             note: "No signal? Keep scanning. Leads sync on their own when you reconnect."),
        Step(id: 1, icon: "sparkles", title: "Your server reads it",
             message: "The photo goes to your company's scanme server. AI there fills in the name, company, title, and email. QR badges are read on your phone.",
             noteIcon: "envelope.badge",
             note: "Anything unclear is marked Needs review. If an admin turns on email lookup for the event, the server can also look for a missing work email."),
        Step(id: 2, icon: "person.3.fill", title: "Your team fills the gaps",
             message: "Everyone at the event shares one lead list. Add notes, answer the event's questions, flag hot leads, and fix anything the scan missed.",
             noteIcon: "trophy",
             note: "The leaderboard gives points for complete leads, notes, and hot leads."),
        Step(id: 3, icon: "paperplane.fill", title: "Leads reach Marketo",
             message: "When your admins connect Marketo, the server sends ready leads there. Admins can also export a Marketo-ready file at any time.",
             noteIcon: "person.crop.circle.badge.checkmark",
             note: "Two scans with the same email count as one person."),
    ]

    private var isLast: Bool { page == Self.steps.count - 1 }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                // At accessibility sizes the heading would take a third of the screen; each card
                // still says "Step N of 4".
                if !dynamicTypeSize.isAccessibilitySize {
                    Text("How scanme works")
                        .font(Theme.Typography.heading)
                        .accessibilityAddTraits(.isHeader)
                }
                Spacer()
                Button(isLast ? "Close" : "Skip") { finish() }
                    .font(Theme.Typography.body.weight(.semibold))
                    .frame(minHeight: 44)
                    .accessibilityIdentifier("howItWorks.skip")
            }
            .padding(.horizontal, Theme.Spacing.lg)
            .padding(.top, Theme.Spacing.md)

            TabView(selection: $page) {
                ForEach(Self.steps) { step in
                    StepCard(step: step, total: Self.steps.count)
                        .tag(step.id)
                }
            }
            .tabViewStyle(.page(indexDisplayMode: .always))
            .indexViewStyle(.page(backgroundDisplayMode: .always))
            .animation(reduceMotion ? nil : Theme.Motion.standard, value: page)

            Button(isLast ? "Start capturing" : "Next") {
                if isLast {
                    finish()
                } else {
                    withAnimation(reduceMotion ? nil : Theme.Motion.standard) { page += 1 }
                }
            }
            .buttonStyle(PrimaryButtonStyle())
            .padding(.horizontal, Theme.Spacing.lg)
            .padding(.vertical, Theme.Spacing.md)
            .accessibilityIdentifier("howItWorks.next")
        }
        .background(Theme.Palette.background)
        // A container of its own, so its identifier does not replace its buttons' identifiers.
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("howItWorks")
    }

    private func finish() {
        onFinish()
        dismiss()
    }
}

/// One card of the tour. Scrolls, so the largest text sizes never clip the copy.
private struct StepCard: View {
    let step: HowItWorksView.Step
    let total: Int
    /// The page indicator with its backing capsule, plus its gap to the bottom of the pager. It does
    /// not grow with Dynamic Type.
    static let pageDotsHeight: CGFloat = 44
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.lg) {
                if !dynamicTypeSize.isAccessibilitySize {
                    ZStack {
                        Circle().fill(Theme.Palette.accentSoft).frame(width: 112, height: 112)
                        Image(systemName: step.icon)
                            .font(.system(size: 48, weight: .semibold))
                            .foregroundStyle(Theme.Palette.accent)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.top, Theme.Spacing.lg)
                    .accessibilityHidden(true)
                }
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    Text("Step \(step.id + 1) of \(total)")
                        .font(Theme.Typography.caption.weight(.semibold))
                        .foregroundStyle(Theme.Palette.accent)
                    Text(step.title)
                        .font(Theme.Typography.display)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityAddTraits(.isHeader)
                    Text(step.message)
                        .font(Theme.Typography.body)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Card {
                    Label {
                        Text(step.note)
                            .font(Theme.Typography.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    } icon: {
                        Image(systemName: step.noteIcon).foregroundStyle(Theme.Palette.accent)
                    }
                }
            }
            .padding(.horizontal, Theme.Spacing.lg)
            // Room for the page dots, which sit over the bottom of the card.
            .padding(.bottom, dynamicTypeSize.isAccessibilitySize ? Theme.Spacing.md : Theme.Spacing.xxl)
        }
        // At accessibility sizes the copy scrolls; stop the scroll area above the page dots so
        // they never sit on top of a line of text.
        .padding(.bottom, dynamicTypeSize.isAccessibilitySize ? Self.pageDotsHeight : 0)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("howItWorks.page.\(step.id + 1)")
    }
}

/// Whether the first-run tour has been shown on this device. UI tests never see it unless they
/// ask (`UITEST_TOUR=1`), so every other test starts on the screen it expects.
enum HowItWorksTour {
    static let seenKey = "scanme.howItWorksSeen"

    static func shouldShow(isUITest: Bool, seen: Bool) -> Bool {
        if isUITest { return ProcessInfo.processInfo.environment["UITEST_TOUR"] == "1" }
        return !seen
    }
}
