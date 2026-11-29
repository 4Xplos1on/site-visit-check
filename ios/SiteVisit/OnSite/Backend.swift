import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking  // only off Apple platforms, for the contract check in ios/checks
#endif

// Client for the team's engine (reonic/demo_server.py on explore/reonic). Contract: hub message M-0307.
// The app holds no keys; the server does. The address is a setting (More > Engine).

/// Diagnostic line, readable from a Mac with `devicectl device process launch --console`.
func svlog(_ text: String) {
    NSLog("[SV] %@", text)
    VisitLog.add(text)
}

/// The same lines kept in a file on the phone (Documents/visit-log.txt, the last ~400 KB), so what happened in a
/// visit can be read afterwards even when the phone was not attached to a Mac. Never what was said: only what the
/// app did (calls, counts, verdict codes).
enum VisitLog {
    static let url = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0].appendingPathComponent("visit-log.txt")
    private static let queue = DispatchQueue(label: "sitevisit.log")
    private static let stamp: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "dd HH:mm:ss.SSS"
        return formatter
    }()

    static func add(_ text: String) {
        let line = stamp.string(from: Date()) + " " + text + "\n"
        queue.async {
            guard let data = line.data(using: .utf8) else { return }
            if let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? Int, size > 400_000,
               let old = try? Data(contentsOf: url) {
                try? old.suffix(200_000).write(to: url, options: .atomic)
            }
            if let handle = try? FileHandle(forWritingTo: url) {
                defer { try? handle.close() }
                _ = try? handle.seekToEnd()
                try? handle.write(contentsOf: data)
            } else {
                try? data.write(to: url, options: .atomic)
            }
        }
    }
}

enum Backend {
    static let defaultURL = "https://your-engine.example"

    static var baseURL: URL {
        let stored = UserDefaults.standard.string(forKey: "engineURL") ?? ""
        return URL(string: stored.isEmpty ? defaultURL : stored) ?? URL(string: defaultURL)!
    }

    struct Failure: LocalizedError {
        let message: String
        var errorDescription: String? { message }
    }

    static func post<T: Decodable>(_ path: String, _ body: [String: Any?], timeout: TimeInterval = 90) async throws -> T {
        var request = URLRequest(url: baseURL.appendingPathComponent(path), timeoutInterval: timeout)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let visit = body["session_id"] as? String {
            request.setValue(visitToken(for: visit), forHTTPHeaderField: "X-Visit-Token")
        }
        request.httpBody = try JSONSerialization.data(withJSONObject: body.mapValues { $0 ?? NSNull() })
        return try await send(request)
    }

