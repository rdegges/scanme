import CoreImage
import PhotosUI
import ScanmeKit
import SwiftData
import SwiftUI
import Vision

/// Continuous badge capture (BUILD_PLAN §6.1/§6.2) — the booth loop.
///
/// The old flow shot one badge and dismissed to a menu; a rep working a line then paid a nav
/// round-trip + camera cold-start per person. This stays live: shoot → a success flash + haptic
/// fire, a live "recent captures" strip answers *who did I just scan* as extraction resolves, and
/// the shutter re-arms instantly. Done leaves the loop.
///
/// Three ways in, one save path: the live camera (device), the photo library (everywhere — this is
/// how you feed a REAL badge through the pipeline in the Simulator, which has no camera), and the
/// bundled sample (Simulator/CI shutter, keeps the flow test hermetic).
struct BadgeCaptureView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.modelContext) private var context
    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    @State private var source: (any CaptureSource)?
    @State private var phase: Phase = .preparing
    @State private var capturing = false
    @State private var flash = false
    @State private var pickerItems: [PhotosPickerItem] = []
    /// Set while a multi-photo import runs: which photo of how many.
    @State private var importProgress: (done: Int, total: Int)?
    /// Leads captured in THIS session, newest first — drives the counter + the confirmation strip.
    /// They're @Model objects, so the strip updates live as the SyncService merges extracted fields.
    @State private var captured: [LeadRecord] = []
    @State private var reviewing: LeadRecord?
    @State private var captureError: String?
    @State private var hotError: String?
    @State private var pendingCapture: PendingCapture?
    /// What the server did with each capture (by client uuid), once it has said: merged into an
    /// existing lead, or a photo with nothing on it. Missing means a normal capture.
    @State private var outcomes: [UUID: CaptureOutcome] = [:]
    /// The not-a-badge capture whose options are showing.
    @State private var actingOn: LeadRecord?
    /// Captures whose outcome was already asked for, so each is asked once.
    @State private var askedOutcome: Set<UUID> = []

    /// Library import limit per pick: enough for a stack of business cards, small enough to sync.
    static let maxImport = 20

    private enum PendingCapture {
        case photo(String)
        case qr(ParsedBadge)
    }

    enum Phase: Equatable { case preparing, ready, denied, failed(String) }

    private var hasCamera: Bool { source is CameraCaptureSource }

    /// The session's captures that still exist (a pull can fold a duplicate away), newest first.
    private var live: [LeadRecord] { captured.filter { $0.modelContext != nil && !$0.isDeleted } }

    /// People captured this session: a capture the server merged into an earlier lead is the same
    /// person, so it is not counted again.
    private var capturedCount: Int { live.filter { outcome(for: $0) != .merged }.count }
    private var mergedCount: Int { live.filter { outcome(for: $0) == .merged }.count }

    /// What the strip shows for a capture now: a "nothing on it" state ends as soon as the lead has
    /// a contact field, so a capture the rep completed by hand reads as normal again.
    private func outcome(for lead: LeadRecord) -> CaptureOutcome {
        let hasContact = [lead.email, lead.firstName, lead.lastName, lead.company, lead.jobTitle, lead.phoneRaw]
            .contains { !($0?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true) }
        return CaptureOutcome.current(outcomes[lead.clientUUID], localHasContact: hasContact)
    }

    /// Captures that have reached the server and finished extraction, but whose outcome has not
    /// been asked for. Read from the records, so a capture that syncs later (offline at the booth,
    /// or a slow read finished by a background retry) is asked about too.
    private var readyForOutcome: [UUID] {
        live.filter {
            !askedOutcome.contains($0.clientUUID) && $0.status == .synced && $0.serverLeadID != nil
                && $0.extractionState != .pending
        }.map(\.clientUUID)
    }

    var body: some View {
        ZStack {
            preview
            flashOverlay
            VStack(spacing: Theme.Spacing.md) {
                topBar
                Spacer()
                if hasCamera || source is SampleImageCaptureSource { reticle }
                Spacer()
                statusBanner
                recentStrip
                controls
            }
            .padding(.horizontal, Theme.Spacing.lg)
            .padding(.bottom, Theme.Spacing.xl)
            .padding(.top, Theme.Spacing.sm)
        }
        .environment(\.colorScheme, .dark)  // camera controls use a consistent dark palette in either app appearance
        .navigationBarBackButtonHidden(true)
        .toolbar(.hidden, for: .navigationBar)
        .task { await prepare() }
        .onDisappear { source?.stop() }
        .onChange(of: readyForOutcome) { _, ready in
            for client in ready {
                guard let record = live.first(where: { $0.clientUUID == client }) else { continue }
                askedOutcome.insert(client)
                Task { await resolveOutcome(record) }
            }
        }
        .onChange(of: pickerItems) { _, items in
            guard !items.isEmpty else { return }
            Task { await importFromLibrary(items) }
        }
        .confirmationDialog(
            outcomeTitle(actingOn), isPresented: Binding(get: { actingOn != nil }, set: { if !$0 { actingOn = nil } }),
            titleVisibility: .visible, presenting: actingOn
        ) { lead in
            Button("Delete and retake", role: .destructive) { Task { await retake(lead) } }
                .accessibilityIdentifier("capture.outcome.retake")
            Button("Enter details by hand") { reviewing = lead }
                .accessibilityIdentifier("capture.outcome.enter")
            // Not a cancel role: iOS 26 drops the cancel button from a dialog shown as a popover.
            Button("Keep it") { }
                .accessibilityIdentifier("capture.outcome.keep")
        } message: { lead in
            Text(outcome(for: lead) == .unreadable
                 ? "The photo is saved with this lead, marked Needs review. Enter the details by hand, or delete it and take a clearer photo."
                 : "scanme found no name, email, or company in this photo. It is saved as a lead marked Needs review.")
        }
        .sheet(item: $reviewing) { lead in
            NavigationStack { LeadDetailView(lead: lead, presentedAsSheet: true) }
        }
        .alert("Changes not saved", isPresented: Binding(get: { hotError != nil }, set: { if !$0 { hotError = nil } })) {
            Button("OK") { hotError = nil }
        } message: {
            Text(hotError ?? "")
        }
        .alert("Badge not saved", isPresented: Binding(get: { captureError != nil }, set: { if !$0 { captureError = nil } })) {
            if pendingCapture != nil {
                Button("Try again") {
                    // SwiftUI finishes tearing down the dismissed alert a frame or two after this
                    // action. iOS 27 drops a re-presentation requested before then, so a second
                    // failure would show nothing. Wait well past that teardown before retrying, and
                    // keep the shutter off meanwhile so a new shot cannot replace the pending badge.
                    Task {
                        capturing = true
                        try? await Task.sleep(for: .milliseconds(300))
                        capturing = false
                        retryCapture()
                    }
                }
            }
            Button("Cancel", role: .cancel) {
                if case .photo(let path) = pendingCapture { ImageStore.delete(path: path) }
                pendingCapture = nil
            }
        } message: {
            Text(captureError ?? "")
        }
    }

    // MARK: - Preview / viewfinder

    @ViewBuilder
    private var preview: some View {
        if let cam = source as? CameraCaptureSource {
            CameraPreview(session: cam.session).ignoresSafeArea()
        } else {
            simulatedBackground
        }
    }

    @ViewBuilder
    private var simulatedBackground: some View {
        #if DEBUG
        if env.isUITest, ProcessInfo.processInfo.environment["UITEST_CAMERA_BACKGROUND"] == "bright" {
            // Exercise adaptive glass against the brightest possible feed, not just the dark
            // simulator placeholder. This affects only the preview, never the captured badge.
            Color.white.ignoresSafeArea()
        } else {
            defaultSimulatedBackground
        }
        #else
        defaultSimulatedBackground
        #endif
    }

    private var defaultSimulatedBackground: some View {
        LinearGradient(colors: [Color(white: 0.10), Color(white: 0.03)],
                       startPoint: .top, endPoint: .bottom).ignoresSafeArea()
    }

    private var flashOverlay: some View {
        Color.white
            .ignoresSafeArea()
            .opacity(flash ? 0.85 : 0)
            .allowsHitTesting(false)
    }

    /// Animated corner brackets — frames the badge and gives the shot a target. Cosmetic; auto-detect
    /// framing on a live feed is a device-QA follow-up (Wave 2).
    private var reticle: some View {
        GeometryReader { geo in
            let h = min(geo.size.width * 0.82 * 0.64, max(0, geo.size.height))
            let w = h / 0.64
            ZStack {
                // JPEG bundle resources require the extension. Show exactly the fictional
                // badge the simulator shutter captures, aligned with its framing guide.
                if source is SampleImageCaptureSource, let sample = UIImage(named: "sample_badge.jpg") {
                    Image(uiImage: sample).resizable().scaledToFit()
                        .padding(Theme.Spacing.sm)
                }
                ReticleShape()
                    .stroke(Theme.Palette.cameraAccent.opacity(0.9), style: .init(lineWidth: 3, lineCap: .round))
                    .shadow(color: Theme.Palette.cameraAccent.opacity(0.5), radius: 8)
            }
                .frame(width: w, height: h)
                .position(x: geo.size.width / 2, y: geo.size.height / 2)
                .opacity(phase == .ready ? 1 : 0.3)
                .animation(reduceMotion ? nil : Theme.Motion.standard, value: phase)
        }
        .accessibilityHidden(true)
    }

    // MARK: - Chrome

    private var topBar: some View {
        HStack {
            if !live.isEmpty {
                HStack(spacing: Theme.Spacing.sm) {
                    Image(systemName: "checkmark.circle.fill").font(Theme.Typography.cameraIcon)
                    if dynamicTypeSize.isAccessibilitySize {
                        Text("\(capturedCount)")
                    } else {
                        Text(mergedCount > 0 ? "\(capturedCount) captured · \(mergedCount) merged" : "\(capturedCount) captured")
                    }
                }
                    .font(Theme.Typography.secondary.weight(.semibold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, Theme.Spacing.md)
                    .padding(.vertical, Theme.Spacing.sm)
                    .cameraContentSurface(Capsule())
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel(mergedCount > 0
                        ? "\(capturedCount) captured, \(mergedCount) already captured before and merged"
                        : "\(capturedCount) captured")
                    .accessibilityIdentifier("capture.count")
                    .transition(.scale.combined(with: .opacity))
            }
            Spacer()
            Button("Done") { Haptics.tick(); dismiss() }
                .font(Theme.Typography.heading)
                .cameraControlStyle()
                .accessibilityIdentifier("capture.done")
        }
    }

    @ViewBuilder
    private var statusBanner: some View {
        switch phase {
        case .denied:
            banner("Camera access is off. Turn it on in Settings, or import a photo below.")
        case .failed(let message):
            banner("Couldn't start the camera: \(message). You can still import a photo.")
        case .preparing:
            banner("Preparing camera…")
        case .ready:
            if let progress = importProgress {
                banner("Importing photo \(progress.done) of \(progress.total)…")
                    .accessibilityIdentifier("capture.importProgress")
            } else if let latest = live.first, case let outcome = outcome(for: latest),
                      outcome == .notABadge || outcome == .unreadable {
                banner(outcome == .notABadge
                       ? "That photo doesn't look like a badge. Tap it below to retake or enter details."
                       : "That photo couldn't be read. Tap it below to retake or enter details.")
                    .accessibilityIdentifier("capture.outcomeBanner")
            } else if dynamicTypeSize.isAccessibilitySize {
                if captured.isEmpty { banner(hasCamera ? "Frame the badge" : "Sample badge preview") }
            } else if hasCamera {
                banner("Frame the badge, then tap to capture. Keep scanning — tap Done when you're finished.")
            } else {
                banner("Simulator preview — capture the sample, or import a badge photo.")
            }
        }
    }

    private func banner(_ text: String) -> some View {
        Text(text)
            .font(Theme.Typography.caption)
            .foregroundStyle(.white)
            .multilineTextAlignment(.center)
            .padding(.horizontal, Theme.Spacing.md)
            .padding(.vertical, Theme.Spacing.sm)
            .frame(maxWidth: .infinity)
            .cameraContentSurface(RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
    }

    /// The confirmation strip — the answer to "who did I just scan." Each chip shows the captured
    /// photo and resolves from "Extracting…" to the extracted name as the merge lands.
    @ViewBuilder
    private var recentStrip: some View {
        if dynamicTypeSize.isAccessibilitySize, let latest = live.first {
            Button { open(latest) } label: {
                Text("Review last capture")
                    .font(Theme.Typography.heading)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, minHeight: 28)
            }
            .cameraControlStyle()
            .accessibilityIdentifier("capture.recent.review")
        } else if !live.isEmpty {
            // Compact chips, so a line of several captures shows about three at a time.
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: Theme.Spacing.sm) {
                    ForEach(live) { lead in
                        RecentCaptureChip(lead: lead,
                                          outcome: outcome(for: lead),
                                          onTap: { open(lead) },
                                          onHot: { toggleHot(lead) })
                    }
                }
                .padding(.vertical, Theme.Spacing.xs)
            }
            .frame(height: 124)
            .transition(.opacity)
        }
    }

    /// A chip with nothing on it offers its options; any other opens the lead's review.
    private func open(_ lead: LeadRecord) {
        switch outcome(for: lead) {
        case .notABadge, .unreadable: actingOn = lead
        default: reviewing = lead
        }
    }

    private func outcomeTitle(_ lead: LeadRecord?) -> String {
        guard let lead else { return "" }
        return outcome(for: lead) == .unreadable ? "This photo couldn't be read" : "This doesn't look like a badge"
    }

    private var controls: some View {
        HStack(spacing: Theme.Spacing.xl) {
            // Photo library — the universal path for testing additional layouts in the Simulator.
            // Up to `maxImport` photos at once; each becomes its own capture, in the order picked.
            // `.current` hands over each photo as stored (HEIC, for example). The default asks the
            // picker to convert it to JPEG first. On a slow simulator that conversion kept the
            // picker busy after it closed, the system ended the picker, and the import never
            // finished. The import decodes HEIC itself and saves a downscaled JPEG anyway.
            PhotosPicker(selection: $pickerItems, maxSelectionCount: Self.maxImport, selectionBehavior: .ordered,
                         matching: .images, preferredItemEncoding: .current, photoLibrary: .shared()) {
                ControlIcon(systemName: "photo.on.rectangle")
            }
            .cameraControlStyle()
            .buttonBorderShape(.circle)
            .accessibilityIdentifier("capture.library")
            .accessibilityLabel("Import badge photos from the library")
            .accessibilityHint("Choose up to \(Self.maxImport) photos")
            .disabled(capturing)

            shutter

            // Manual entry — for a badge with no code and no legible print, or a business card.
            NavigationLink { CaptureView(eventID: eventID) } label: {
                ControlIcon(systemName: "keyboard")
            }
            .cameraControlStyle()
            .buttonBorderShape(.circle)
            .accessibilityIdentifier("capture.manual")
            .accessibilityLabel("Enter a lead manually")
        }
    }

    private var shutter: some View {
        Button(action: { Task { await captureFromCamera() } }) {
            ZStack {
                // The photographic shutter remains a familiar solid target. Its dark rim
                // keeps the white rings visible even when the camera is filled by white paper.
                Circle().fill(.black.opacity(0.65)).frame(width: 96, height: 96)
                Circle().fill(.white).frame(width: 74, height: 74)
                Circle().stroke(.white.opacity(0.7), lineWidth: 4).frame(width: 88, height: 88)
                Image(systemName: hasCamera ? "camera.fill" : "sparkles.rectangle.stack")
                    .font(Theme.Typography.cameraIcon).foregroundStyle(.black)
            }
        }
        .accessibilityIdentifier("capture.shutter")
        .accessibilityLabel(hasCamera ? "Capture badge photo" : "Capture the sample badge")
        .disabled(phase != .ready || capturing)
        .opacity(phase == .ready ? 1 : 0.4)
        .scaleEffect(capturing && !reduceMotion ? 0.9 : 1)
        .animation(reduceMotion ? nil : Theme.Motion.pop, value: capturing)
    }

    // MARK: - Actions

    private func prepare() async {
        let s = env.makeCaptureSource()
        source = s
        do {
            try await s.prepare()
            s.start()
            phase = .ready
        } catch CaptureError.denied {
            phase = .denied
        } catch {
            phase = .failed(error.localizedDescription)
        }
    }

    private func captureFromCamera() async {
        guard let source, !capturing else { return }
        capturing = true
        defer { capturing = false }
        do {
            let photo = try await source.capturePhoto()
            addPhotoLead(imageLocalPath: photo.fileURL.path)
        } catch {
            captureError = "Couldn't capture that badge. Please try again."
        }
    }

    /// Import the picked photos one at a time, in order, each as its own capture. A photo that
    /// cannot be read is skipped and counted; a capture this phone cannot save stops the batch, and
    /// its alert offers to try that one again. A photo that does not load within
    /// `env.libraryLoadLimit` stops the batch too, because the photos after it would hang the same
    /// way: the screen then says so instead of staying busy.
    private func importFromLibrary(_ items: [PhotosPickerItem]) async {
        pickerItems = []
        guard !capturing else { return }
        capturing = true
        defer {
            capturing = false
            importProgress = nil
        }
        var unreadable = 0
        for (index, item) in items.enumerated() {
            if items.count > 1 { importProgress = (index + 1, items.count) }
            do {
                guard let data = try await loadFromLibrary(item) else {
                    unreadable += 1
                    continue
                }
                // QR/barcode fast-path (Wave 2): if the badge carries a decodable contact card, parse it
                // on-device and save a complete lead instantly — no upload, no server OCR, no review.
                // Decode off the main actor: for a badge with no barcode (the common photo path) BOTH
                // detectors run over the full image, which would freeze the capture UI on large photos.
                if let parsed = await Task.detached(priority: .userInitiated, operation: { Self.decodeBadge(from: data) }).value {
                    addQRLead(parsed)
                } else {
                    let photo = try ImagePipeline.downscaleJPEGToDisk(data, name: "\(UUID().uuidString).jpg")
                    addPhotoLead(imageLocalPath: photo.fileURL.path)
                }
                if captureError != nil { return }
            } catch is TimedOut {
                let saved = index - unreadable
                captureError = items.count == 1
                    ? "That photo took too long to load. Choose it again, or choose another image."
                    : "A photo took too long to load, so the import stopped. \(saved) of \(items.count) photos were saved. Choose the others again."
                return
            } catch {
                unreadable += 1
            }
        }
        if unreadable > 0 {
            captureError = switch (unreadable, items.count) {
            case (1, 1): "Couldn't read that photo. Choose another image and try again."
            case (let n, let total) where n == total: "Couldn't read those \(total) photos. Choose other images and try again."
            case (let n, let total): "\(n) of \(total) photos couldn't be read. The other \(total - n) were saved."
            }
        }
    }

    /// One photo's bytes from the library, or `TimedOut` after `env.libraryLoadLimit`. A load can
    /// stop answering: in one CI run the system ended the photo picker while it converted a photo,
    /// and `loadTransferable` never returned. It also ignores cancellation, so `withTimeLimit` does
    /// not wait for it.
    private func loadFromLibrary(_ item: PhotosPickerItem) async throws -> Data? {
        let hangs = env.libraryLoadHangs
        return try await withTimeLimit(env.libraryLoadLimit) {
            if hangs { await withUnsafeContinuation { (_: UnsafeContinuation<Void, Never>) in } }
            return try await item.loadTransferable(type: Data.self)
        }
    }

    /// Decode a 1D/2D barcode from image bytes with Vision and parse it. Returns a parsed badge only
    /// when it's *actionable* (a vCard/MECARD/email/tel with a name or address); an opaque attendee id
    /// returns nil so the image falls through to photo OCR instead. Runs on device — testable in the
    /// Simulator by importing a badge photo that contains a QR code (the live camera fast-lane is a
    /// device-QA follow-up).
    private nonisolated static func decodeBadge(from data: Data) -> ParsedBadge? {
        guard let cg = UIImage(data: data)?.cgImage,
              let payload = barcodePayload(in: cg) else { return nil }
        let parsed = BadgePayloadParser.parse(payload)
        return parsed.isActionable ? parsed : nil
    }

    /// First non-empty barcode payload in the image. Vision covers the full symbology set on device,
    /// but its barcode detector is a no-op on the iOS Simulator (returns zero results), so we fall
    /// back to Core Image's QR detector, which works in both. QR is the dominant badge format, so this
    /// keeps the Simulator (and CI) test path honest. A badge with no barcode at all (the normal photo
    /// path) runs both detectors, so this whole routine stays off the main actor and the fallback
    /// downscales first.
    private nonisolated static func barcodePayload(in cg: CGImage) -> String? {
        let request = VNDetectBarcodesRequest()
        request.symbologies = [.qr, .aztec, .pdf417, .dataMatrix, .code128, .code39, .ean13]
        try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([request])
        let nonEmpty: (String) -> Bool = { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
        if let payload = request.results?.compactMap(\.payloadStringValue).first(where: nonEmpty) {
            return payload
        }
        // Bound the fallback's cost: CIDetector over a full-resolution photo is the expensive
        // path, and badge QR codes survive a 2048px downscale easily.
        var image = CIImage(cgImage: cg)
        let maxDim = max(image.extent.width, image.extent.height)
        if maxDim > 2048 {
            let scale = 2048 / maxDim
            image = image.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        }
        let detector = CIDetector(ofType: CIDetectorTypeQRCode, context: nil,
                                  options: [CIDetectorAccuracy: CIDetectorAccuracyHigh])
        return detector?.features(in: image)
            .compactMap { ($0 as? CIQRCodeFeature)?.messageString }
            .first(where: nonEmpty)
    }

    /// Save a complete lead parsed from a badge code — zero server round-trip, zero review.
    private func addQRLead(_ parsed: ParsedBadge) {
        let record = LeadRecord(
            eventID: eventID,
            email: parsed.email,
            firstName: parsed.firstName,
            lastName: parsed.lastName,
            company: parsed.company,
            jobTitle: parsed.jobTitle,
            phoneRaw: parsed.phone,
            sourceType: "qr"
        )
        record.capturedBy = env.session.me?.id
        record.badgeRawPayload = parsed.rawPayload
        record.badgeSymbology = parsed.symbology
        persistCapture(record, retry: .qr(parsed))
    }

    /// Offline-first: persist a photo lead immediately, celebrate, and keep the loop going. Upload +
    /// extraction run in the background (SyncService); the strip reflects the result as it lands.
    private func addPhotoLead(imageLocalPath: String) {
        let record = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: imageLocalPath)
        record.capturedBy = env.session.me?.id
        persistCapture(record, retry: .photo(imageLocalPath))
    }

    private func retryCapture() {
        switch pendingCapture {
        case .photo(let path): addPhotoLead(imageLocalPath: path)
        case .qr(let parsed): addQRLead(parsed)
        case nil: break
        }
    }

    private func persistCapture(_ record: LeadRecord, retry: PendingCapture) {
        guard !sync.sealed else {
            ImageStore.delete(path: record.imageLocalPath)
            return
        }
        context.insert(record)
        do {
            try CapturePersistence.save(context)
        } catch {
            context.delete(record)
            pendingCapture = retry
            captureError = "This badge could not be saved on your iPhone. Free up storage, then try again."
            return
        }
        pendingCapture = nil
        Haptics.capture()
        withAnimation(reduceMotion ? nil : Theme.Motion.pop) {
            captured.insert(record, at: 0)
            flash = true
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.16) {
            withAnimation(reduceMotion ? nil : Theme.Motion.quick) { flash = false }
        }
        // Once it syncs and its read finishes, `readyForOutcome` asks the server what became of it.
        Task { await sync.sync(record) }
    }

    /// Ask the server what became of a synced capture, so the strip can say "Already captured —
    /// merged" or "Not a badge?" instead of showing a second person or a blank "New lead". Reads
    /// only; a failed read leaves the chip as it is.
    private func resolveOutcome(_ record: LeadRecord) async {
        guard record.modelContext != nil, !record.isDeleted, let serverID = record.serverLeadID,
              record.extractionState != .pending else { return }
        let client = record.clientUUID
        let isPhoto = record.imageObjectKey != nil
        guard let lead = try? await env.api.lead(serverID) else { return }
        let status = isPhoto ? try? await env.api.extractionStatus(leadId: serverID) : nil
        let outcome = CaptureOutcome.classify(lead: lead, status: status, localClientUUID: client)
        guard outcome != .saved else { return }
        withAnimation(reduceMotion ? nil : Theme.Motion.standard) { outcomes[client] = outcome }
        if outcome != .merged { Haptics.tick() }
    }

    /// "Delete and retake": remove the capture for the team (the rep chose it), then the shutter
    /// is right there for the next shot.
    private func retake(_ lead: LeadRecord) async {
        let client = lead.clientUUID
        if let message = await sync.deleteLead(lead) {
            hotError = message
            return
        }
        captured.removeAll { $0 === lead }
        outcomes[client] = nil
    }

    private func toggleHot(_ lead: LeadRecord) {
        guard !sync.sealed, !lead.isDeleted else { return }
        do {
            try CapturePersistence.update(lead, in: context) {
                lead.hotFlag.toggle()
                lead.markDirty(.hotFlag)
            }
        } catch {
            hotError = "The hot-lead flag couldn't be saved on this iPhone. It hasn't changed. Check available storage and try again."
            return
        }
        Haptics.tick()
        if lead.pendingEditSync { Task { await sync.syncEdit(lead) } }
    }
}

