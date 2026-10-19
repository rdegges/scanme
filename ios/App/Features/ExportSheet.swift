import ScanmeKit
import SwiftData
import SwiftUI

/// The end-of-event handoff for admins: fetch the export, hand it to the share sheet, and remove
/// the file the moment the sheet is gone. The CSV is the Marketo template and skips leads without
/// an email. Prepare sends this phone's queued leads first, then says how many leads the file
/// holds (counted in the file itself) and how many on this phone are still not in it.
struct ExportSheet: View {
    let event: EventOut

    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.dismiss) private var dismiss
    @State private var format: ExportFormat = .csv
    @State private var model = ExportModel()
    @State private var prepareTask: Task<Void, Never>?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Picker("Format", selection: $format) {
                        ForEach(ExportFormat.allCases) { Text($0.title).tag($0) }
                    }
                    .pickerStyle(.inline)
                    .labelsHidden()
                    .disabled(model.isBusy)  // the file being prepared is for the format shown
                    .accessibilityIdentifier("export.format")
                } footer: {
                    Text(footer)
                        .accessibilityIdentifier("export.footer")
                }
                // Above Share, so the admin reads what the file lacks before handing it off. Only
                // with a file: when the request itself failed, its error is the whole story.
                if model.fileURL != nil, model.unsent != (0, 0, 0) {
                    unsentSection
                }
                Section {
                    if let url = model.fileURL {
                        ShareLink(item: url, preview: SharePreview(url.lastPathComponent)) {
                            Label("Share \(url.lastPathComponent)", systemImage: "square.and.arrow.up")
                        }
                        .accessibilityIdentifier("export.share")
                    } else {
                        Button(action: prepare) {
                            Label("Prepare export", systemImage: "arrow.down.doc")
                        }
                        .disabled(model.isBusy)
                        .accessibilityIdentifier("export.prepare")
                    }
                } footer: {
                    Text("The file is removed from this phone when you close this screen. Anything you shared it to keeps its own copy.")
                }
                if let message = model.errorMessage {
                    Section {
                        Text(message)
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(Theme.Palette.error)
                            .accessibilityIdentifier("export.error")
                    }
                }
            }
            .navigationTitle("Export leads")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .overlay { if model.isBusy { ProgressView().controlSize(.large) } }
            .onChange(of: format) { _, _ in model.reset() }  // a different format is a different file
            .onDisappear {
                prepareTask?.cancel()  // a slow prepare must not write a file after the screen is gone
                ExportFiles.removeAll()
            }
        }
    }

    private func prepare() {
        prepareTask = Task { await model.prepare(event: event, format: format, api: env.api, sync: sync) }
    }

    /// What the prepared file lacks: captures still waiting to send (the rep can connect and
    /// prepare again), captures the server rejected (connecting will not help), and edits.
    private var unsentSection: some View {
        let unsent = model.unsent
        let waiting = unsent.captures - unsent.rejected
        return Section {
            if waiting > 0 {
                Text("\(waiting) lead\(waiting == 1 ? " on this phone has" : "s on this phone have") not reached the server yet, so \(waiting == 1 ? "it is" : "they are") not in this file. Connect, then tap Prepare again.")
                    .accessibilityIdentifier("export.unsynced")
            }
            if unsent.rejected > 0 {
                let n = unsent.rejected
                Text("\(n) lead\(n == 1 ? " was" : "s were") rejected by the server and \(n == 1 ? "is" : "are") not in this file. Open \(n == 1 ? "it" : "them") in the lead list to see why.")
                    .accessibilityIdentifier("export.rejected")
            }
            if unsent.edits > 0 {
                let n = unsent.edits
                Text("\(n) lead\(n == 1 ? " has an edit" : "s have edits") on this phone that \(n == 1 ? "is" : "are") not in this file yet.")
                    .accessibilityIdentifier("export.unsentEdits")
            }
            Button {
                model.fileURL = nil
                prepare()
            } label: {
                Label("Prepare again", systemImage: "arrow.clockwise")
            }
            .disabled(model.isBusy)
            .accessibilityIdentifier("export.prepareAgain")
        }
        .font(Theme.Typography.secondary)
        .foregroundStyle(Theme.Palette.warning)
    }

    private var footer: String {
        guard let count = model.exportedCount else { return format.detail }
        let file = "This file holds \(count) lead\(count == 1 ? "" : "s")."
        return format == .csv ? "Only leads with an email address. \(file)" : file
    }
}

@MainActor
@Observable
final class ExportModel {
    var fileURL: URL?
    var isBusy = false
    var errorMessage: String?
    /// Leads in the prepared file, counted in the file the server sent (nil before one is ready).
    var exportedCount: Int?
    /// This event's captures (of them, the ones the server rejected) and edits on this phone that
    /// had still not reached the server at prepare time.
    var unsent: (captures: Int, rejected: Int, edits: Int) = (0, 0, 0)

    func prepare(event: EventOut, format: ExportFormat, api: any ScanmeAPI, sync: SyncService) async {
        isBusy = true
        errorMessage = nil
        exportedCount = nil
        // An earlier file goes before anything is sent, so a Prepare again that fails leaves no
        // lead file on this phone.
        ExportFiles.removeAll()
        fileURL = nil
        defer { isBusy = false }
        // The server exports what it has: send this phone's queued captures and edits first, and
        // name what still did not make it (offline, or a lead the server rejected).
        // A drain or capture send already running would make `syncPending` skip it: join it first.
        await sync.waitForSendsInFlight(eventID: event.id)
        // A capture in backoff or past its retry budget is sent now too, as a Retry would.
        sync.requeueFailedCaptures(eventID: event.id)
        await sync.syncPending()
        guard !Task.isCancelled else { return }
        unsent = sync.unsentCounts(eventID: event.id)
        do {
            let data = try await api.exportLeads(eventId: event.id, format: format)
            guard !Task.isCancelled else { return }  // the screen closed while downloading
            ExportFiles.removeAll()
            fileURL = try ExportFiles.write(data, named: Export.filename(eventName: event.name, format: format))
            exportedCount = Export.leadCount(in: data, format: format)
        } catch let e as APIError {
            errorMessage = e.status == 403 ? "Only admins can export leads." : e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func reset() {
        fileURL = nil
        exportedCount = nil
        unsent = (0, 0, 0)
        ExportFiles.removeAll()
    }
}
