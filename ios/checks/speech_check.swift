// Live check of the speech path, through the app's own code (SiteVisit/OnSite/Backend.swift), without a Mac:
//   swiftc Backend.swift Lenient.swift Verdict.swift main.swift -o speech && ./speech [<spoken.wav>]
// It does what the phone does when the rep turns listening on: the visit's first engine call (which binds the
// token the app chose), POST /api/consent, then pieces to /stt/transcribe with X-Visit-Token.
// Checks: a visit with stored consent is let through; silence comes back as no text; a spoken sentence comes
// back as words; a visit that never stored consent is refused. The spoken sentence is made by the engine's own
// voice (/api/tts) unless a 16 kHz mono WAV is given. Nothing real is sent; both visits are reset at the end.
// The visit token is never printed.
import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

var failures = 0
func check(_ name: String, _ ok: Bool, _ got: Any = "") {
    print((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  got: \(got)"))
    if !ok { failures += 1 }
}

// The same fields the app reads (PieceResponse and SpeechResponse in OnSiteModel.swift).
struct Piece: Decodable {
    let text: String?
    let speaker: String?
    let voice_score: Double?
    let seconds: Double?
}
struct Speech: Decodable {
    let audio: String?
    let error: String?
    enum CodingKeys: String, CodingKey { case error, audio = "audio_base64" }
}
struct Raw: Decodable {}
struct Version: Decodable { @Lenient var commit: String? }

func le<T: FixedWidthInteger>(_ value: T) -> Data { withUnsafeBytes(of: value.littleEndian) { Data($0) } }
func wav(_ samples: [Int16]) -> Data {
    var body = Data(); body.reserveCapacity(samples.count * 2)
    for s in samples { body.append(le(s)) }
    var out = Data("RIFF".utf8); out.append(le(UInt32(36 + body.count))); out.append(Data("WAVEfmt ".utf8))
    out.append(le(UInt32(16))); out.append(le(UInt16(1))); out.append(le(UInt16(1)))
    out.append(le(UInt32(16000))); out.append(le(UInt32(32000))); out.append(le(UInt16(2))); out.append(le(UInt16(16)))
    out.append(Data("data".utf8)); out.append(le(UInt32(body.count))); out.append(body)
    return out
}
func u16(_ d: Data, _ at: Int) -> Int { Int(d[d.startIndex + at]) | Int(d[d.startIndex + at + 1]) << 8 }
func u32(_ d: Data, _ at: Int) -> Int { u16(d, at) | u16(d, at + 2) << 16 }

/// Any 16-bit PCM WAV as 16 kHz mono, which is what the phone records.
func phoneWav(from data: Data) -> Data? {
    guard data.count > 44, let fmt = data.range(of: Data("fmt ".utf8)), let mark = data.range(of: Data("data".utf8)) else { return nil }
    let at = fmt.upperBound - data.startIndex + 4
    let channels = u16(data, at + 2), rate = u32(data, at + 4), bits = u16(data, at + 14)
    guard bits == 16, channels >= 1, rate > 0 else { return nil }
    let start = mark.upperBound - data.startIndex + 4
    var mono: [Double] = []
    var i = start
    while i + 2 * channels <= data.count {
        var sum = 0.0
        for c in 0..<channels { sum += Double(Int16(truncatingIfNeeded: u16(data, i + 2 * c))) }
        mono.append(sum / Double(channels)); i += 2 * channels
    }
    guard mono.count > 1 else { return nil }
    let count = Int(Double(mono.count) * 16000.0 / Double(rate))
    var out: [Int16] = []; out.reserveCapacity(count)
    for n in 0..<count {
        let x = Double(n) * Double(rate) / 16000.0
        let a = min(Int(x), mono.count - 1), b = min(a + 1, mono.count - 1)
        out.append(Int16(max(-32768, min(32767, mono[a] + (mono[b] - mono[a]) * (x - Double(a))))))
    }
    return wav(out)
}

func piece(_ visit: String, _ audio: Data) async throws -> (Piece, Double) {
    let start = Date()
    let response: Piece = try await Backend.post("/stt/transcribe", [
        "session_id": visit, "audio_base64": audio.base64EncodedString(), "context": "", "consent": true,
    ], timeout: 30)
    return (response, Date().timeIntervalSince(start))
}

func run() async throws {
    let version: Version = try await Backend.get("/api/version")
    print("engine: \(Backend.baseURL.absoluteString)  commit: \(version.commit ?? "unknown")")
    let visit = "speech-check-" + UUID().uuidString.prefix(8).lowercased()
    let other = "speech-check-" + UUID().uuidString.prefix(8).lowercased()
    let sentence = "The fuse box was redone recently, so that part should be fine."

    // 1. As on the phone: the first engine call of the visit, then consent, then pieces.
    let _: Raw = try await Backend.post("/api/building-context", ["session_id": visit, "client_context_md": ""], timeout: 20)
    let _: Raw = try await Backend.post("/api/consent", ["session_id": visit, "consent": true, "ai_disclosed": true])

    let silence = wav([Int16](repeating: 0, count: 8000))
    var heard: [String] = [], times: [Double] = []
    for _ in 0..<5 {
        do {
            let (answer, took) = try await piece(visit, silence)
            heard.append((answer.text ?? "").trimmingCharacters(in: .whitespacesAndNewlines)); times.append(took)
        } catch {
            heard.append("REFUSED: \(error.localizedDescription)")
        }
    }
    check("a visit with stored consent and its token is let through", !heard.contains { $0.hasPrefix("REFUSED") }, heard)
    check("five pieces of silence come back as five empty texts", heard.allSatisfy { $0.isEmpty }, heard)
    print("  silence, seconds per call: " + times.map { String(format: "%.1f", $0) }.joined(separator: " "))

    // 2. A spoken sentence still comes back as words.
    var spoken: Data?
    if CommandLine.arguments.count >= 2, let given = FileManager.default.contents(atPath: CommandLine.arguments[1]) {
        spoken = phoneWav(from: given)
    } else {
        do {
            let voice: Speech = try await Backend.post("/api/tts", ["session_id": visit, "text": sentence], timeout: 40)
            if let encoded = voice.audio, let data = Data(base64Encoded: encoded) { spoken = phoneWav(from: data) }
            else { print("  no audio from /api/tts: \(voice.error ?? "unknown")") }
        } catch { print("  /api/tts refused: \(error.localizedDescription)") }
    }
    if let spoken {
        do {
            let (answer, took) = try await piece(visit, spoken)
            let text = (answer.text ?? "").lowercased()
            check("a spoken sentence comes back as words", text.contains("fuse") || text.contains("redone"), answer.text ?? "nil")
            print("  spoken sentence: \(spoken.count / 32000) s of audio, \(String(format: "%.1f", took)) s, speaker \(answer.speaker ?? "none"), \((answer.text ?? "").count) characters")
        } catch { check("a spoken sentence comes back as words", false, error.localizedDescription) }
    } else {
        print("SKIP a spoken sentence: no audio to send")
    }

    // 3. A visit that exists and has its token, but never stored consent: refused, and in which words.
    let _: Raw = try await Backend.post("/api/building-context", ["session_id": other, "client_context_md": ""], timeout: 20)
    do {
        let (answer, _) = try await piece(other, silence)
        check("a visit that never stored consent is refused", false, "let through, text: \(answer.text ?? "nil")")
    } catch {
        check("a visit that never stored consent is refused", true)
        print("  the relay's words: \(error.localizedDescription)")
    }

    for id in [visit, other] { let _: Raw? = try? await Backend.post("/api/reset-session", ["session_id": id]) }
    print(failures == 0 ? "ALL PASS" : "\(failures) FAILED")
}

let done = DispatchSemaphore(value: 0)
Task {
    do { try await run() } catch { print("STOPPED: \(error.localizedDescription)"); failures += 1 }
    done.signal()
}
done.wait()
exit(failures == 0 ? 0 : 1)