/// The system supplies this icon's glass surface, padding, and interactive feedback.
private struct ControlIcon: View {
    let systemName: String
    var body: some View {
        Image(systemName: systemName)
            .font(Theme.Typography.cameraIcon)
            .frame(width: 32, height: 32)
    }
}

// MARK: - Recent capture chip

/// One just-captured lead in the confirmation strip: compact, so about three fit across. Resolves
/// live: photo → "Extracting…" → the extracted name (or "Tap to review"); a capture the server
/// merged says so, and a photo with nothing on it asks what to do. One tap opens it; the flame is a
/// one-tap hot toggle.
private struct RecentCaptureChip: View {
    let lead: LeadRecord
    let outcome: CaptureOutcome
    let onTap: () -> Void
    let onHot: () -> Void

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Button(action: onTap) {
                VStack(alignment: .leading, spacing: 2) {
                    thumbnail
                        .padding(.bottom, Theme.Spacing.xxs)
                    Text(title).font(Theme.Typography.caption.weight(.semibold)).lineLimit(1)
                    subtitle
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .accessibilityIdentifier("capture.recent.review")
            Button(action: onHot) {
                Image(systemName: lead.hotFlag ? "flame.fill" : "flame")
                    .font(Theme.Typography.cameraIcon)
                    .foregroundStyle(lead.hotFlag ? Theme.Palette.cameraHot : .white.opacity(0.7))
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .offset(x: Theme.Spacing.sm, y: -Theme.Spacing.sm)
            .accessibilityLabel(lead.hotFlag ? "Unmark hot" : "Mark hot")
            .accessibilityIdentifier("capture.recent.hot")
        }
        .buttonStyle(.plain)
        .padding(Theme.Spacing.sm)
        .frame(width: 128, height: 112, alignment: .topLeading)
        .foregroundStyle(.white)
        .cameraContentSurface(RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
    }

    private var thumbnail: some View {
        Group {
            if let path = lead.imageLocalPath, let img = UIImage(contentsOfFile: path) {
                Image(uiImage: img).resizable().scaledToFill()
            } else {
                Image(systemName: "person.crop.rectangle").font(Theme.Typography.cameraIcon).foregroundStyle(.white.opacity(0.6))
            }
        }
        .frame(width: 40, height: 40)
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.sm, style: .continuous))
    }

