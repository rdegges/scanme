import ScanmeKit
import SwiftData
import SwiftUI

/// Live, offline-first roster of leads captured for one event (BUILD_PLAN §11). The local
/// `LeadRecord` store is the source of truth: rows render straight from `@Query`, so the list
/// works with no connection and reflects sync state the instant the `SyncService` mutates a
/// record. Pull-to-refresh re-drains the queue; the header surfaces total + still-queued counts.
/// While the list is on screen and the app is in front, it reads the team's leads again every
/// few seconds and after each local sync, so teammates' captures appear without a pull.
struct LeadListView: View {
    let eventID: UUID

    @Environment(SyncService.self) private var sync
    @Environment(AppEnvironment.self) private var env
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.scenePhase) private var scenePhase
    @Query private var leads: [LeadRecord]
    @State private var filter: LeadFilter = .all
    @State private var search = ""
    @State private var captureRoute: CaptureRoute?

    private enum CaptureRoute: String, Identifiable {
        case badge, manual
        var id: String { rawValue }
    }

    init(eventID: UUID) {
        self.eventID = eventID
        // Per-event filter, newest capture first — captured in init so the predicate can close
        // over `eventID` (a stored `@Query` can't read instance state declaratively).
        _leads = Query(
            filter: #Predicate<LeadRecord> { $0.eventID == eventID },
            sort: \.capturedAt,
            order: .reverse
        )
    }

    /// The rows the current filter and search keep. Filtering runs in Swift over the event's
    /// leads (a few hundred at most), so the rules stay in ScanmeKit where they are checked.
    private var visible: [LeadRecord] {
        let me = env.session.me?.id
        let query = LeadListRules.SearchQuery(search)
        return leads.filter {
            let item = $0.listItem
            return LeadListRules.matches(item, filter: filter, me: me) && query.matches(item)
        }
    }

    var body: some View {
        // Computed once per render; the header, the rows, and the empty check all read it.
        let visible = self.visible
        Group {
            if leads.isEmpty {
                emptyState.scrollableState()
            } else {
                VStack(spacing: 0) {
                    filterPicker
                    .padding(.horizontal, Theme.Spacing.md)
                    .padding(.vertical, Theme.Spacing.xs)
                    .accessibilityIdentifier("leads.filter")
                    if visible.isEmpty {
                        // A ScrollView keeps pull-to-refresh alive while nothing passes the filter.
                        ScrollView { filterEmptyState }
                    } else {
                        list(visible)
                    }
                }
                .searchable(text: $search, prompt: "Search leads")
            }
        }
        .navigationTitle("Leads")
        // Keep capture outside the query-driven empty/list branch. Inserting a first lead
        // changes that branch; a stable presentation owns the draft and scanner lifecycle.
        .fullScreenCover(item: $captureRoute) { route in
            NavigationStack {
                switch route {
                case .badge: BadgeCaptureView(eventID: eventID)
                case .manual: CaptureView(eventID: eventID)
                }
            }
        }
        // Rows update in place from the store, so a refresh neither flickers nor moves the scroll
        // position. SwiftUI cancels the loop when the list leaves the screen or the app the front.
        .task(id: scenePhase == .active) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                await sync.pullLeads(eventID: eventID)
                do { try await Task.sleep(for: SyncService.teamRefreshInterval) } catch { return }
            }
        }
        .onChange(of: sync.completedSyncs) { Task { await sync.pullLeads(eventID: eventID) } }
        .safeAreaInset(edge: .top, spacing: 0) {
            if sync.pullStates[eventID]?.failed == true { refreshFailedNotice }
        }
        .refreshable {
            await sync.syncPending()
            await sync.pullLeads(eventID: eventID)
        }
    }

    /// A failed read keeps the rows this phone has. Say so, instead of letting old rows (or "No
    /// leads yet") pass for the team's current list.
    private var refreshFailedNotice: some View {
        let state = sync.pullStates[eventID]
        let since = state?.lastRefreshed.map { " Last updated \($0.formatted(date: .omitted, time: .shortened))." } ?? ""
        return HStack(alignment: .firstTextBaseline, spacing: Theme.Spacing.sm) {
            Image(systemName: "exclamationmark.icloud").accessibilityHidden(true)
            Text("Couldn't refresh the team's leads. Showing what's on this phone.\(since)")
                .frame(maxWidth: .infinity, alignment: .leading)
            Button("Retry") { Task { await sync.pullLeads(eventID: eventID) } }
                .disabled(state?.isLoading == true)
                .accessibilityIdentifier("leads.refreshRetry")
        }
        .font(Theme.Typography.caption)
        .foregroundStyle(.secondary)
        .padding(.horizontal, Theme.Spacing.md)
        .padding(.vertical, Theme.Spacing.xs)
        .background(Theme.Palette.warning.opacity(0.12))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("leads.refreshFailed")
    }

    @ViewBuilder
    private var filterPicker: some View {
        if dynamicTypeSize.isAccessibilitySize {
            // Four fixed segments cannot grow with accessibility text. A native menu preserves
            // full labels and a comfortable target without squeezing or horizontal scrolling.
            Picker("Show leads", selection: $filter) {
                ForEach(LeadFilter.allCases) { Text($0.title).tag($0) }
            }
            .pickerStyle(.menu)
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
        } else {
            Picker("Filter", selection: $filter) {
                ForEach(LeadFilter.allCases) { Text($0.title).tag($0) }
            }
            .pickerStyle(.segmented)
        }
    }

    private func list(_ visible: [LeadRecord]) -> some View {
        List {
            Section {
                ForEach(visible) { lead in
                    NavigationLink {
                        LeadDetailView(lead: lead)
                    } label: {
                        LeadRow(lead: lead, me: env.session.me?.id)
                    }
                    .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                        // A failed lead is never stranded — auto-sync skips non-retryable
                        // 4xx and backs off retryable errors, so the rep can always force a
                        // fresh attempt here (resets the attempt budget). (red-team I1)
                        if lead.status == .failed {
                            Button {
                                Task { await sync.retry(lead) }
                            } label: {
                                Label("Retry", systemImage: "arrow.clockwise")
                            }
                            .tint(Theme.Palette.accent)
                            .accessibilityIdentifier("lead.retry")
                        }
                    }
                }
            } header: {
                header(visible)
            }
        }
        .listStyle(.insetGrouped)
    }

    private func header(_ visible: [LeadRecord]) -> some View {
        let layout = dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.xs))
            : AnyLayout(HStackLayout(spacing: Theme.Spacing.sm))
        return layout {
            if visible.count == leads.count {
                Text("\(leads.count) total")
            } else {
                Text("\(visible.count) of \(leads.count)")
            }
            // This event's numbers, from the rows themselves (the sync service counts every event).
            let shown = leads.map(\.syncDisplay)
            let queued = shown.filter { $0 == .queued || $0 == .syncing }.count
            let failed = shown.filter { $0 == .failed }.count
            if queued > 0 {
                if !dynamicTypeSize.isAccessibilitySize { Text("·") }
                Text("\(queued) queued")
                    .foregroundStyle(Theme.Palette.warning)
            }
            if failed > 0 {
                if !dynamicTypeSize.isAccessibilitySize { Text("·") }
                Text("\(failed) failed")
                    .foregroundStyle(Theme.Palette.error)
                    .accessibilityIdentifier("leads.failed")
            }
        }
        .font(Theme.Typography.secondary)
        .textCase(nil)
        .accessibilityElement(children: .combine)
    }

    private var emptyState: some View {
        ScanmeEmptyState(
            icon: "person.crop.rectangle.badge.plus",
            title: "No leads yet",
            message: "Scan a badge or add one by hand — captured leads show up here instantly, even offline."
        ) {
            VStack(spacing: Theme.Spacing.sm) {
                Button { captureRoute = .badge } label: {
                    Label("Scan a badge", systemImage: "camera.viewfinder")
                }
                .buttonStyle(PrimaryButtonStyle())
                .accessibilityIdentifier("leads.empty.scan")
                Button { captureRoute = .manual } label: {
                    Label("Enter manually", systemImage: "square.and.pencil")
                }
                .buttonStyle(SecondaryButtonStyle())
                .accessibilityIdentifier("leads.empty.manual")
            }
        }
    }

    /// Leads exist, but none pass the filter or search. Say which, so the rep knows what to change.
    private var filterEmptyState: some View {
        let searching = !search.trimmingCharacters(in: .whitespaces).isEmpty
        let (icon, title, message): (String, String, String) = switch filter {
        // `.all` with a blank search never empties a non-empty list, so this branch only runs for a search.
        case .all: ("magnifyingglass", "No matches", "No leads match “\(search)”. Try another name, company, title, or email.")
        case _ where searching:
            ("magnifyingglass", "No matches", "No leads match “\(search)” in \(filter.title). Clear the search or the filter.")
        case .mine: ("person.crop.circle", "None of yours yet",
                     "Leads you capture at this event show up here, even offline.")
        case .needsReview: ("checkmark.circle", "Nothing needs review",
                            "Leads with an incomplete or uncertain scan land here until someone checks them.")
        case .hot: ("flame", "No hot leads yet",
                    "Flag a lead as hot when it deserves a fast follow-up. They collect here.")
        }
        return ScanmeEmptyState(icon: icon, title: title, message: message) {
            Button("Show all leads") {
                filter = .all
                search = ""
            }
            .buttonStyle(SecondaryButtonStyle())
            .frame(maxWidth: 280)
            .accessibilityIdentifier("leads.reset")
        }
    }
}

