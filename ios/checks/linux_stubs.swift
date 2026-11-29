// Stand-ins for the Apple-only types OnSiteModel.swift touches, so the model can be type-checked
// off a Mac (see ios/checks/README.md). They do nothing; only their shapes matter.
import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

struct Color: Equatable { var hex: UInt = 0; init() {}; init(hex: UInt) { self.hex = hex } }
enum Palette {
    static let redDark = Color(), blue = Color(), slateBlue = Color(), amberInk = Color(), muted = Color(), green = Color()
    static let redSoft = Color(), blueSoft = Color(), amberSoft = Color(), fill = Color(), greenSoft = Color()
}
struct Animation { static let snappy = Animation() }
@discardableResult func withAnimation<T>(_ animation: Animation? = nil, _ body: () throws -> T) rethrows -> T { try body() }

// A picture is its file's bytes here, so the model check can send a real sample photo through the model.
final class UIImage {
    var size = CGSize(width: 1, height: 1)
    var bytes: Data?
    static var drawn: UIImage?
    init() {}
    init?(contentsOfFile path: String) {
        guard let data = FileManager.default.contents(atPath: path) else { return nil }
        bytes = data
    }
    func jpegData(compressionQuality: CGFloat) -> Data? { bytes }
    func draw(in rect: CGRect) { UIImage.drawn = self }
}
final class UIGraphicsImageRendererFormat { var scale: CGFloat = 1 }
struct UIGraphicsImageRenderer {
    init(size: CGSize, format: UIGraphicsImageRendererFormat) {}
    /// Hands on the picture that was drawn into it, unchanged.
    func image(_ actions: (Any) -> Void) -> UIImage {
        UIImage.drawn = nil
        actions(0)
        return UIImage.drawn ?? UIImage()
    }
}

final class AVAudioPlayer {
    var volume: Float = 1
    var duration: Double = 0
    var isPlaying: Bool { false }
    init(data: Data) throws {}
    func play() -> Bool { true }
    func stop() {}
}
final class AVAudioSession {
    struct Category { static let playback = Category() }
    struct Mode { static let `default` = Mode() }
    struct Options: OptionSet { let rawValue: Int; static let mixWithOthers = Options(rawValue: 1) }
    struct Port { struct Kind { let rawValue = "" }; let portType = Kind() }
    struct Route { let outputs: [Port] = [] }
    static func sharedInstance() -> AVAudioSession { AVAudioSession() }
    func setCategory(_ category: Category, mode: Mode, options: Options) throws {}
    func setActive(_ active: Bool) throws {}
    var currentRoute: Route { Route() }
}

final class StreamPlayer {
    init() {}
    func play(_ request: URLRequest, started: @escaping () -> Void, finished: @escaping () -> Void) {}
    func stop() {}
}

final class Listener {
    var onHearing: ((Bool) -> Void)?
    var onPiece: ((Data, Float) -> Void)?
    var onLevel: ((Float) -> Void)?
    static func permission() async -> Bool { true }
    func start() throws {}
    func stop() {}
}

struct ClientQAResult {
    var payload: [String: Any] { [:] }
    var hintLine: String? { nil }
}
enum ClientQA { static func evaluate(_ image: UIImage) -> ClientQAResult? { nil } }
