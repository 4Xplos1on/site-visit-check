import AVFoundation
import CoreImage
import SwiftUI
import UIKit

/// The real back camera: live preview, still photos, and optional live-mode frame sampling.
/// On the simulator, or without permission, `available` stays false and the drawn scene is shown instead.
final class CameraController: NSObject, ObservableObject, AVCapturePhotoCaptureDelegate, AVCaptureVideoDataOutputSampleBufferDelegate {
    let session = AVCaptureSession()
    @Published var available = false
    /// The flash for the next photos: off, automatic or always on. Kept across visits.
    @Published var flash: AVCaptureDevice.FlashMode = AVCaptureDevice.FlashMode(rawValue: UserDefaults.standard.integer(forKey: "flashMode")) ?? .off {
        didSet { UserDefaults.standard.set(flash.rawValue, forKey: "flashMode") }
    }

    /// Off, then automatic, then on.
    func nextFlash() {
        switch flash {
        case .off: flash = .auto
        case .auto: flash = .on
        default: flash = .off
        }
    }

    /// Called on the main queue with the sharpest steady candidate frame from each live-scan window.
    var onCandidateFrame: (@MainActor (UIImage, ClientQAResult) -> Void)?
    /// Called on the main queue with instant on-device feedback (focusing, too dark, heavy glare).
    var onLiveLocalHint: (@MainActor (String) -> Void)?