    static func get<T: Decodable>(_ path: String, query: [String: String] = [:], timeout: TimeInterval = 30) async throws -> T {
        var parts = URLComponents(url: baseURL.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
        if !query.isEmpty { parts.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        var request = URLRequest(url: parts.url!, timeoutInterval: timeout)
        if let visit = query["session_id"] {
            request.setValue(visitToken(for: visit), forHTTPHeaderField: "X-Visit-Token")
        }
        return try await send(request)
    }

    /// True when the request never got through (no network, connection lost): worth one more try.
    /// A timeout or an answer from the engine (403, 500) is not.
    static func neverArrived(_ error: Error) -> Bool {
        guard let code = (error as? URLError)?.code else { return false }
        return [.notConnectedToInternet, .networkConnectionLost, .cannotConnectToHost, .cannotFindHost, .dnsLookupFailed].contains(code)
    }

    /// True when the call was given up by the app itself (a sheet closed), not refused by the engine.
    static func wasCancelled(_ error: Error) -> Bool {
        error is CancellationError || (error as? URLError)?.code == .cancelled
    }

    /// The office's page for a visit: what was filled, with its photos and quotes. Opens in any browser.
    static func handoffURL(visit: String) -> URL? {
        var parts = URLComponents(url: baseURL.appendingPathComponent("handoff/" + visit), resolvingAgainstBaseURL: false)
        parts?.queryItems = [URLQueryItem(name: "token", value: visitToken(for: visit))]
        return parts?.url
    }

    // Every visit has a token that goes with each of its calls as X-Visit-Token; without it the engine refuses
    // the visit, its photos and its office page. The app chooses the token and sends it from the very first
    // call, and the engine binds it when it creates the visit (hub M-0491). An engine that still chooses the
    // token itself sends it back in visit_meta.access_token; that one is then used. Kept in memory only.
    private static var tokens: [String: String] = [:]
    private static let tokenLock = NSLock()

    static func visitToken(for visit: String) -> String {
        tokenLock.lock(); defer { tokenLock.unlock() }
        if let token = tokens[visit] { return token }
        let token = (0..<16).map { _ in String(format: "%02x", UInt8.random(in: UInt8.min...UInt8.max)) }.joined()
        tokens[visit] = token
        return token
    }

    private static func rememberToken(in data: Data) {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let visit = object["session_id"] as? String,
              let token = (object["visit_meta"] as? [String: Any])?["access_token"] as? String, !token.isEmpty else { return }
        tokenLock.lock(); tokens[visit] = token; tokenLock.unlock()
    }

    // The engine needs over a minute to read a whole conversation. A shared session gives up after 60 s of
    // silence whatever the request asks for (seen off the Mac, 29 Nov: a 240 s request cut at 60.0 s), so the
    // app has its own session with a long limit and keeps each call's own time limit itself.
    private static let session: URLSession = {
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 300
        config.timeoutIntervalForResource = 600
        return URLSession(configuration: config)
    }()

    private static func load(_ request: URLRequest) async throws -> (Data, URLResponse) {
        let limit = request.timeoutInterval
        return try await withThrowingTaskGroup(of: (Data, URLResponse).self) { group in
            group.addTask { try await session.data(for: request) }
            group.addTask {
                try await Task.sleep(nanoseconds: UInt64(limit * 1_000_000_000))
                throw URLError(.timedOut)
            }
            defer { group.cancelAll() }
            guard let first = try await group.next() else { throw URLError(.unknown) }
            return first
        }
    }

    private static func send<T: Decodable>(_ request: URLRequest) async throws -> T {
        let started = Date()
        let path = request.url?.path ?? "?"
        let data: Data, response: URLResponse
        do {
            (data, response) = try await load(request)
        } catch {
            svlog("\(path) FAILED after \(String(format: "%.1f", Date().timeIntervalSince(started)))s: \(error.localizedDescription)")
            throw error
        }
        let code = (response as? HTTPURLResponse)?.statusCode ?? 0
        svlog("\(path) -> \(code) in \(String(format: "%.1f", Date().timeIntervalSince(started)))s, \(data.count) bytes")
        guard (200..<300).contains(code) else {
            let said = (try? JSONDecoder().decode(ServerError.self, from: data))?.error
            throw Failure(message: said ?? "The engine answered \(code).")
        }
        rememberToken(in: data)
        return try JSONDecoder().decode(T.self, from: data)
    }
}

struct ServerError: Decodable { @Lenient var error: String? }

/// Any JSON value, for the fields whose shape varies.
enum JSONValue: Decodable {
    case string(String), number(Double), bool(Bool), array([JSONValue]), object([String: JSONValue]), null

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null }
        else if let v = try? c.decode(Bool.self) { self = .bool(v) }
        else if let v = try? c.decode(Double.self) { self = .number(v) }
        else if let v = try? c.decode(String.self) { self = .string(v) }
        else if let v = try? c.decode([JSONValue].self) { self = .array(v) }
        else if let v = try? c.decode([String: JSONValue].self) { self = .object(v) }
        else { self = .null }
    }

    subscript(key: String) -> JSONValue? {
        if case .object(let o) = self { return o[key] }
        return nil
    }

    var text: String? {
        switch self {
        case .string(let s): return s.isEmpty ? nil : s
        case .number(let n): return n == n.rounded() ? String(Int(n)) : String(n)
        case .bool(let b): return b ? "Yes" : "No"
        case .array(let a):
            let parts = a.compactMap(\.text)
            return parts.isEmpty ? nil : parts.joined(separator: ", ")
        case .object(let o): return o["text"]?.text ?? o["label"]?.text ?? o["value"]?.text
        case .null: return nil
        }
    }
}

// MARK: - Photo check

struct PhotoBox: Decodable {
    @Lenient var label: String?
    @Lenient var box: [Double]?      // [ymin, xmin, ymax, xmax], each 0...1000
    @Lenient var severity: String?

    enum CodingKeys: String, CodingKey { case label, severity, box = "box_2d" }
}

