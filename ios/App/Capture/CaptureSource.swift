import Foundation
import UIKit

/// A captured badge/card photo: a downscaled JPEG already written to disk, ready for a
/// file-backed upload. (File-backed so bytes never sit in memory and survive a retry.)
struct CapturedPhoto: Sendable {
    let fileURL: URL
    let pixelWidth: Int
    let pixelHeight: Int
    let byteCount: Int
}

enum CaptureError: Error { case noCamera, cannotConfigure, denied, captureFailed }

/// The capture surface the UI depends on. The real `CameraCaptureSource` (AVFoundation) runs on
/// device; `SampleImageCaptureSource` stands in for the Simulator/XCUITest (no camera there) —
/// the same seam pattern as `ScanmeAPI`/`FakeAPI`, so the photo flow is CI-testable.
@MainActor
protocol CaptureSource: AnyObject {
    func prepare() async throws
    func start()
    func stop()
    func capturePhoto() async throws -> CapturedPhoto
}

/// Stable on-disk home for captured JPEGs — Application Support, NOT `temporaryDirectory`
/// (which the OS can purge), so an offline-captured lead's image is still there when the
/// SyncService drains it later.
enum ImageStore {
    static let directory: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        let dir = base.appendingPathComponent("CapturedImages", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }()

    static func write(_ data: Data, name: String) throws -> URL {
        let url = directory.appendingPathComponent(name)
        try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        return url
    }

    static func delete(path: String?) {
        guard let path else { return }
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: path))
    }
}

enum ImagePipeline {
    /// Downscale to a max long edge, JPEG-encode, and write to the ImageStore. ~2576px matches
    /// the high-res model tier; the server downscales further to the model's native resolution.
    static func downscaleJPEGToDisk(
        _ data: Data, name: String, maxLongEdge: CGFloat = 2576, quality: CGFloat = 0.8
    ) throws -> CapturedPhoto {
        guard let image = UIImage(data: data) else { throw CaptureError.captureFailed }
        let scaled = downscale(image, maxLongEdge: maxLongEdge)
        guard let jpeg = scaled.jpegData(compressionQuality: quality) else {
            throw CaptureError.captureFailed
        }
        let url = try ImageStore.write(jpeg, name: name)
        return CapturedPhoto(
            fileURL: url,
            pixelWidth: Int(scaled.size.width), pixelHeight: Int(scaled.size.height),
            byteCount: jpeg.count
        )
    }

    private static func downscale(_ image: UIImage, maxLongEdge: CGFloat) -> UIImage {
        let longEdge = max(image.size.width, image.size.height)
        guard longEdge > maxLongEdge else { return image }
        let factor = maxLongEdge / longEdge
        let size = CGSize(width: image.size.width * factor, height: image.size.height * factor)
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1  // render at 1x so pixel size == point size
        return UIGraphicsImageRenderer(size: size, format: format).image { _ in
            image.draw(in: CGRect(origin: .zero, size: size))
        }
    }
}