    private let output = AVCapturePhotoOutput()
    private let videoOutput = AVCaptureVideoDataOutput()
    private let queue = DispatchQueue(label: "sitevisit.camera")
    private let videoQueue = DispatchQueue(label: "sitevisit.camera.video", qos: .userInitiated)
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false])
    private var cameraDevice: AVCaptureDevice?
    private var configured = false
    private var onPhoto: ((UIImage) -> Void)?

    // Live-mode rolling clearest-frame state (accessed only on `videoQueue`).
    private var liveScanning = false
    private var lastSampleTime: CFAbsoluteTime = 0
    private var windowStartTime: CFAbsoluteTime = 0
    private var bestFrame: UIImage?
    private var bestQA: ClientQAResult?
    private var bestScore: Double = -Double.greatestFiniteMagnitude
    private var bestFingerprint: [UInt8]?
    private var lastSentFingerprint: [UInt8]?
    private var lastSentTime: CFAbsoluteTime = 0
    private var captureHoldUntil: CFAbsoluteTime = 0

    func start() {
        #if targetEnvironment(simulator)
        return
        #else
        AVCaptureDevice.requestAccess(for: .video) { [weak self] granted in
            guard let self, granted else { return }
            self.queue.async {
                self.configure()
                guard self.configured else { return }
                if !self.session.isRunning { self.session.startRunning() }
                DispatchQueue.main.async { self.available = true }
            }
        }
        #endif
    }

    func stop() {
        setLiveScanning(false)
        queue.async { [weak self] in
            guard let self, self.session.isRunning else { return }
            self.session.stopRunning()
        }
    }

    /// Enables or pauses on-device clearest-frame picking for Live Mode (zero CPU work while off).
    func setLiveScanning(_ enabled: Bool) {
        videoQueue.async { [weak self] in
            guard let self else { return }
            self.liveScanning = enabled
            self.bestFrame = nil
            self.bestQA = nil
            self.bestScore = -Double.greatestFiniteMagnitude
            self.bestFingerprint = nil
            self.windowStartTime = 0
            if !enabled {
                self.lastSentFingerprint = nil
                self.captureHoldUntil = 0
            }
        }
    }

    /// Suppresses immediate re-triggering on the exact same scene after an auto-capture fires.
    func markSceneCaptured(holdSeconds: Double = 3.5) {
        videoQueue.async { [weak self] in
            guard let self else { return }
            self.captureHoldUntil = CFAbsoluteTimeGetCurrent() + holdSeconds
            self.bestFrame = nil
            self.bestQA = nil
            self.bestScore = -Double.greatestFiniteMagnitude
            self.bestFingerprint = nil
            self.windowStartTime = 0
        }
    }

    /// Takes a still. Calls back on the main queue; does nothing when the camera is not available.
    func capture(_ done: @escaping (UIImage) -> Void) {
        guard available else { return }
        onPhoto = done
        let wanted = flash
        queue.async { [weak self] in
            guard let self else { return }
            let settings = AVCapturePhotoSettings()
            // Only a mode this camera has: the front camera or an iPad may have no flash at all.
            if self.output.supportedFlashModes.contains(wanted) { settings.flashMode = wanted }
            self.output.capturePhoto(with: settings, delegate: self)
        }
    }

    func photoOutput(_ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?) {
        guard let data = photo.fileDataRepresentation(), let image = UIImage(data: data) else { return }
        DispatchQueue.main.async { [weak self] in
            self?.onPhoto?(image)
            self?.onPhoto = nil
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard liveScanning else { return }
        let now = CFAbsoluteTimeGetCurrent()
        // Evaluate at ~4 FPS to keep CPU/battery low while still catching steady peaks.
        guard now - lastSampleTime >= 0.25 else { return }
        lastSampleTime = now
        if windowStartTime == 0 { windowStartTime = now }

        if let dev = cameraDevice, dev.isAdjustingFocus || dev.isAdjustingExposure {
            if now - windowStartTime >= 1.1 && bestFrame == nil {
                windowStartTime = now
                DispatchQueue.main.async { [weak self] in
                    MainActor.assumeIsolated { self?.onLiveLocalHint?("Focusing — hold steady") }
                }
            }
            return
        }

        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
        let extent = ciImage.extent
        let maxDim = max(extent.width, extent.height)
        guard maxDim > 0 else { return }
        let scale = min(1.0, 448.0 / maxDim)
        let scaled = scale < 1.0 ? ciImage.transformed(by: CGAffineTransform(scaleX: scale, y: scale)) : ciImage
        guard let cgImage = ciContext.createCGImage(scaled, from: scaled.extent) else { return }
        let frame = UIImage(cgImage: cgImage)
        guard let qa = ClientQA.evaluate(frame) else { return }

        // Pick the sharpest, best-lit, lowest-glare frame across this ~1 s rolling window.
        var score = qa.lapVar - (qa.glareRatio * 1200.0)
        if qa.meanLum < 58.0 { score -= (58.0 - qa.meanLum) * 15.0 }
        if score > bestScore {
            bestScore = score
            bestFrame = frame
            bestQA = qa
            bestFingerprint = Self.lumaFingerprint(cgImage)
        }

        guard now - windowStartTime >= 1.0 else { return }
        let winner = bestFrame
        let winnerQA = bestQA
        let winnerFP = bestFingerprint
        bestFrame = nil
        bestQA = nil
        bestScore = -Double.greatestFiniteMagnitude
        bestFingerprint = nil
        windowStartTime = now

        guard let winner, let winnerQA else { return }
        // Recall-first local pre-filter: only skip true pitch-black or extreme whiteout locally
        // so dim basements and white cabinets still reach the gate.
        if winnerQA.meanLum < 18.0 {
            DispatchQueue.main.async { [weak self] in
                MainActor.assumeIsolated { self?.onLiveLocalHint?("Too dark — turn on a light") }
            }
            return
        }
        if winnerQA.glareRatio > 0.70 {
            DispatchQueue.main.async { [weak self] in
                MainActor.assumeIsolated { self?.onLiveLocalHint?("Heavy glare — tilt slightly") }
            }
            return
        }

        // Skip duplicate cloud gate calls when the viewfinder hasn't moved to a new scene.
        if let prev = lastSentFingerprint, let curr = winnerFP {
            let mad = Self.meanAbsDiff(prev, curr)
            if now < captureHoldUntil && mad < 15.0 { return }
            if mad < 6.0 && (now - lastSentTime) < 3.5 { return }
        } else if now < captureHoldUntil {
            return
        }

        lastSentFingerprint = winnerFP
        lastSentTime = now
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated { self?.onCandidateFrame?(winner, winnerQA) }
        }
    }

    private static func lumaFingerprint(_ cgImage: CGImage) -> [UInt8]? {
        let side = 16
        var pixels = [UInt8](repeating: 0, count: side * side)
        guard let ctx = CGContext(
            data: &pixels,
            width: side,
            height: side,
            bitsPerComponent: 8,
            bytesPerRow: side,
            space: CGColorSpaceCreateDeviceGray(),
            bitmapInfo: CGImageAlphaInfo.none.rawValue
        ) else {
            return nil
        }
        ctx.interpolationQuality = .low
        ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: side, height: side))
        return pixels
    }

    private static func meanAbsDiff(_ a: [UInt8], _ b: [UInt8]) -> Double {
        let count = min(a.count, b.count)
        guard count > 0 else { return 255.0 }
        var total = 0
        for i in 0..<count {
            total += abs(Int(a[i]) - Int(b[i]))
        }
        return Double(total) / Double(count)
    }

    private func configure() {
        guard !configured else { return }
        guard let device = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
              let input = try? AVCaptureDeviceInput(device: device) else { return }
        cameraDevice = device
        session.beginConfiguration()
        // The camera must leave the app's audio setup alone: listening owns the microphone.
        session.automaticallyConfiguresApplicationAudioSession = false
        session.sessionPreset = .photo
        if session.canAddInput(input) { session.addInput(input) }
        if session.canAddOutput(output) { session.addOutput(output) }
        videoOutput.alwaysDiscardsLateVideoFrames = true
        videoOutput.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        videoOutput.setSampleBufferDelegate(self, queue: videoQueue)
        if session.canAddOutput(videoOutput) {
            session.addOutput(videoOutput)
            if let conn = videoOutput.connection(with: .video), conn.isVideoRotationAngleSupported(90) {
                conn.videoRotationAngle = 90
            }
        }
        session.commitConfiguration()
        configured = !session.inputs.isEmpty
    }
}