struct Nudge: Decodable {
    @Lenient var status: String?            // ok | retake | specialist_review | cannot_tell | not_site_photo | not_checked
    /// The kind of photo as the engine wrote it; `category` is the one to read.
    @Lenient var rawCategory: String?
    /// The kind of photo, under one name whichever of its two the engine used.
    var category: String? { Verdict.kind(rawCategory) }
    @Lenient var detailVisibility: String?
    @Lenient var captureMedium: String?
    @Lenient var nameplateDocumentType: String?
    @Lenient var manufacturer: String?
    @Lenient var heaterModel: String?
    @Lenient var serialNumber: String?
    @Lenient var heaterFuel: String?
    @Lenient var receiptLabel: String?
    @Lenient var receiptText: String?
    @Lenient var silentHint: String?
    @Lenient var boxes: [PhotoBox]?
    @Lenient var hazards: [String]?
    @Lenient var qualityIssues: [String]?
    @Lenient var latency: Double?
    /// True when the engine answered from an earlier check of the very same picture instead of looking again.
    @Lenient var cacheHit: Bool?

    enum CodingKeys: String, CodingKey {
        case status, hazards, manufacturer
        case rawCategory = "category"
        case detailVisibility = "detail_visibility"
        case captureMedium = "capture_medium"
        case nameplateDocumentType = "nameplate_document_type"
        case heaterModel = "heater_model"
        case serialNumber = "serial_number"
        case heaterFuel = "heater_fuel"
        case receiptLabel = "receipt_label", receiptText = "receipt_text", silentHint = "silent_hint"
        case boxes = "bounding_boxes", qualityIssues = "quality_issues", latency = "latency_sec", cacheHit = "cache_hit"
    }
}

struct UploadResponse: Decodable {
    @Lenient var revision: Int?
    @Lenient var photoID: String?
    @Lenient var file: String?
    @Lenient var receipt: String?
    @Lenient var nudge: Nudge?
    @Lenient var transcript: Transcript?
    @Lenient var result: VisitResult?
    @Lenient var visitMeta: VisitMeta?

    enum CodingKeys: String, CodingKey { case revision, file, receipt, nudge, transcript, result, photoID = "photo_id", visitMeta = "visit_meta" }
}

/// Fast live-mode frame gate verdict (`POST /api/live-gate`: gemini-decision-1 -> flash-lite fallback).
struct LiveGateResponse: Decodable {
    @Lenient var needed: Bool?
    @Lenient var clear: Bool?
    @Lenient var send: Bool?
    @Lenient var confidence: Double?
    @Lenient var hint: String?
    @Lenient var engine: String?
    @Lenient var latencyMs: Int?

    enum CodingKeys: String, CodingKey {
        case needed, clear, send, confidence, hint, engine
        case latencyMs = "latency_ms"
    }
}

// MARK: - Visit state

struct SessionResponse: Decodable {
    @Lenient var revision: Int?
    @Lenient var transcript: Transcript?
    @Lenient var result: VisitResult?
    @Lenient var visitMeta: VisitMeta?
    /// True when the engine did not run the check that was asked for, because the visit had moved on since
    /// the revision the app sent. The reply then carries the visit as it is, not the check's result.
    @Lenient var staleDiscarded: Bool?

    enum CodingKeys: String, CodingKey { case revision, transcript, result, visitMeta = "visit_meta", staleDiscarded = "stale_discarded" }
}

/// The visit's own record on the engine. `access_token` must go with every later call of this visit (X-Visit-Token).
struct VisitMeta: Decodable {
    @Lenient var accessToken: String?
    /// The photos the engine holds for this visit right now (a retaken one is no longer among them).
    @Lenient var activePhotos: [Photo]?

    struct Photo: Decodable {
        @Lenient var id: String?
        /// The photo this one was the retake of.
        @Lenient var replaces: String?

        enum CodingKeys: String, CodingKey { case id = "photo_id", replaces = "supersedes_photo_id" }
    }

    enum CodingKeys: String, CodingKey { case accessToken = "access_token", activePhotos = "active_photos" }

