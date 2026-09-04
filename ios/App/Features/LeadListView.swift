import ScanmeKit
import SwiftData
import SwiftUI

/// Live, offline-first roster of leads captured for one event (BUILD_PLAN §11). The local
/// `LeadRecord` store is the source of truth: rows render straight from `@Query`, so the list
/// works with no connection and reflects sync state the instant the `SyncService` mutates a
/// record. Pull-to-refresh re-drains the queue; the header surfaces total + still-queued counts.
struct LeadListView: View {
    let eventID: UUID

    @Environment(SyncService.self) private var sync
    @Query private var leads: [LeadRecord]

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

    var body: some View {
        Group {
            if leads.isEmpty {
                emptyState
            } else {
                List {
                    Section {
                        ForEach(leads) { lead in
                            NavigationLink {
                                LeadDetailView(lead: lead)
                            } label: {
                                LeadRow(lead: lead)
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
                        header
                    }
                }
                .listStyle(.insetGrouped)
            }
        }
        .navigationTitle("Leads")
        .task { await sync.pullLeads(eventID: eventID) }
        .refreshable {
            await sync.syncPending()
            await sync.pullLeads(eventID: eventID)
        }
    }

    private var header: some View {
        HStack(spacing: Theme.Spacing.sm) {
            Text("\(leads.count) total")
            if sync.pendingCount > 0 {
                Text("·")
                Text("\(sync.pendingCount) queued")
                    .foregroundStyle(Theme.Palette.warning)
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
        ) { EmptyView() }
    }
}

/// One captured lead. Name falls back from full name → email → a generic placeholder so a
/// barely-filled record still reads cleanly. The trailing chip mirrors the record's live
/// `SyncStatus`; a failed sync also shows its last error as a footnote.
private struct LeadRow: View {
    let lead: LeadRecord

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            HStack(spacing: Theme.Spacing.sm) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: Theme.Spacing.xs) {
                        Text(displayName)
                            .font(Theme.Typography.heading)
                            .lineLimit(1)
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
                            .lineLimit(1)
                    }
                    if let email = lead.email, !email.isEmpty {
                        Text(email)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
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
                }
                Spacer(minLength: Theme.Spacing.sm)
                StatusChip(status: lead.status)
            }

            if let error = lead.lastError, !error.isEmpty {
                Text(error)
                    .font(Theme.Typography.caption)
                    .foregroundStyle(Theme.Palette.error)
                    .lineLimit(2)
            }
        }
        .padding(.vertical, Theme.Spacing.xs)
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

/// Compact pill reflecting one lead's sync state. Color + label are role-mapped from
/// `SyncStatus` so the same vocabulary the engine uses is what the user sees.
private struct StatusChip: View {
    let status: SyncStatus

    var body: some View {
        Text(label)
            .font(Theme.Typography.caption.weight(.semibold))
            .padding(.horizontal, Theme.Spacing.sm)
            .padding(.vertical, Theme.Spacing.xs)
            .foregroundStyle(tint)
            .background(tint.opacity(0.15), in: Capsule())
            .accessibilityLabel("Sync status: \(label)")
    }

    private var label: String {
        switch status {
        case .pending: "Queued"
        case .syncing: "Syncing"
        case .synced: "Synced"
        case .failed: "Failed"
        }
    }

    private var tint: Color {
        switch status {
        case .pending: .gray
        case .syncing: .blue
        case .synced: Theme.Palette.success
        case .failed: Theme.Palette.error
        }
    }
}