private extension LeadRecord {
    var listItem: LeadListItem {
        LeadListItem(
            firstName: firstName, lastName: lastName, company: company, jobTitle: jobTitle, email: email,
            capturedBy: capturedBy, needsReview: needsReview, hotFlag: hotFlag
        )
    }
}

/// One captured lead. Name falls back from full name → email → a generic placeholder so a
/// barely-filled record still reads cleanly. The trailing chip mirrors the record's live
/// `SyncDisplay`; a failed sync also shows its last error as a footnote, and a failure that will
/// be retried shows a calm note instead.
private struct LeadRow: View {
    let lead: LeadRecord
    let me: UUID?
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            rowLayout {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: Theme.Spacing.xs) {
                        Text(displayName)
                            .font(Theme.Typography.heading)
                            .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 1)
                        if lead.hotFlag {
                            Image(systemName: "flame.fill")
                                .foregroundStyle(Theme.Palette.hot)
                                .accessibilityLabel("Hot lead")
                        }
                    }
                    if let company = lead.company, !company.isEmpty {
                        Text(company)
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(.secondary)
                            .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 1)
                    }
                    if let email = lead.email, !email.isEmpty {
                        Text(email)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 1)
                    }
                    if lead.extractionState == .pending {
                        HStack(spacing: 4) {
                            ProgressView().controlSize(.mini)
                            Text("Extracting…")
                                .font(Theme.Typography.caption)
                                .foregroundStyle(.secondary)
                        }
                        .accessibilityLabel("Extracting")
                    } else if lead.needsReview {
                        Text("Needs review")
                            .font(Theme.Typography.caption.weight(.semibold))
                            .foregroundStyle(Theme.Palette.warning)
                    }
                    if let attribution = LeadListRules.attribution(
                        capturedBy: lead.capturedBy, capturedByName: lead.capturedByName,
                        updatedBy: lead.updatedBy, updatedByName: lead.updatedByName, me: me
                    ) {
                        Text(attribution)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 1)
                            .accessibilityIdentifier("lead.attribution")
                    }
                }
                Spacer(minLength: Theme.Spacing.sm)
                SyncStatusChip(status: lead.syncDisplay)
            }

            if let error = lead.lastError, !error.isEmpty {
                // A failed lead's error and the sign-in prompt both need the rep to act.
                if lead.lastErrorNeedsRep {
                    Text(error)
                        .font(Theme.Typography.caption)
                        .foregroundStyle(Theme.Palette.error)
                        .lineLimit(2)
                } else {
                    // The last send failed but is retried (or is being sent now): the lead is safe
                    // on this phone, so say that instead of showing the error in red.
                    Text("Saved on this phone. Syncs automatically.")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                        .accessibilityIdentifier("lead.queuedNote")
                }
            }
        }
        .padding(.vertical, Theme.Spacing.xs)
    }

    private var rowLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(spacing: Theme.Spacing.sm))
    }

    /// Best available human label for the lead.
    private var displayName: String {
        let name = [lead.firstName, lead.lastName]
            .compactMap { $0 }
            .joined(separator: " ")
            .trimmingCharacters(in: .whitespaces)
        if !name.isEmpty { return name }
        if let email = lead.email, !email.isEmpty { return email }
        return "Lead"
    }
}