    private var title: String {
        if outcome == .notABadge { return "Not a badge?" }
        if outcome == .unreadable { return "Couldn't read" }
        let name = [lead.firstName, lead.lastName].compactMap { $0 }.joined(separator: " ")
        if !name.isEmpty { return name }
        if let email = lead.email, !email.isEmpty { return email }
        return lead.extractionState == .pending ? "Reading badge…" : "New lead"
    }

    @ViewBuilder
    private var subtitle: some View {
        switch outcome {
        case .merged:
            Text("Already captured — merged").font(Theme.Typography.caption).foregroundStyle(.white.opacity(0.8))
                .lineLimit(2).accessibilityIdentifier("capture.recent.merged")
        case .notABadge, .unreadable:
            Text("Tap for options").font(Theme.Typography.caption).foregroundStyle(Theme.Palette.cameraWarning)
                .lineLimit(1)
        case .saved:
            if lead.extractionState == .pending {
                HStack(spacing: 4) {
                    ProgressView().controlSize(.mini).tint(.white)
                    Text("Extracting…").font(Theme.Typography.caption).foregroundStyle(.white.opacity(0.8)).lineLimit(1)
                }
            } else if lead.needsReview {
                Text("Tap to review").font(Theme.Typography.caption).foregroundStyle(Theme.Palette.cameraWarning).lineLimit(1)
            } else if let company = lead.company, !company.isEmpty {
                Text(company).font(Theme.Typography.caption).foregroundStyle(.white.opacity(0.8)).lineLimit(1)
            } else {
                Text("Saved").font(Theme.Typography.caption).foregroundStyle(Theme.Palette.cameraSuccess)
            }
        }
    }
}

