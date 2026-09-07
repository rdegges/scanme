import ImageIO
import ScanmeKit
import SwiftUI
import UIKit

/// Originals captured here work offline; teammates' originals are fetched through the authenticated
/// API and held only in memory. No public read URL, URLCache entry, or unprotected file cache.
struct LeadCapturePhoto: View {
    let lead: LeadRecord
    let onOpen: (UIImage) -> Void
    @Environment(AppEnvironment.self) private var env
    @State private var image: UIImage?
    @State private var loading = true
    @State private var error: String?
    @State private var attempt = 0

    var body: some View {
        Section {
            if let image {
                Button { onOpen(image) } label: {
                    HStack(spacing: Theme.Spacing.md) {
                        Image(uiImage: image).resizable().scaledToFit()
                            .frame(width: 64, height: 80)
                            .accessibilityHidden(true)
                        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                            Text("View captured photo").font(Theme.Typography.body.weight(.semibold))
                            Text("Check the original badge details").font(Theme.Typography.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer(minLength: 0)
                        Image(systemName: "arrow.up.left.and.arrow.down.right").accessibilityHidden(true)
                    }
                    .frame(minHeight: 80)
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("lead.photo.open")
            } else if loading {
                ProgressView("Loading captured photo…")
            } else {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    Label("Photo unavailable", systemImage: "photo.badge.exclamationmark")
                    Text(error ?? "The original photo could not be loaded.")
                        .font(Theme.Typography.caption).foregroundStyle(.secondary)
                    Button("Try again") { attempt += 1 }
                        .accessibilityIdentifier("lead.photo.retry")
                }
                .accessibilityIdentifier("lead.photo.unavailable")
            }
        } header: {
            Text("Captured photo")
        }
        .task(id: "\(lead.serverLeadID?.uuidString ?? "local")-\(attempt)") { await load() }
    }

    @MainActor
    private func load() async {
        loading = true
        error = nil
        defer { loading = false }
        var useLocal = true
        #if DEBUG
        useLocal = !(ProcessInfo.processInfo.environment["UITEST"] == "1"
                     && ProcessInfo.processInfo.environment["UITEST_REMOTE_PHOTOS"] == "1")
        #endif
        if useLocal, let path = lead.imageLocalPath, let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
           let decoded = Self.decode(data) {
            image = decoded
            return
        }
        guard let id = lead.serverLeadID else {
            error = "The original is missing from this device. It will be available here after a successful upload."
            return
        }
        do {
            let data = try await env.api.leadImage(id)
            try Task.checkCancellation()
            guard !lead.isDeleted, let decoded = Self.decode(data) else {
                error = "This photo format could not be displayed."
                return
            }
            image = decoded
        } catch is CancellationError {
            return
        } catch let failure as APIError where failure.status == 404 {
            error = "No original is available on the server. Older captures may have been deleted after extraction."
        } catch {
            self.error = "Connect to the internet and try again to view the original photo."
        }
    }

    private static func decode(_ data: Data) -> UIImage? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil),
              let thumbnail = CGImageSourceCreateThumbnailAtIndex(source, 0, [
                kCGImageSourceCreateThumbnailFromImageAlways: true,
                kCGImageSourceThumbnailMaxPixelSize: 4096,
                kCGImageSourceCreateThumbnailWithTransform: true,
              ] as CFDictionary) else { return nil }
        return UIImage(cgImage: thumbnail)
    }
}

struct CapturePhotoSelection: Identifiable {
    let id = UUID()
    let image: UIImage
}

struct CapturePhotoViewer: View {
    let image: UIImage
    @Environment(\.dismiss) private var dismiss
    @State private var zoom: CGFloat = 1

    var body: some View {
        NavigationStack {
            ZoomableCapturePhoto(image: image, zoom: $zoom)
                .background(Color(uiColor: .systemBackground))
                .navigationTitle("Captured photo")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .confirmationAction) {
                        Button("Done") { dismiss() }.accessibilityIdentifier("lead.photo.done")
                    }
                    ToolbarItemGroup(placement: .bottomBar) {
                        Spacer()
                        Button("Zoom out", systemImage: "minus.magnifyingglass") { zoom = max(1, zoom - 1) }
                            .disabled(zoom <= 1)
                        Button("Zoom in", systemImage: "plus.magnifyingglass") { zoom = min(6, zoom + 1) }
                            .disabled(zoom >= 6).accessibilityIdentifier("lead.photo.zoomIn")
                        Spacer()
                    }
                }
        }
    }
}

private struct ZoomableCapturePhoto: UIViewRepresentable {
    let image: UIImage
    @Binding var zoom: CGFloat

    func makeCoordinator() -> Coordinator { Coordinator(zoom: $zoom) }
    func makeUIView(context: Context) -> PhotoScrollView {
        let scroll = PhotoScrollView(image: image)
        scroll.delegate = context.coordinator
        return scroll
    }
    func updateUIView(_ scroll: PhotoScrollView, context: Context) {
        if abs(scroll.zoomScale - zoom) > 0.01 { scroll.setZoomScale(zoom, animated: false) }
    }

    final class Coordinator: NSObject, UIScrollViewDelegate {
        let zoom: Binding<CGFloat>
        init(zoom: Binding<CGFloat>) { self.zoom = zoom }
        func viewForZooming(in scrollView: UIScrollView) -> UIView? { (scrollView as? PhotoScrollView)?.photo }
        func scrollViewDidEndZooming(_ scrollView: UIScrollView, with view: UIView?, atScale scale: CGFloat) {
            zoom.wrappedValue = scale
        }
    }

    final class PhotoScrollView: UIScrollView {
        let photo: UIImageView
        private var lastSize: CGSize = .zero
        init(image: UIImage) {
            photo = UIImageView(image: image)
            super.init(frame: .zero)
            minimumZoomScale = 1
            maximumZoomScale = 6
            bouncesZoom = true
            photo.isAccessibilityElement = true
            photo.accessibilityLabel = "Original captured badge photo"
            photo.accessibilityHint = "Pinch to zoom, or use the zoom buttons below."
            addSubview(photo)
        }
        required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }
        override func layoutSubviews() {
            super.layoutSubviews()
            if bounds.size != lastSize, bounds.width > 0, bounds.height > 0, let size = photo.image?.size {
                lastSize = bounds.size
                setZoomScale(1, animated: false)
                let scale = min(bounds.width / size.width, bounds.height / size.height)
                photo.frame = CGRect(origin: .zero, size: CGSize(width: size.width * scale, height: size.height * scale))
                contentSize = photo.frame.size
            }
            photo.center = CGPoint(x: max(contentSize.width, bounds.width) / 2,
                                   y: max(contentSize.height, bounds.height) / 2)
        }
    }
}
