import ScanmeKit
import SwiftData
import SwiftUI

/// Photo capture (M1 §9.2/§15): frame a badge/business card, shoot, and save a `photo` lead
/// immediately + offline. The image uploads and Claude extraction fills the fields in the
/// background (SyncService), so the rep is never blocked. On the Simulator/CI the capture
/// source is the bundled sample badge (no camera there).
struct BadgeCaptureView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.modelContext) private var context
    @Environment(\.dismiss) private var dismiss

    @State private var source: (any CaptureSource)?
    @State private var phase: Phase = .preparing
    @State private var capturing = false

    enum Phase: Equatable { case preparing, ready, denied, failed(String) }

    var body: some View {
        ZStack {
            preview
            VStack(spacing: Theme.Spacing.md) {
                Spacer()
                statusBanner
                shutter
            }
            .padding(.bottom, Theme.Spacing.xl)
        }
        .navigationTitle("Scan a badge")
        .navigationBarTitleDisplayMode(.inline)
        .task { await prepare() }
        .onDisappear { source?.stop() }
    }

    @ViewBuilder
    private var preview: some View {
        if let cam = source as? CameraCaptureSource {
            CameraPreview(session: cam.session).ignoresSafeArea()
        } else {
            // Simulator / UI test: show the bundled sample badge as a stand-in viewfinder.
            ZStack {
                Color.black.ignoresSafeArea()
                if let img = UIImage(named: "sample_badge") {
                    Image(uiImage: img).resizable().scaledToFit().padding(Theme.Spacing.lg)
                        .accessibilityHidden(true)  // decorative viewfinder stand-in
                }
            }
        }
    }

    @ViewBuilder
    private var statusBanner: some View {
        switch phase {
        case .denied:
            banner("Camera access is off. Enable it in Settings, or go back and enter the lead manually.")
        case .failed(let message):
            banner("Couldn't start the camera: \(message)")
        case .preparing:
            banner("Preparing camera…")
        case .ready:
            if source is CameraCaptureSource {
                banner("Frame the badge or business card, then tap to capture.")
            } else {
                banner("Simulator — tap to capture the bundled sample badge.")
            }
        }
    }

    private func banner(_ text: String) -> some View {
        Text(text)
            .font(Theme.Typography.caption)
            .foregroundStyle(.white)
            .multilineTextAlignment(.center)
            .padding(Theme.Spacing.sm)
            .background(.black.opacity(0.45), in: RoundedRectangle(cornerRadius: Theme.Radius.sm))
            .padding(.horizontal, Theme.Spacing.lg)
    }

    private var shutter: some View {
        Button(action: { Task { await capture() } }) {
            Image(systemName: "camera.fill")
                .font(.title)
                .foregroundStyle(.black)
                .frame(width: 76, height: 76)
                .background(.white, in: Circle())
                .overlay(Circle().stroke(.white.opacity(0.6), lineWidth: 4).padding(-6))
        }
        .accessibilityIdentifier("capture.shutter")
        .accessibilityLabel("Capture badge photo")
        .disabled(phase != .ready || capturing)
        .opacity(phase == .ready ? 1 : 0.4)
    }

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
            phase = .failed("\(error)")
        }
    }

    /// Offline-first: persist a photo lead + dismiss immediately; upload + extraction run after.
    private func capture() async {
        guard let source, !capturing else { return }
        capturing = true
        defer { capturing = false }
        do {
            let photo = try await source.capturePhoto()
            let record = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: photo.fileURL.path)
            context.insert(record)
            try? context.save()
            dismiss()
            Task { await sync.sync(record) }
        } catch {
            phase = .failed("\(error)")
        }
    }
}
