import AVFoundation

/// Plays the agent's voice while it is still arriving. The relay streams Gradium's speech as raw
/// 16 kHz 16-bit mono PCM (`POST /stt/speak`); each tenth of a second is scheduled as it lands, so the
/// voice starts after about a third of a second instead of after the whole sentence has been generated.
@MainActor
final class StreamPlayer {
    private let engine = AVAudioEngine()
    private let node = AVAudioPlayerNode()
    private let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false)!
    private var task: Task<Void, Never>?

    init() {
        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: format)
    }

    /// `started` is called when the first sound plays, `finished` when the last has played (or nothing could be played).
    func play(_ request: URLRequest, started: @escaping () -> Void, finished: @escaping () -> Void) {
        stop()
        task = Task { @MainActor in
            var playing = false
            do {
                let (bytes, response) = try await URLSession.shared.bytes(for: request)
                guard (response as? HTTPURLResponse)?.statusCode == 200 else {
                    svlog("voice: stream refused with \((response as? HTTPURLResponse)?.statusCode ?? 0)")
                    finished()
                    return
                }
                if !engine.isRunning { try engine.start() }
                var pending: [UInt8] = []
                pending.reserveCapacity(3200)
                for try await byte in bytes {
                    pending.append(byte)
                    if pending.count == 3200 {
                        schedule(pending)
                        pending.removeAll(keepingCapacity: true)
                        if !playing {
                            node.play()
                            playing = true
                            started()
                        }
                    }
                }
                if pending.count >= 2 {
                    schedule(pending)
                    if !playing {
                        node.play()
                        playing = true
                        started()
                    }
                }
                if playing {
                    // Wait until the last piece has actually been heard.
                    await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
                        node.scheduleBuffer(silence(), completionCallbackType: .dataPlayedBack) { _ in done.resume() }
                    }
                }
            } catch {
                svlog("voice: stream failed \(error.localizedDescription)")
            }
            finished()
        }
    }

    /// Plays speech that is already on the phone (raw 16 kHz 16-bit mono PCM): it starts at once, with no
    /// request in between. Used for the agent's short "Got it." the moment the rep stops talking.
    func play(pcm: Data, finished: @escaping () -> Void = {}) {
        stop()
        task = Task { @MainActor in
            do {
                if !engine.isRunning { try engine.start() }
            } catch {
                finished()
                return
            }
            schedule([UInt8](pcm))
            node.play()
            await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
                node.scheduleBuffer(silence(), completionCallbackType: .dataPlayedBack) { _ in done.resume() }
            }
            finished()
        }
    }

    func stop() {
        task?.cancel()
        task = nil
        node.stop()
    }

    private func schedule(_ bytes: [UInt8]) {
        let frames = bytes.count / 2
        guard frames > 0, let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)),
              let channel = buffer.floatChannelData?[0] else { return }
        buffer.frameLength = AVAudioFrameCount(frames)
        for i in 0..<frames {
            let sample = Int16(bitPattern: UInt16(bytes[2 * i]) | (UInt16(bytes[2 * i + 1]) << 8))
            channel[i] = Float(sample) / 32_768
        }
        node.scheduleBuffer(buffer)
    }

    private func silence() -> AVAudioPCMBuffer {
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 800)!
        buffer.frameLength = 800
        return buffer
    }
}
