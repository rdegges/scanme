import AVFoundation
import SwiftUI
import UIKit

/// Real camera capture (device only — AVCaptureSession is unsupported in the Simulator).
/// Captures a full-res JPEG via AVCapturePhotoOutput, then downscales through ImagePipeline.
/// NOTE: compiles + is wired identically to the fake source, but the live-camera path needs
/// on-device QA (it cannot run in the Simulator / CI). v1 runs session control on the main
/// actor for simplicity; moving start/stop off-main is a device-QA follow-up.
@MainActor
final class CameraCaptureSource: NSObject, CaptureSource {
    let session = AVCaptureSession()
    private let output = AVCapturePhotoOutput()
    private var configured = false
    private var activeDelegate: PhotoCaptureDelegate?  // retained across the async capture

    func prepare() async throws {
        try await requestAccess()
        try configure()
    }

    private func requestAccess() async throws {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized: return
        case .notDetermined:
            if await AVCaptureDevice.requestAccess(for: .video) { return }
            throw CaptureError.denied
        default: throw CaptureError.denied
        }
    }

    private func configure() throws {
        guard !configured else { return }
        session.beginConfiguration()
        session.sessionPreset = .photo
        guard let device = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
              let input = try? AVCaptureDeviceInput(device: device), session.canAddInput(input) else {
            session.commitConfiguration()
            throw CaptureError.noCamera
        }
        session.addInput(input)
        guard session.canAddOutput(output) else {
            session.commitConfiguration()
            throw CaptureError.cannotConfigure
        }
        session.addOutput(output)
        output.maxPhotoQualityPrioritization = .quality
        session.commitConfiguration()
        configured = true
    }

    func start() { if !session.isRunning { session.startRunning() } }
    func stop() { if session.isRunning { session.stopRunning() } }

    func capturePhoto() async throws -> CapturedPhoto {
        let data: Data = try await withCheckedThrowingContinuation { cont in
            let settings = AVCapturePhotoSettings(format: [AVVideoCodecKey: AVVideoCodecType.jpeg])
            settings.photoQualityPrioritization = .quality
            let delegate = PhotoCaptureDelegate { cont.resume(with: $0) }
            activeDelegate = delegate  // hold it until the callback fires
            output.capturePhoto(with: settings, delegate: delegate)
        }
        return try ImagePipeline.downscaleJPEGToDisk(data, name: "\(UUID().uuidString).jpg")
    }
}

/// AVFoundation invokes the delegate on its own queue, so this type is `nonisolated` (the app
/// target otherwise defaults to main-actor isolation). The completion is `@Sendable`; it just
/// resumes the awaiting continuation.
nonisolated final class PhotoCaptureDelegate: NSObject, AVCapturePhotoCaptureDelegate {
    private let completion: @Sendable (Result<Data, Error>) -> Void

    init(completion: @escaping @Sendable (Result<Data, Error>) -> Void) {
        self.completion = completion
        super.init()
    }

    func photoOutput(
        _ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?
    ) {
        if let error { completion(.failure(error)); return }
        guard let data = photo.fileDataRepresentation() else {
            completion(.failure(CaptureError.captureFailed)); return
        }
        completion(.success(data))
    }
}

/// Layer-backed live camera preview. Only used with `CameraCaptureSource` on device.
struct CameraPreview: UIViewRepresentable {
    let session: AVCaptureSession

    func makeUIView(context: Context) -> PreviewView {
        let v = PreviewView()
        v.videoPreviewLayer.session = session
        v.videoPreviewLayer.videoGravity = .resizeAspectFill
        return v
    }

    func updateUIView(_ uiView: PreviewView, context: Context) {}

    final class PreviewView: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var videoPreviewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
    }
}
