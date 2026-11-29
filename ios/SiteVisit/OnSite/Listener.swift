import AVFoundation

/// Listens with the phone's microphone and cuts the conversation into pieces at the pauses.
/// Each piece (16 kHz mono WAV) is handed over to be written down by the team's speech-to-text
/// relay (`POST /stt/transcribe`, Gemini on the server: any language, about two seconds a piece).
/// No speech recognition runs on the phone and no key lives here.
final class Listener: NSObject {
    /// True while someone is speaking. Main queue.
    var onHearing: ((Bool) -> Void)?
    /// How loud the microphone is right now (0...1, about 25 times a second), for the voice graph. Main queue.
    var onLevel: ((Float) -> Void)?
    /// A finished piece of speech, as a WAV file, and how loud the speech in it was (0...1). Main queue.
    var onPiece: ((Data, Float) -> Void)?

    private let engine = AVAudioEngine()
    private let pcmFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000, channels: 1, interleaved: true)!
    private var converter: AVAudioConverter?
    private let queue = DispatchQueue(label: "sitevisit.listener")
    private var wantsAudio = false

    // Touched only on `queue`.
    private var piece = Data()          // PCM of the piece being spoken
    private var lead = Data()           // the last moments before speech starts, so first syllables are kept
    private var speaking = false
    private var silence: Double = 0     // seconds of quiet at the end of the piece
    private var floor: Float = 0.004    // background level, learned while nobody speaks
    private var buffers = 0
    private var loudSum: Float = 0     // loudness of the speech in the current piece
    private var loudCount = 0

    private let bytesPerSecond = 32_000.0
    // Small pieces, so the words come back quickly: a short pause ends a piece, and someone who keeps
    // talking is cut at the next tiny gap after 1.8 seconds (4.5 at the very most).
    // (Until 29 Nov 10:50 the limits were 2.2 and 6 s. The phone's log from a loud room showed piece after
    // piece of 6.1 s: the gaps between words were never under the fixed quiet level, so every piece ran to the
    // limit and the words came back up to nine seconds late. See `dip` in `take`.)
    private let endPause = 0.4
    private let shortGap = 0.2
    private let shortest = 0.5
    private let soft = 1.8
    private let longest = 4.5

    static func permission() async -> Bool {
        await withCheckedContinuation { continuation in
            AVAudioApplication.requestRecordPermission { continuation.resume(returning: $0) }
        }
    }

    func start() throws {
        let audio = AVAudioSession.sharedInstance()
        // The phone's own microphone listens (a Bluetooth headset microphone is far worse for speech to text);
        // spoken hints still go to connected earphones, otherwise to the speaker.
        try audio.setCategory(.playAndRecord, mode: .default, options: [.defaultToSpeaker, .mixWithOthers, .allowBluetoothA2DP])
        try audio.setActive(true)
        try startEngine()
        // The system stops the audio engine whenever the audio route or setup changes (camera, earphones,
        // a spoken hint). Start it again each time, with the format that is current then.
        NotificationCenter.default.removeObserver(self)
        NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
            guard let self, self.wantsAudio else { return }
            svlog("listener: audio setup changed; restarting the microphone")
            do { try self.startEngine() } catch { svlog("listener: restart FAILED \(error)") }
        }
        wantsAudio = true
    }

    func stop() {
        wantsAudio = false
        NotificationCenter.default.removeObserver(self)
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        queue.async {
            self.finishPiece()
            self.lead = Data()
        }
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    private func startEngine() throws {
        let input = engine.inputNode
        input.removeTap(onBus: 0)
        if engine.isRunning { engine.stop() }
        let inputFormat = input.outputFormat(forBus: 0)
        svlog("listener: mic format \(inputFormat.sampleRate) Hz, \(inputFormat.channelCount) ch")
        guard inputFormat.sampleRate > 0, inputFormat.channelCount > 0 else {
            throw NSError(domain: "Listener", code: 1, userInfo: [NSLocalizedDescriptionKey: "The microphone reports no audio format."])
        }
        converter = AVAudioConverter(from: inputFormat, to: pcmFormat)
        input.installTap(onBus: 0, bufferSize: 2048, format: inputFormat) { [weak self] buffer, _ in
            self?.convert(buffer)
        }
        engine.prepare()
        try engine.start()
        svlog("listener: microphone running=\(engine.isRunning)")
    }

    private func convert(_ buffer: AVAudioPCMBuffer) {
        guard let converter else { return }
        let ratio = pcmFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: capacity) else { return }
        var fed = false
        var problem: NSError?
        converter.convert(to: out, error: &problem) { _, status in
            if fed {
                status.pointee = .noDataNow
                return nil
            }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard problem == nil, out.frameLength > 0, let samples = out.int16ChannelData else { return }
        let count = Int(out.frameLength)
        var sum: Float = 0
        for i in 0..<count {
            let s = Float(samples[0][i]) / 32_768
            sum += s * s
        }
        let level = (sum / Float(count)).squareRoot()
        DispatchQueue.main.async { self.onLevel?(level) }
        let bytes = Data(bytes: samples[0], count: count * 2)
        queue.async { self.take(bytes, level: level) }
    }

    // MARK: Cutting at the pauses

    private func take(_ bytes: Data, level: Float) {
        buffers += 1
        let seconds = Double(bytes.count) / bytesPerSecond
        var loud = level > max(0.012, floor * 3)
        // In a loud room the gaps between words are not quiet, only quieter. A moment at under half the
        // loudness of the speech in this piece so far counts as a gap too.
        if speaking, loud, loudCount >= 8, level < (loudSum / Float(loudCount)) * 0.5 { loud = false }

        if loud {
            if !speaking {
                speaking = true
                piece = lead
                svlog("listener: speech started (level \(String(format: "%.3f", level)), floor \(String(format: "%.3f", floor)))")
                DispatchQueue.main.async { self.onHearing?(true) }
            }
            piece.append(bytes)
            silence = 0
            loudSum += level
            loudCount += 1
        } else if speaking {
            piece.append(bytes)
            silence += seconds
        } else {
            floor = floor * 0.95 + level * 0.05
            lead.append(bytes)
            let keep = Int(0.3 * bytesPerSecond)
            if lead.count > keep { lead = Data(lead.suffix(keep)) }
        }

        guard speaking else { return }
        let length = Double(piece.count) / bytesPerSecond
        let pause = length >= soft ? shortGap : endPause
        if (silence >= pause && length - silence >= shortest) || length >= longest {
            finishPiece()
        } else if silence >= endPause {
            // Too short to be speech: a click or a cough. Drop it.
            speaking = false
            piece = Data()
            silence = 0
            loudSum = 0
            loudCount = 0
            DispatchQueue.main.async { self.onHearing?(false) }
        }
    }

    private func finishPiece() {
        guard speaking, !piece.isEmpty else { return }
        let wav = Self.wav(piece)
        let level = loudCount > 0 ? loudSum / Float(loudCount) : 0
        svlog("listener: piece of \(String(format: "%.1f", Double(piece.count) / bytesPerSecond)) s ready, speech level \(String(format: "%.4f", level))")
        speaking = false
        piece = Data()
        silence = 0
        lead = Data()
        loudSum = 0
        loudCount = 0
        DispatchQueue.main.async {
            self.onHearing?(false)
            self.onPiece?(wav, level)
        }
    }

    private static func wav(_ pcm: Data) -> Data {
        var data = Data()
        func append<T: FixedWidthInteger>(_ value: T) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }
        data.append(contentsOf: Array("RIFF".utf8)); append(UInt32(36 + pcm.count))
        data.append(contentsOf: Array("WAVE".utf8))
        data.append(contentsOf: Array("fmt ".utf8)); append(UInt32(16)); append(UInt16(1)); append(UInt16(1))
        append(UInt32(16_000)); append(UInt32(32_000)); append(UInt16(2)); append(UInt16(16))
        data.append(contentsOf: Array("data".utf8)); append(UInt32(pcm.count))
        data.append(pcm)
        return data
    }
}