    /// True when the engine no longer has this visit's photos: it holds none of the photos the app knows it
    /// accepted, neither as they are nor as the photo a retake replaced. The engine keeps visits in memory,
    /// so after a restart the next call makes the visit anew, empty.
    func lost(known: Set<String>) -> Bool {
        guard !known.isEmpty, let photos = activePhotos else { return false }
        return Set(photos.compactMap(\.id) + photos.compactMap(\.replaces)).isDisjoint(with: known)
    }
}

struct VoiceResponse: Decodable {
    struct ASR: Decodable {
        @Lenient var text: String?
        @Lenient var error: String?
        @Lenient var mode: String?
    }
    @Lenient var revision: Int?
    @Lenient var asr: ASR?
    @Lenient var result: VisitResult?
}

struct Transcript: Decodable {
    struct Segment: Decodable {
        @Lenient var text: String?
        @Lenient var speaker: String?
        @Lenient var timeSeconds: Double?
        @Lenient var source: String?
    }
    @Lenient var segments: [Segment]?
}

struct Evidence: Decodable {
    @Lenient var type: String?           // photo | transcript | voice_note | rule | user_edit
    @Lenient var file: String?
    @Lenient var quote: String?
    @Lenient var speaker: String?
    @Lenient var timeSeconds: Double?
}

struct Answer: Decodable {
    @Lenient var title: String?
    @Lenient var type: String?
    @Lenient var status: String?         // filled | unknown | missing | conflict | needs_human | signature_human_only
    @Lenient var value: JSONValue?
    @Lenient var evidence: [Evidence]?
    @Lenient var note: String?
    // How sure the engine is (0...1), why, and whether it wants a person to confirm
    // (reonic/confidence_eval/FOR-SAMO.md on feat/reonic-confidence; named as in the JSON).
    @Lenient var confidence: Double?
    @Lenient var confidence_basis: [String]?
    @Lenient var needs_planner_confirm: Bool?
}

struct Flag: Decodable, Identifiable {
    @Lenient var type: String?           // missing | conflict | overlooked | photo_quality | engineering_constraint
    @Lenient var severity: String?
    @Lenient var code: String?
    @Lenient var text: String?
    @Lenient var action: String?
    @Lenient var disposition: String?
    @Lenient var evidence: [Evidence]?
    @Lenient var urgency: String?    // now | not_captured_yet | can_wait_for_install | office_can_handle
    @Lenient var tier: String?       // e.g. planner_note
    @Lenient var targetItemID: String?

    /// A note for the planner, nothing the rep has to do on site.
    var forPlanner: Bool { tier == "planner_note" || urgency == "office_can_handle" }
    /// Can be collected at the installation; not needed to write the offer.
    var canWait: Bool { urgency == "can_wait_for_install" }

    var id: String { code ?? text ?? UUID().uuidString }

    /// False for a flag that must never reach the screen (it compares the heater's age with what was said).
    var shown: Bool { Screen.shows(flagCode: code, text: text) }

    // The engine writes some flags as "Photo upload_1a2b.jpg needs on-site action (closed_cover): …" and
    // "Missing 6 installation detail photos before leaving site: A (PV); B (Heat pump); …".
    // Nobody on site can read that, so those two shapes are put into plain words here.

