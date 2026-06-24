import Foundation
import UIKit

/// Fake capture source for the Simulator + XCUITest (no camera there). It "photographs" a
/// bundled sample badge and runs it through the SAME `ImagePipeline`, so the capture → encode →
/// disk → upload path is exercised end-to-end with zero camera hardware.
@MainActor
final class SampleImageCaptureSource: CaptureSource {
    private let sampleName: String

    init(sampleName: String = "sample_badge") { self.sampleName = sampleName }

    func prepare() async throws {}
    func start() {}
    func stop() {}

    func capturePhoto() async throws -> CapturedPhoto {
        guard let url = Bundle.main.url(forResource: sampleName, withExtension: "jpg"),
              let data = try? Data(contentsOf: url) else {
            throw CaptureError.captureFailed
        }
        return try ImagePipeline.downscaleJPEGToDisk(data, name: "\(UUID().uuidString).jpg")
    }
}