struct CameraPreview: UIViewRepresentable {
    let session: AVCaptureSession

    final class PreviewView: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var previewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
    }

    func makeUIView(context: Context) -> PreviewView {
        let view = PreviewView()
        view.backgroundColor = .black
        view.previewLayer.session = session
        view.previewLayer.videoGravity = .resizeAspectFill
        return view
    }

    func updateUIView(_ uiView: PreviewView, context: Context) {}
}

/// A photo of this visit. Only ever a photo really taken; a plain tile when the image is missing (simulator).
struct ShotImage: View {
    let image: UIImage?
    var dark = false

    var body: some View {
        if let image {
            Color.black
                .overlay(Image(uiImage: image).resizable().scaledToFill())
                .clipped()
        } else {
            (dark ? Color(hex: 0x24262B) : Palette.fillStrong)
                .overlay(Image(systemName: "photo").font(.system(size: 14)).foregroundStyle(dark ? .white.opacity(0.5) : Palette.faint))
        }
    }
}

/// Shown instead of the live view when there is no camera (simulator) or no permission.
struct CameraUnavailable: View {
    var body: some View {
        ZStack {
            Color(hex: 0x101114)
            VStack(spacing: 8) {
                Image(systemName: "camera")
                    .font(.system(size: 26, weight: .medium))
                Text("No camera here")
                    .font(.geist(17, .semibold))
                Text("Run on a phone and allow camera access.")
                    .font(.geist(14))
                    .opacity(0.7)
            }
            .foregroundStyle(.white.opacity(0.8))
            .offset(y: -120)
        }
    }
}

// MARK: - Icons drawn here (not system symbols)

struct CloseGlyph: View {
    var size: CGFloat = 15
    var body: some View {
        Path { p in
            p.move(to: .zero); p.addLine(to: CGPoint(x: size, y: size))
            p.move(to: CGPoint(x: size, y: 0)); p.addLine(to: CGPoint(x: 0, y: size))
        }
        .stroke(.white, style: StrokeStyle(lineWidth: 2.2, lineCap: .round))
        .frame(width: size, height: size)
    }
}

struct ChevronDownGlyph: View {
    var size: CGFloat = 10
    var body: some View {
        Path { p in
            p.move(to: CGPoint(x: 0, y: size * 0.25))
            p.addLine(to: CGPoint(x: size / 2, y: size * 0.75))
            p.addLine(to: CGPoint(x: size, y: size * 0.25))
        }
        .stroke(.white, style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round))
        .frame(width: size, height: size)
    }
}

/// The voice assistant's mark: five bars that move while it is on and rest as a flat line while it is off.
struct VoiceGlyph: View {
    let on: Bool
    /// The bars move only while the agent is speaking; otherwise they rest.
    var speaking = false
    private let rest: [CGFloat] = [0.38, 0.72, 1.0, 0.6, 0.32]

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: !speaking)) { context in
            let t = context.date.timeIntervalSinceReferenceDate
            HStack(alignment: .center, spacing: 2.5) {
                ForEach(0..<5, id: \.self) { i in
                    let wave = 0.5 + 0.5 * sin(t * 9 + Double(i) * 1.3)
                    Capsule()
                        .fill(.white)
                        .frame(width: 3, height: speaking ? max(4, 20 * rest[i] * CGFloat(0.35 + 0.65 * wave)) : (on ? 9 * rest[i] + 3 : 18 * rest[i]))
                        .opacity(on ? 1 : 0.75)
                }
            }
            .frame(width: 26, height: 22)
        }
    }
}

/// A voice graph driven by real loudness: one bar per recent moment of the microphone.
struct VoiceBars: View {
    let levels: [CGFloat]
    var color: Color = .white
    var height: CGFloat = 18

    var body: some View {
        HStack(alignment: .center, spacing: 2.5) {
            ForEach(Array(levels.enumerated()), id: \.offset) { _, level in
                Capsule()
                    .fill(color)
                    .frame(width: 3, height: 3 + (height - 3) * min(max(level, 0), 1))
            }
        }
        .frame(height: height)
        .animation(.linear(duration: 0.08), value: levels)
        .accessibilityLabel("Listening")
    }
}

struct VoiceButton: View {
    let on: Bool
    var speaking = false

    var body: some View {
        HStack(spacing: 8) {
            VoiceGlyph(on: on, speaking: on && speaking)
            if on {
                Text("Agent").font(.geist(14, .semibold)).foregroundStyle(.white)
            }
        }
        .padding(.horizontal, on ? 14 : 9)
        .frame(minWidth: 48)
        .frame(height: 48)
        .glass(in: Capsule(), tint: on ? Palette.blue : nil)
        .overlay {
            // Off: a line through the mark.
            if !on {
                Capsule().fill(.white).frame(width: 30, height: 2.2).rotationEffect(.degrees(-38))
                    .overlay(Capsule().stroke(.black.opacity(0.35), lineWidth: 1).frame(width: 30, height: 2.2).rotationEffect(.degrees(-38)))
            }
        }
    }
}