    /// The file name of the photo this flag is about, when it names one.
    var photoFile: String? {
        guard let text, let match = text.firstMatch(of: try! Regex(#"Photo (\S+\.(?:jpe?g|png|heic)) "#)) else { return nil }
        return match.output[1].substring.map(String.init)
    }

    /// What is wrong with that photo, and what to do, in plain words.
    var photoIssue: (wrong: String, todo: String)? {
        guard let text, let match = text.firstMatch(of: try! Regex(#"needs on-site action \(([a-z_]+)\)"#)),
              let code = match.output[1].substring.map(String.init) else { return nil }
        switch code {
        case "closed_cover": return ("it's closed, so the inside isn't in the photo", "If the door opens by hand, open it and take the photo again. Never break a seal or unscrew a cover; if it's sealed or locked, mark it so on the photo.")
        case "blur": return ("it's blurry", "Hold still and take it again.")
        case "dark": return ("it's too dark", "Add light or use the flash, then take it again.")
        case "flash_glare": return ("glare hides the detail", "Change the angle and take it again.")
        case "too_zoomed_in": return ("it's too close", "Step back so the whole thing is in the photo.")
        case "finger_obstruction": return ("something covers part of the lens", "Clear the lens and take it again.")
        case "unreadable_label": return ("the label can't be read", "Move closer, hold still and take it again.")
        case "service_paper_not_nameplate": return ("it shows a service tag, not the nameplate", "Photograph the metal plate on the device itself.")
        default: return ("it needs another photo", Screen.onScreen(action) ?? "Take it again.")
        }
    }

    /// The single photos inside a "Missing N … photos: A; B; C" flag.
    var bundle: [String]? {
        guard type == "missing", let text, let colon = text.firstIndex(of: ":"), text[..<colon].contains("photos") else { return nil }
        let parts = text[text.index(after: colon)...].split(separator: ";").map {
            $0.trimmingCharacters(in: CharacterSet(charactersIn: " .")).replacingOccurrences(of: " (", with: " · ").replacingOccurrences(of: ")", with: "")
        }.filter { !$0.isEmpty }
        return parts.count > 1 ? parts : nil
    }

    /// The engine's note that a cover inside the cabinet is closed and must stay so (grid operator's seal).
    var sealedCover: Bool {
        guard photoIssue == nil else { return false }
        let all = ((code ?? "") + " " + (text ?? "")).lowercased()
        return all.contains("cover") && all.contains("closed")
    }

    /// The first sentence of a text, without its full stop running on: the one-line reason on a checklist task.
    static func firstSentence(_ text: String?) -> String? {
        guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        let chars = Array(text)
        for (i, ch) in chars.enumerated() where ".!?;".contains(ch) && i + 1 < chars.count && chars[i + 1] == " " && i >= 24 {
            return String(chars[...i]).replacingOccurrences(of: ";", with: ".")
        }
        return text
    }

    /// A checklist item's title as it reads inside a sentence: "Desired PV size in kWp" -> "desired system size".
    static func shortName(_ title: String) -> String {
        var name = title
        if let bracket = name.firstIndex(of: "(") { name = String(name[..<bracket]) }
        if let unit = name.firstMatch(of: try! Regex(#"\s+in\s+(kWp?|kWh|kVA|m²?|m2|cm|mm|%|€|EUR|A|V)\b.*$"#)) { name = String(name[..<unit.range.lowerBound]) }
        name = name.trimmingCharacters(in: CharacterSet(charactersIn: " :?.,"))
        // "PV system" keeps its capitals; "Desired system size" does not.
        let chars = Array(name)
        if chars.count > 1, chars[0].isUppercase, chars[1].isLowercase { name = chars[0].lowercased() + String(chars.dropFirst()) }
        return name
    }

    /// Short name of what is needed: the quoted name inside the engine's sentence when there is one.
    var headline: String {
        if sealedCover { return "A sealed cover in the meter cabinet stays closed" }
        if let photoIssue { return "Photo: " + photoIssue.wrong }
        if let bundle { return "\(bundle.count) more photos for the installation" }
        let full = Screen.onScreen(text) ?? "Open item"
        guard let open = full.firstIndex(of: "'"), let close = full[full.index(after: open)...].firstIndex(of: "'") else { return full }
        return String(full[full.index(after: open)..<close])
    }

    /// One quiet line under it: where it belongs, or what to do.
    var detail: String? {
        if sealedCover { return "Covers sealed by the grid operator may only be opened by a licensed electrician, so what is behind it can't be checked today. Nothing for you to do: it is noted for the office." }
        if let photoIssue { return photoIssue.todo }
        if bundle != nil { return canWait ? "Can wait until the installation. Tap to see which." : "Tap to see which." }
        let text = Screen.onScreen(self.text), action = Screen.onScreen(self.action)
        if type == "missing", let full = text, let open = full.lastIndex(of: "("), let close = full.lastIndex(of: ")"), open < close {
            let place = full[full.index(after: open)..<close]
            return "Photo not taken yet · " + (place.split(separator: ">").last.map { $0.trimmingCharacters(in: .whitespaces) } ?? String(place))
        }
        return headline == text ? action : (text ?? action)
    }

    enum CodingKeys: String, CodingKey { case type, severity, code, text, disposition, evidence, urgency, tier, action = "retake_action", targetItemID = "target_item_id" }
}

// MARK: - Scope 2 Context Layer (quiet pre-visit cues & non-blocking drift; never auto-fills or blocks)

struct InspectionCue: Decodable, Identifiable {
    @Lenient var cueID: String?
    @Lenient var sourceClass: String?
    @Lenient var priority: String?
    @Lenient var action: String?
    @Lenient var targetField: String?
    @Lenient var room: String?
    @Lenient var text: String?

    var id: String { cueID ?? text ?? UUID().uuidString }

    var sourceLabel: String {
        switch sourceClass {
        case "floorplan_prior": return "Floorplan prior"
        case "crm_prior": return "House prior"
        case "client_context_md": return "Customer info"
        default: return "Pre-visit note"
        }
    }

    enum CodingKeys: String, CodingKey {
        case priority, action, room, text
        case cueID = "cue_id"
        case sourceClass = "source_class"
        case targetField = "target_field"
    }
}

struct AuditDiscrepancy: Decodable, Identifiable {
    @Lenient var kind: String?
    @Lenient var field: String?
    @Lenient var room: String?
    @Lenient var note: String?

    var id: String { (kind ?? "drift") + ":" + (field ?? "") + ":" + (room ?? "") + ":" + (note ?? "") }
}

struct BuildingPriors: Decodable {
    @Lenient var active: Bool?
    @Lenient var buildingID: String?
    @Lenient var scaleVerified: Bool?
    @Lenient var clientContextActive: Bool?
    @Lenient var watchOutCount: Int?
    @Lenient var inspectionCues: [InspectionCue]?
    @Lenient var auditDiscrepancies: [AuditDiscrepancy]?

    enum CodingKeys: String, CodingKey {
        case active
        case buildingID = "building_id"
        case scaleVerified = "scale_verified"
        case clientContextActive = "client_context_active"
        case watchOutCount = "watch_out_count"
        case inspectionCues = "inspection_cues"
        case auditDiscrepancies = "audit_discrepancies"
    }
}

struct BuildingContextResponse: Decodable {
    @Lenient var revision: Int?
    @Lenient var buildingPriors: BuildingPriors?
    @Lenient var result: VisitResult?
    @Lenient var visitMeta: VisitMeta?

    enum CodingKeys: String, CodingKey {
        case revision, result
        case buildingPriors = "building_priors"
        case visitMeta = "visit_meta"
    }
}

struct VisitResult: Decodable {
    @Lenient var items: [String: Answer]?
    @Lenient var flags: [Flag]?
    @Lenient var imageSlots: [String: [JSONValue]]?
    /// Per photo slot: "missing", "not_applicable" (outside this visit's job), …
    @Lenient var imageSlotStatus: [String: JSONValue]?
    @Lenient var handoff: String?
    /// Which check produced this state: "mid_visit" or "departure" (the check before leaving).
    @Lenient var checkStage: String?
    @Lenient var buildingPriors: BuildingPriors?
    /// The engine's rooms (roof, meter_hak, heating_access, outdoor_hp, grid_admin): which flags and photos belong to each.
    @Lenient var zones: [String: Zone]?
    @Lenient var meta: Meta?

    struct Meta: Decodable {
        @Lenient var backgroundDeltaPending: Bool?

        enum CodingKeys: String, CodingKey {
            case backgroundDeltaPending = "background_delta_pending"
        }
    }

    struct Zone: Decodable {
        @Lenient var flags: [String]?     // flag codes
        @Lenient var photos: [String]?    // photo files
    }

    enum CodingKeys: String, CodingKey {
        case items, flags, meta
        case imageSlots = "image_slots"
        case imageSlotStatus = "image_slot_status"
        case handoff = "handoff_status"
        case checkStage = "check_stage"
        case buildingPriors = "building_priors"
        case zones = "spatial_zones"
    }
}

// MARK: - Checklist template (for the order and the section names)

struct ChecklistSchema: Decodable {
    struct Block: Decodable {
        @Lenient var name: String?
        @Lenient var segments: [Segment]?
    }
    struct Segment: Decodable {
        @Lenient var name: String?
        @Lenient var items: [Item]?
    }
    struct Item: Decodable {
        @Lenient var id: String?
        @Lenient var type: String?
        @Lenient var title: String?
        @Lenient var parts: [Part]?
    }
    struct Part: Decodable {
        @Lenient var id: String?
        @Lenient var text: String?
        @Lenient var title: String?
    }
    @Lenient var blocks: [Block]?
}