/// Four rounded corner brackets (a classic scan reticle), drawn as one stroked path.
private struct ReticleShape: Shape {
    // Pure geometry: Shape can request a path outside the UI's main actor.
    nonisolated func path(in rect: CGRect) -> Path {
        var p = Path()
        let c = min(rect.width, rect.height) * 0.22   // corner arm length
        let r: CGFloat = 14                            // corner radius
        // top-left
        p.move(to: CGPoint(x: rect.minX, y: rect.minY + c))
        p.addLine(to: CGPoint(x: rect.minX, y: rect.minY + r))
        p.addQuadCurve(to: CGPoint(x: rect.minX + r, y: rect.minY), control: CGPoint(x: rect.minX, y: rect.minY))
        p.addLine(to: CGPoint(x: rect.minX + c, y: rect.minY))
        // top-right
        p.move(to: CGPoint(x: rect.maxX - c, y: rect.minY))
        p.addLine(to: CGPoint(x: rect.maxX - r, y: rect.minY))
        p.addQuadCurve(to: CGPoint(x: rect.maxX, y: rect.minY + r), control: CGPoint(x: rect.maxX, y: rect.minY))
        p.addLine(to: CGPoint(x: rect.maxX, y: rect.minY + c))
        // bottom-right
        p.move(to: CGPoint(x: rect.maxX, y: rect.maxY - c))
        p.addLine(to: CGPoint(x: rect.maxX, y: rect.maxY - r))
        p.addQuadCurve(to: CGPoint(x: rect.maxX - r, y: rect.maxY), control: CGPoint(x: rect.maxX, y: rect.maxY))
        p.addLine(to: CGPoint(x: rect.maxX - c, y: rect.maxY))
        // bottom-left
        p.move(to: CGPoint(x: rect.minX + c, y: rect.maxY))
        p.addLine(to: CGPoint(x: rect.minX + r, y: rect.maxY))
        p.addQuadCurve(to: CGPoint(x: rect.minX, y: rect.maxY - r), control: CGPoint(x: rect.minX, y: rect.maxY))
        p.addLine(to: CGPoint(x: rect.minX, y: rect.maxY - c))
        return p
    }
}
