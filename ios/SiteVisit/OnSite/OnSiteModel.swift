import AVFoundation
import SwiftUI
import Observation
import UIKit

// On-site mode, wired to the team's engine (see Backend.swift). Nothing here is scripted:
// a photo is sent to the engine and its answer is shown; the checklist is the engine's result.
// The salesperson never picks a checklist item: the engine sorts photos and fills answers itself.

enum CheckStatus {
    case missing, checking, retake, toConfirm, cantTell, notChecked, checked, filled, person
    /// A fine photo of something the checklist does not ask for. Nothing to do about it.
    case notNeeded

    var needsAttention: Bool { self == .retake || self == .cantTell || self == .notChecked }

    /// Whether the voice may say this out loud. The homeowner stands next to the phone, so only a line
    /// about the photo just taken is spoken. A conflict between what was said and a photo, and a note for
    /// the planner, stay on screen and silent.
    var spokenAloud: Bool { self == .retake || self == .cantTell || self == .notChecked }

    var label: String {
        switch self {
        case .missing: return "Open"
        case .checking: return "Checking…"
        case .retake: return "Retake"
        case .toConfirm: return "Conflict"
        case .cantTell: return "Can't tell"
        case .notChecked: return "Not checked"
        case .notNeeded: return "Not needed"
        case .checked: return "Checked"
        case .filled: return "Filled"
        case .person: return "For the planner"
        }
    }

    var icon: String {
        switch self {
        case .missing: return "circle.dashed"
        case .checking: return "arrow.triangle.2.circlepath"
        case .retake: return "arrow.counterclockwise"
        case .toConfirm: return "questionmark"
        case .cantTell: return "eye.slash"
        case .notChecked: return "icloud.slash"
        case .notNeeded: return "minus"
        case .checked, .filled: return "checkmark"
        case .person: return "person"
        }
    }

    var fg: Color {
        switch self {
        case .retake: return Palette.redDark
        case .checking: return Palette.blue
        case .toConfirm: return Palette.slateBlue
        case .cantTell: return Palette.amberInk
        case .missing, .notChecked, .person, .notNeeded: return Palette.muted
        case .checked, .filled: return Palette.green
        }
    }

    var bg: Color {
        switch self {
        case .retake: return Palette.redSoft
        case .checking: return Palette.blueSoft
        case .toConfirm: return Color(hex: 0xE7E9F2)
        case .cantTell: return Palette.amberSoft
        case .missing, .notChecked, .person, .notNeeded: return Palette.fill
        case .checked, .filled: return Palette.greenSoft
        }
    }
}

/// One photo of the visit and what the engine said about it.
struct Shot: Identifiable {
    let id = UUID()
    let time: String
    var image: UIImage?
    var photoID: String?        // the engine's id, needed to replace this photo with a retake
    var file: String?
    var status: CheckStatus = .checking
    var title = "Photo"
    var headline = "Checking the photo"
    var reason = "This usually takes a few seconds."
    var boxes: [PhotoBox] = []
    var hazards: [String] = []
    var issues: [String] = []
    /// The installer said this cabinet is sealed or locked: it stays closed and goes to the electrician.
    var sealed = false
    var clientQA: ClientQAResult? = nil
    var manufacturer: String? = nil
    var heaterModel: String? = nil
    var serialNumber: String? = nil
    var latency: Double? = nil

    /// The engine saw a closed cover: fine as a photo, but it does not show what is behind it.
    var coverClosed: Bool { issues.contains("closed_cover") || hazards.contains { $0.hasPrefix("closed_") } }

    /// Manufacturer + model (and serial if printed); NEVER manufacture year (R1).
    var nameplateLabel: String? {
        let base = [manufacturer, heaterModel].compactMap { $0?.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }.joined(separator: " ")
        let sn = serialNumber?.trimmingCharacters(in: .whitespaces) ?? ""
        if base.isEmpty && sn.isEmpty { return nil }
        if base.isEmpty { return "SN \(sn)" }
        return sn.isEmpty ? base : "\(base) · SN \(sn)"
    }
}

/// The notification at the top of the camera screen.
struct Banner: Identifiable {
    let id = UUID()
    var status: CheckStatus? = nil
    var icon: String = "sparkles"
    var tone: Color = Palette.blue
    let title: String
    let message: String
    var shotID: UUID? = nil
    var opensChecklist = false
    var opensTranscript = false
    var opensSearches = false
    /// Opens the chat with the agent ("hey agent").
    var opensAgent = false
    var persistent = false
    /// What the agent says for this notification: a few words. When set it is what is spoken, whatever the status.
    var say: String? = nil
}

/// One entry of the visit's notification centre: a notification that was shown, kept with its clock time.
struct Notice: Identifiable {
    enum Kind { case photo, checklist, search, notes, agent }
    let id = UUID()
    let time: Date
    let banner: Banner
    let kind: Kind
    /// Something the rep has to act on while still here: a retake, a conflict, a claim that does not hold.
    let urgent: Bool
    /// The long explanation, shown in Info only (the banner and the checklist keep the short line).
    var detail: String? = nil
}

/// Notifications that came close together in time, shown as one block of the timeline.
struct NoticeGroup: Identifiable {
    let notices: [Notice]       // newest first
    var id: UUID { notices[0].id }
    var from: Date { notices.last!.time }
    var to: Date { notices[0].time }
}

/// Something looked up on the web because of what was just said: an open question answered, or a claim checked.
struct Lookup: Identifiable {
    struct Source: Decodable, Identifiable {
        let title: String?
        let url: String?
        var id: String { url ?? title ?? UUID().uuidString }
    }
    let id = UUID()
    let lineID: Int
    /// The search thread this belongs to: everything about one subject stays together.
    var threadID = ""
    /// What was said that led to it, and when.
    var said = ""
    var time = ""
    let kind: String        // question | claim | records (checked against the notes) | info (a new detail, no search)
    let topic: String
    let verdict: String     // answered | supported | contradicted | unclear
    let answer: String
    let sources: [Source]

    var title: String {
        if kind == "info" { return "New detail" }
        if kind == "records" {
            switch verdict {
            case "update": return "Customer info updated"
            case "contradicted": return "Doesn't match your info"
            case "supported": return "Matches your info"
            default: return "From your info"
            }
        }
        if kind == "question" { return verdict == "unclear" ? "Looked up, not settled" : "Looked up" }
        switch verdict {
        case "supported": return "Fact check: holds up"
        case "contradicted": return "Fact check: doesn't hold up"
        default: return "Fact check: couldn't confirm"
        }
    }

    /// Came from the company or client note, not from a web search.
    var fromNotes: Bool { kind == "records" }

    var tone: Color {
        // What the notes say is context, shown quietly: no alarm colour a customer could read across the table
        // (the coordinator's ruling, hub M-0732).
        if fromNotes { return verdict == "update" ? Palette.green : Palette.slateBlue }
        switch verdict {
        case "contradicted": return Palette.redDark
        case "supported", "answered": return Palette.blue
        default: return Palette.amberInk
        }
    }
}

/// One subject that came up and was searched: its searches and later details, in order.
struct SearchThread: Identifiable {
    let id: String
    var title: String
}

struct AssistResponse: Decodable {
    let need: Bool?
    let kind: String?
    let thread: String?
    let thread_title: String?
    let topic: String?
    let verdict: String?
    let answer: String?
    let sources: [Lookup.Source]?
    /// Set by the relay when the web search could not be made (its daily limit, no answer).
    let search_error: String?
    /// With verdict "update": the words in the customer note that no longer hold (empty for a new fact), and
    /// the words that take their place. Never for the company note.
    let update_old: String?
    let update_new: String?
}

/// How an answer can be corrected: one option, several options, or free text. A photo is retaken, not edited.
enum AnswerKind { case choice, choices, text, photo, other }

/// The rep's own edit on its way to the engine, or one that did not get there.
enum EditState { case sending, failed }

struct PendingEdit {
    var value: [String]
    var state: EditState
}

struct AnswerRow: Identifiable {
    let id: String
    let title: String
    let status: CheckStatus
    var value: String? = nil
    var source: String? = nil
    var quote: String? = nil
    var shotID: UUID? = nil
    /// How sure the engine is of this answer, 0...1, when it says.
    var confidence: Double? = nil
    /// The engine has an answer but is not sure of it: shown as "most likely", with its proof, until someone confirms.
    var uncertain = false
    var kind: AnswerKind = .other
    /// The options the checklist offers for this item.
    var options: [String] = []
    /// What is chosen now (or the text), as the engine or the rep's own edit has it.
    var chosen: [String] = []
    /// Set while the rep's edit is being saved, or when saving failed.
    var edit: EditState? = nil
    /// The rep set this answer; it is shown as "Edited by you".
    var editedByRep = false
}

/// One turn of the chat with the agent ("hey agent"). Kept on the phone per project, so it is still known later.
struct AgentTurn: Codable, Identifiable, Equatable {
    var id = UUID()
    /// "user" (the rep) or "agent".
    let role: String
    /// What was said: the rep's words, or what the agent spoke.
    let text: String
    let time: Date
    /// The agent's fuller answer for the screen, and the web search it made, if any.
    var full: String? = nil
    var searched: String? = nil
}

/// A further check the app proposes for this visit, from what was said, a photo or the customer info. It is
/// only a proposal: it joins the checklist when the rep takes it, and the app never takes a line off.
struct Suggestion: Identifiable, Equatable {
    let id = UUID()
    let title: String
    let why: String
    /// "said" | "photo" | "info"
    let from: String

    var sourceLabel: String {
        switch from {
        case "said": return "From what was said"
        case "photo": return "From a photo"
        default: return "From the customer info"
        }
    }
}

/// A line the rep added to this project's checklist himself.
struct OwnLine: Codable, Identifiable, Equatable {
    var id = UUID()
    var title = ""
    var done = false
    /// When a photo of this visit ticked it: that photo, and the clock time it was taken.
    var shotID: UUID? = nil
    var photoTime: String? = nil
}

struct AnswerSection: Identifiable {
    let id: String
    let title: String
    let rows: [AnswerRow]
    var done: Int { rows.filter { ($0.status == .filled || $0.status == .checked) && !$0.uncertain }.count }
}

struct SpokenLine: Identifiable {
    /// One piece of speech as the microphone cut it at a pause.
    struct Piece {
        let seconds: Double
        let text: String
    }

    let id: Int
    let seconds: Double
    let speaker: String
    let text: String
    /// The pieces this line was put together from, for the engine: it gets every piece as its own segment.
    /// (A question and its answer sent as ONE segment read as one person's monologue, and the engine fills
    /// nothing from it: "what size?" + "fifteen kilowatts" registered nothing, measured 29 Nov 08:40.)
    var pieces: [Piece] = []

    var time: String { String(format: "%d:%02d", Int(seconds) / 60, Int(seconds) % 60) }
}

@MainActor
@Observable
final class OnSiteSession {
    var isOpen = false
    var started = false
    var recording = false {
        didSet {
            // Live Mode is a recording: when the recording stops, Live Mode is over.
            if !recording, liveMode {
                liveMode = false
                liveGateTask?.cancel()
                liveGateTask = nil
                liveGateChecking = false
                svlog("live: mode off (recording stopped)")
            }
        }
    }
    /// Recording was slid onto the lock: it keeps going hands-free until confirmed stopped.
    var recordingLocked = false
    var voiceOn = false
    /// Design review aid: a sheet to open at launch.
    var launchSheet: String? = nil

    // Project the visit is filed under; the bubble at the top can switch it.
    var project = "CODE University" {
        didSet {
            guard project != oldValue else { return }
            // Each project has its own visit: this one is set aside whole (photos, answers, token) and the
            // other project's visit comes back, or a new empty one starts. Nothing crosses over.
            parked[oldValue] = current
            resume(parked.removeValue(forKey: project))
            loadOwnChecklist()
            leaveAgent(spoken: false)
            loadAgentChat()
            syncClientContext()
            if started {
                enqueue { [self] in await refresh() }
            }
        }
    }
    let projects: [(name: String, initials: String, note: String)] = [
        ("CODE University", "CU", "Site visit · running now"),
        ("Smith residence", "JS", "Installation · today 14:00"),
        ("Ravi Rahman", "RR", "Planning"),
    ]
    var projectInitials: String { projects.first { $0.name == project }?.initials ?? "CU" }

    // Engine state. One visit id per visit: a new one after "End visit" and for each project.
    private(set) var sessionID = OnSiteSession.newVisitID()
    /// The office's link to the visit that was ended last, for the home screen.
    private(set) var lastHandoff: Handoff?
    private var parked: [String: ParkedVisit] = [:]
    /// The rep's corrections that the engine has not confirmed yet (key: checklist item).
    private(set) var edits: [String: PendingEdit] = [:]
    private(set) var revision = 0
    private(set) var result: VisitResult?
    private(set) var buildingPriors: BuildingPriors?
    private(set) var schema: ChecklistSchema?
    private(set) var spoken: [SpokenLine] = []
    /// Set when the engine can't be reached or refuses, in the engine's own words.
    var engineNote: String?
    /// True while syncing context.md priors with /api/building-context.
    var syncingContext = false

    // Photos
    var shots: [Shot] = []
    /// The photo the next shot will replace (armed after the engine asks for a retake).
    var retakeOf: UUID?
    /// Photos a retake is replacing, kept until the engine has the new one (key: the new photo).
    private var replacedShots: [UUID: (shot: Shot, index: Int)] = [:]
    var banner: Banner?
    var departureRunning = false

    // Live Mode: on-device clearest-frame picker -> cheap /api/live-gate -> full /api/upload-photo.
    var liveMode = false
    private(set) var liveStatus = "Aim at cabinet, heater or roof"
    private(set) var liveGateChecking = false
    private(set) var liveGateSavedCalls = 0
    private(set) var liveGatePassedCalls = 0
    private(set) var liveGateEngine: String? = nil
    private var liveGateTask: Task<Void, Never>?
    private var lastLiveAutoCapture = Date.distantPast

    // Listening
    var listening = false
    var speechNote: String?
    private let listener = Listener()
    /// Engine calls that change the visit run one after another, so an older answer can never overwrite a newer one.
    private var chain: Task<Void, Never>?


    private func enqueue(_ work: @escaping @MainActor () async -> Void) {
        let previous = chain
        chain = Task { @MainActor in
            await previous?.value
            await work()
        }
    }

    init() {
        let args = UserDefaults.standard
        voiceOn = args.bool(forKey: "voice")
        recording = args.bool(forKey: "rec")
        launchSheet = args.string(forKey: "onsiteSheet")
        if args.object(forKey: "onsite") != nil { isOpen = true }
        loadOwnChecklist()
        loadAgentChat()
        // Design review aid: `-testOwnLine "Measure the garage door"` adds one own line, `-testRemoveFirst YES` takes
        // the checklist's first line off, so the edit state can be seen without tapping.
        if let title = args.string(forKey: "testOwnLine"), !ownLines.contains(where: { $0.title == title }) {
            ownLines.append(OwnLine(title: title, done: false))
            saveOwnChecklist()
        }
    }

    // MARK: The rep's own changes to the checklist (kept on the phone, per project)

    /// Lines the rep added himself: ticked by hand, shown under the engine's sections.
    var ownLines: [OwnLine] = [] { didSet { saveOwnChecklist() } }
    /// Lines of the engine's checklist the rep took off this project's list (by their ids). They can be put back.
    var removedLines: Set<String> = [] { didSet { saveOwnChecklist() } }
    private var loadingOwn = false

    private func loadOwnChecklist() {
        loadingOwn = true
        defer { loadingOwn = false }
        let store = UserDefaults.standard
        ownLines = (store.data(forKey: "ownLines." + project)).flatMap { try? JSONDecoder().decode([OwnLine].self, from: $0) } ?? []
        removedLines = Set(store.stringArray(forKey: "removedLines." + project) ?? [])
    }

    private func saveOwnChecklist() {
        guard !loadingOwn else { return }
        let store = UserDefaults.standard
        if let data = try? JSONEncoder().encode(ownLines) { store.set(data, forKey: "ownLines." + project) }
        store.set(Array(removedLines), forKey: "removedLines." + project)
    }

    func addOwnLine() -> UUID {
        let line = OwnLine()
        ownLines.append(line)
        return line.id
    }

    /// Lines left without a title are not lines.
    func dropEmptyOwnLines() {
        if ownLines.contains(where: { $0.title.trimmingCharacters(in: .whitespaces).isEmpty }) {
            ownLines.removeAll { $0.title.trimmingCharacters(in: .whitespaces).isEmpty }
        }
    }

    /// The engine's lines the rep took off, to offer putting them back.
    var removedRows: [AnswerRow] { engineSections.flatMap(\.rows).filter { removedLines.contains($0.id) } }

    /// The checklist as shown: the engine's sections without the lines the rep took off, then the rep's own lines.
    var sections: [AnswerSection] {
        var out = engineSections.compactMap { section -> AnswerSection? in
            let rows = section.rows.filter { !removedLines.contains($0.id) }
            return rows.isEmpty ? nil : AnswerSection(id: section.id, title: section.title, rows: rows)
        }
        if !ownLines.isEmpty {
            out.append(AnswerSection(id: "own", title: "YOUR OWN LINES", rows: ownLines.map {
                AnswerRow(id: "own:" + $0.id.uuidString, title: $0.title, status: $0.done ? .filled : .missing,
                          source: $0.photoTime.map { "From your photo · \($0)" }, shotID: $0.shotID, kind: .other, editedByRep: true)
            }))
        }
        return out
    }

    // MARK: One visit at a time

    private static func newVisitID() -> String { "ios-" + UUID().uuidString.prefix(8).lowercased() }

    /// Everything that belongs to one visit, so it can be set aside or thrown away as a whole.
    private struct ParkedVisit {
        var sessionID: String
        var revision = 0
        var result: VisitResult?
        var buildingPriors: BuildingPriors?
        var spoken: [SpokenLine] = []
        var shots: [Shot] = []
        var edits: [String: PendingEdit] = [:]
        var lookups: [Lookup] = []
        var searchThreads: [SearchThread] = []
        var notices: [Notice] = []
    }

    private var current: ParkedVisit {
        // A photo still being checked when the visit is set aside can't get its answer any more.
        let settled = shots.map { shot -> Shot in
            // A retake still on its way gives its place back to the photo it was replacing.
            if let kept = replacedShots[shot.id] { return kept.shot }
            guard shot.status == .checking else { return shot }
            var shot = shot
            shot.status = .notChecked
            shot.headline = "Not checked"
            shot.reason = "The check was interrupted. Take the photo again."
            return shot
        }
        return ParkedVisit(sessionID: sessionID, revision: revision, result: result,
                           buildingPriors: buildingPriors, spoken: spoken, shots: settled, edits: edits, lookups: lookups,
                           searchThreads: searchThreads, notices: notices)
    }

    /// Puts a visit on screen: a parked one, or (nil) a new empty one with its own id.
    private func resume(_ visit: ParkedVisit?) {
        let visit = visit ?? ParkedVisit(sessionID: Self.newVisitID())
        stopListening()
        sessionID = visit.sessionID
        revision = visit.revision
        result = visit.result
        buildingPriors = visit.buildingPriors
        spoken = visit.spoken
        shots = visit.shots
        edits = visit.edits
        // Line numbers start again in a new visit, so a lookup kept from the last one would show under its lines.
        lookups = visit.lookups
        searchThreads = visit.searchThreads
        notices = visit.notices
        unseenNotices = 0
        suggestions = []
        suggestedBefore = []
        suggestAskedFor = ""
        consentStored = false
        settledConflicts = [:]
        settleAsked = [:]
        lookingUp = []
        lookupChain = nil
        replacedShots = [:]
        chain = nil
        liveGateTask?.cancel()
        liveGateTask = nil
        liveGateChecking = false
        liveMode = false
        liveGateSavedCalls = 0
        liveGatePassedCalls = 0
        liveGateEngine = nil
        liveStatus = "Aim at cabinet, heater or roof"
        lastLiveAutoCapture = Date.distantPast
        voice.stop()
        retakeOf = nil
        banner = nil
        engineNote = nil
        speechNote = nil
        liveText = ""
        hearing = false
        nextPiece = 0
        nextToShow = 0
        written = [:]
        installerLevel = 0
        svlog("visit on screen: \(sessionID), \(shots.count) photos")
    }

    /// Where the office reads this visit: what was filled, each with its photo or quote.
    var handoffURL: URL? { result == nil ? nil : Backend.handoffURL(visit: sessionID) }

    /// "End visit": the office's link is kept, and the next visit starts empty with its own id.
    func endVisit() {
        if let url = handoffURL {
            // Only photos the engine really has count as handed over.
            lastHandoff = Handoff(project: project, url: url, photos: shots.filter { $0.photoID != nil }.count,
                                  open: openCount, notCaptured: notCaptured.count)
        }
        recording = false
        recordingLocked = false
        liveMode = false
        liveGateTask?.cancel()
        liveGateTask = nil
        svlog("visit ended: \(sessionID), handoff \(handoffURL == nil ? "none" : "ready")")
        resume(nil)
        started = false
    }

    // MARK: Start

    func start() {
        svlog("on-site mode opened, session \(sessionID), engine \(Backend.baseURL.absoluteString)")
        started = true
        prepare()
        // The agent's short lines are fetched once and kept, so its first "Got it." needs no request.
        loadVoiceClips()
        // Design review aid: `-testPhoto /path/on/the/mac.jpg` sends a file through the real path (simulator).
        if let said = UserDefaults.standard.string(forKey: "testSay"), spoken.isEmpty {
            // Design review aid: `-testSay "Installer: … | Customer: …"` feeds spoken lines through the real checklist path (simulator).
            // Consent is stored first, as "Listen" does: the relay answers a lookup only for a visit that has it.
            let visit = sessionID
            Task { @MainActor in
                let _: SessionResponse? = try? await Backend.post("/api/consent", ["session_id": visit, "consent": true, "ai_disclosed": true])
                guard visit == sessionID else { return }
                for part in said.split(separator: "|") {
                    let line = part.trimmingCharacters(in: .whitespaces)
                    // Through `heard`, like real speech, so "hey agent" can be tried in the simulator too.
                    if line.hasPrefix("Installer:") {
                        heard(String(line.dropFirst(10)).trimmingCharacters(in: .whitespaces), speaker: "Installer")
                    } else if line.hasPrefix("Customer:") {
                        heard(String(line.dropFirst(9)).trimmingCharacters(in: .whitespaces), speaker: "Customer")
                    } else {
                        heard(line, speaker: "Installer")
                    }
                }
            }
        }
        if let path = UserDefaults.standard.string(forKey: "testPhoto"), shots.isEmpty, let image = UIImage(contentsOfFile: path) {
            addPhoto(image)
        }
    }

    /// Loads the checklist and this visit as the engine has it, if they are not here yet. Also called from the
    /// project page, so the checklist there is the same one on-site mode fills.
    func prepare() {
        // Neither call goes into the queue of calls that change the visit: a photo taken in the first second
        // is sent at once instead of waiting behind them. The engine keeps the order (an older answer never
        // overwrites a newer one, and `take` drops a lower revision).
        if schema == nil {
            Task { @MainActor in
                if let template: ChecklistSchema = try? await Backend.get("/api/schema") { schema = template }
            }
        }
        if result == nil {
            // Also after "End visit": the template is known, the new visit itself is not yet.
            Task { @MainActor in await refresh() }
        }
    }

    func refresh() async {
        let visit = sessionID
        let photosBefore = knownPhotos
        do {
            let response: SessionResponse = try await Backend.post("/api/analyze", [
                "session_id": visit, "mode": "gemini", "check_stage": "mid_visit",
                "client_context_md": clientContext, "company_context_md": companyContext,
            ], timeout: 120)
            guard visit == sessionID else { return }
            await noticeLoss(response.visitMeta, sentWith: photosBefore, visit: visit)
            guard visit == sessionID else { return }
            take(response.result, response.revision)
            engineNote = nil
        } catch {
            guard visit == sessionID, !Backend.wasCancelled(error) else { return }
            engineNote = "Can't reach the engine: \(error.localizedDescription)"
        }
    }

    /// "Before you leave": the engine's departure check over everything captured.
    func departureCheck() async {
        departureRunning = true
        defer { departureRunning = false }
        await chain?.value
        // A conversation sync in flight would move the visit under the check. Wait for that pass (15 s at
        // most), not for the conversation to end: with listening on there may always be a next one.
        for _ in 0..<150 where transcribing { try? await Task.sleep(nanoseconds: 100_000_000) }
        let visit = sessionID
        let photosBefore = knownPhotos
        do {
            var response = try await askLeaveCheck(visit)
            await noticeLoss(response.visitMeta, sentWith: photosBefore, visit: visit)
            guard visit == sessionID else { return }
            if response.staleDiscarded == true, visit == sessionID {
                // The visit moved on the engine since the app last heard (consent stored, a photo checked):
                // the engine skipped the check and sent the visit as it is. Take that and ask once more.
                svlog("leave check: the engine is at revision \(response.revision ?? -1), the app sent \(revision); asking again")
                take(response.result, response.revision)
                response = try await askLeaveCheck(visit)
            }
            guard visit == sessionID else { return }
            take(response.result, response.revision)
            // Still skipped: say so. The list on screen is the visit as it is, not the final check.
            engineNote = response.staleDiscarded == true
                ? "The final check didn't run because the visit was still changing. Close this and open it again."
                : nil
        } catch {
            // Closing the sheet gives the check up: that is not a failure to show.
            guard visit == sessionID, !Backend.wasCancelled(error) else { return }
            engineNote = "The final check didn't run: \(error.localizedDescription)"
        }
    }

    /// Fast Scope 2 context sync (<50 ms, zero Gemini calls): sends context.md to /api/building-context
    /// and updates quiet inspection cues & non-blocking drift notes immediately.
    func syncClientContext() {
        let md = clientContext
        let sid = sessionID
        // Through the one queue, like every call that changes the visit, so answers arrive in the order asked.
        enqueue { [self] in
            guard sid == sessionID else { return }
            syncingContext = true
            defer { syncingContext = false }
            do {
                let response: BuildingContextResponse = try await Backend.post("/api/building-context", [
                    "session_id": sid,
                    "client_context_md": md,
                ], timeout: 20)
                guard sid == sessionID else { return }
                if let priors = response.buildingPriors ?? response.result?.buildingPriors {
                    withAnimation(.snappy) { buildingPriors = priors }
                }
                if let res = response.result {
                    take(res, response.revision)
                } else if let rev = response.revision, rev > revision {
                    revision = rev
                }
            } catch {
                // Non-blocking: context.md will still travel with the next photo or check.
            }
        }
    }

    private func askLeaveCheck(_ visit: String) async throws -> SessionResponse {
        try await Backend.post("/api/analyze", [
            "session_id": visit, "mode": "gemini", "check_stage": "departure",
            "expected_revision": revision, "client_context_md": clientContext, "company_context_md": companyContext,
        ], timeout: 180)
    }

    // MARK: A visit the engine lost

    /// The engine's ids of the photos on screen, and of one a retake is replacing.
    private var knownPhotos: Set<String> {
        Set(shots.compactMap(\.photoID) + replacedShots.values.compactMap { $0.shot.photoID })
    }
    private var readingLostVisit = false

    /// The engine keeps visits in memory: after a restart it makes the visit anew, empty, on the next call,
    /// and the app would go on showing photos the engine no longer has. An answer that lists none of the
    /// photos the engine had accepted is the sign (`VisitMeta.lost`). The visit is read once more before
    /// anything is dropped, so a late answer can never be taken for a lost visit. Nothing is sent again by
    /// itself: the rep's corrections and the verdicts already shown belonged to the lost visit.
    /// Returns the sentence it put on screen, for a caller whose own answer would cover it.
    @discardableResult
    private func noticeLoss(_ meta: VisitMeta?, sentWith known: Set<String>, visit: String) async -> Banner? {
        // The photos in doubt are fixed here: an answer that arrives during the read below must not clear them.
        let dead = known.union(knownPhotos)
        guard visit == sessionID, !readingLostVisit, let meta, meta.lost(known: dead) else { return nil }
        readingLostVisit = true
        defer { readingLostVisit = false }
        guard let now: SessionResponse = try? await Backend.get("/api/session", query: ["session_id": visit]),
              visit == sessionID, let fresh = now.visitMeta, fresh.lost(known: dead) else { return nil }
        let gone = shots.filter { $0.photoID.map(dead.contains) ?? false }
        let corrected = !edits.isEmpty || (result?.items ?? [:]).values.contains { ($0.evidence ?? []).contains { $0.type == "user_edit" } }
        svlog("visit \(visit): the engine no longer has its photos, \(gone.count) to take again")
        withAnimation(.snappy) { shots.removeAll { shot in gone.contains { $0.id == shot.id } } }
        replacedShots = [:]
        if let target = retakeOf, shot(target) == nil { retakeOf = nil }
        edits = [:]
        // The visit the engine made anew counts its revisions from the start.
        revision = 0
        take(now.result, now.revision)
        let again = gone.count == 1 ? "Take the photo again." : "Take the \(gone.count) photos again."
        let sentence = Banner(status: .retake, title: "The engine lost this visit's photos",
                              message: "It was restarted. " + again + (corrected ? " Your corrections are gone too." : "")
                                  + (spoken.isEmpty ? "" : " What was said is kept."), persistent: true,
                              say: "Photos lost. Take them again.")
        show(sentence)
        if listening {
            // The relay only writes down speech for a visit whose consent the engine has stored.
            let stored: SessionResponse? = try? await Backend.post("/api/consent", ["session_id": visit, "consent": true, "ai_disclosed": true])
            if visit == sessionID, let moved = stored?.revision, moved > revision { revision = moved }
        }
        if visit == sessionID, !spoken.isEmpty { syncTranscript() }
        return sentence
    }

    private func take(_ newResult: VisitResult?, _ newRevision: Int?) {
        if let newRevision, newRevision < revision { return }
        if let newRevision { revision = newRevision }
        guard let newResult else { return }
        // The tasks that come from what was said (not the photo ones: those have their own notifications).
        let before = Dictionary(saidTasks.map { (taskKey($0), task(for: $0).title) }, uniquingKeysWith: { first, _ in first })
        withAnimation(.snappy) {
            result = newResult
            if let priors = newResult.buildingPriors {
                buildingPriors = priors
            }
        }
        let now = saidTasks
        let nowKeys = Set(now.map(taskKey))
        // A new task: the short line on the banner and the checklist, the engine's whole explanation in Info.
        if let new = now.first(where: { before[taskKey($0)] == nil }) {
            let words = task(for: new)
            show(Banner(status: .toConfirm, title: words.title, message: words.why ?? "Open the checklist for the detail.",
                        opensChecklist: true, persistent: true), detail: Screen.onScreen(new.text))
        }
        // A task that is gone: the conversation settled it, so it left the checklist by itself.
        for (key, title) in before where !nowKeys.contains(key) && !(result?.flags ?? []).contains(where: { taskKey($0) == key && agreedLater($0) }) {
            let answer = result?.items?[key]
            let value = answer?.value?.text.map { " Now: \($0)." } ?? ""
            show(Banner(status: .checked, title: "Settled", message: "\(title): no longer open.\(value)", opensChecklist: true))
        }
    }

    /// Checklist tasks that come from the conversation or a rule, not from a photo: these appear and settle as people talk.
    private var saidTasks: [Flag] { problems.filter { $0.type != "missing" && $0.photoFile == nil } }
    private func taskKey(_ flag: Flag) -> String { flag.targetItemID ?? flag.id }

    /// A checklist line as a task: a short title saying what to do, and one sentence saying why it is on the list.
    /// The engine's whole explanation stays in Info and in the task's detail.
    func task(for flag: Flag) -> (title: String, why: String?) {
        guard flag.photoIssue == nil, flag.bundle == nil, !flag.sealedCover, flag.type != "missing" else {
            return (flag.headline, flag.detail)
        }
        let why = Flag.firstSentence(Screen.onScreen(flag.text)) ?? Screen.onScreen(flag.action)
        if let item = flag.targetItemID, let name = result?.items?[item]?.title ?? schemaTitle(item) {
            return ((flag.type == "conflict" ? "Revise the " : "Check the ") + Flag.shortName(name), why)
        }
        switch flag.type {
        case "conflict": return ("Two things don't match", why)
        case "overlooked": return ("Something was left out", why)
        case "engineering_constraint": return ("A technical limit to check", why)
        default: return (flag.headline.count <= 48 ? flag.headline : "Something to check", why)
        }
    }

    private func schemaTitle(_ itemID: String) -> String? {
        for block in schema?.blocks ?? [] {
            for segment in block.segments ?? [] {
                if let item = (segment.items ?? []).first(where: { $0.id == itemID }) { return item.title }
            }
        }
        return nil
    }

    private static func clock(_ seconds: Double?) -> String {
        guard let seconds else { return "" }
        return String(format: "%d:%02d", Int(seconds) / 60, Int(seconds) % 60)
    }

    // MARK: Photos

    func shot(_ id: UUID?) -> Shot? { shots.first { $0.id == id } }

    /// Takes a photo from the camera or the library, runs instant on-phone ClientQA (<15 ms),
    /// shows immediate checking feedback, and sends the photo to the engine.
    func addPhoto(_ image: UIImage) {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        let replaced = shot(retakeOf)
        let replacedAt = shots.firstIndex { $0.id == replaced?.id }
        if let replaced {
            shots.removeAll { $0.id == replaced.id }
        }
        retakeOf = nil
        if banner?.shotID != nil { banner = nil }

        let prepared = image.preparedForUpload()
        let qa = ClientQA.evaluate(prepared)

        var shot = Shot(time: formatter.string(from: Date()))
        shot.image = prepared
        shot.clientQA = qa
        if let localHint = qa?.hintLine {
            shot.reason = localHint
        }
        withAnimation(.snappy) { shots.append(shot) }
        let id = shot.id
        let oldPhotoID = replaced?.photoID
        // The replaced photo is kept aside until the engine has the new one: a failed retake puts it back.
        if let replaced, let replacedAt, replaced.photoID != nil { replacedShots[id] = (replaced, replacedAt) }

        // The photo is on screen at once with the verdict's shape while the engine checks: the phone's own
        // quick look if it found something, else a skeleton where the two lines will be (BannerCard).
        show(Banner(status: .checking, title: "Checking the photo", message: qa?.hintLine ?? "", shotID: id, persistent: true,
                    say: "Photo captured. Checking."))

        enqueue { [self] in await upload(id, replacing: oldPhotoID) }
    }

    private func upload(_ id: UUID, replacing oldPhotoID: String?) async {
        guard let currentShot = shot(id), let data = currentShot.image?.jpegData(compressionQuality: 0.8) else { return }
        let visit = sessionID
        let photosBefore = knownPhotos
        do {
            var payload: [String: Any?] = [
                "session_id": visit,
                "upload_id": id.uuidString,
                "data_url": "data:image/jpeg;base64," + data.base64EncodedString(),
                "object_label": "primary",
                "supersedes_photo_id": oldPhotoID,
                "check_stage": "mid_visit",
                "client_context_md": clientContext, "company_context_md": companyContext,
            ]
            if let qaPayload = currentShot.clientQA?.payload {
                payload["client_quality"] = qaPayload
            }
            // The engine's checklist does not know the rep's own lines, so the same photo is also put to the relay
            // against the ones still open ("Photo of the power outlets"), side by side with the engine's check.
            let ownMatch = matchOwnLine(currentShot.image, visit: visit)
            // One more try if it fails: the same upload id, so the engine never keeps the photo twice.
            let response: UploadResponse
            do {
                response = try await Backend.post("/api/upload-photo", payload)
            } catch let failure where Backend.neverArrived(failure) {
                svlog("photo: first try never arrived (\(failure.localizedDescription)), trying once more")
                try? await Task.sleep(for: .seconds(1.5))
                response = try await Backend.post("/api/upload-photo", payload)
            }
            guard visit == sessionID else { return }
            let lost = await noticeLoss(response.visitMeta, sentWith: photosBefore, visit: visit)
            guard visit == sessionID else { return }
            replacedShots[id] = nil
            let own = await ownMatch?.value
            guard visit == sessionID else { return }
            apply(response, to: id, ownLine: own)
            engineNote = nil
            // This photo's own verdict is on its card; the sentence about the lost ones stays readable.
            if let lost { withAnimation(.snappy) { banner = lost } }
        } catch {
            guard visit == sessionID else { return }
            if let kept = replacedShots.removeValue(forKey: id) {
                // The retake never reached the engine, so the engine still has the earlier photo: show that one again.
                let old = kept.shot
                withAnimation(.snappy) {
                    shots.removeAll { $0.id == id }
                    shots.insert(old, at: min(kept.index, shots.count))
                    retakeOf = old.id
                }
                show(Banner(status: .notChecked, title: "Retake not checked",
                            message: "It didn't reach the engine, so the earlier photo is kept. Take it again.", shotID: old.id, persistent: true,
                            say: "Not checked. Take it again."))
                return
            }
            update(id) {
                $0.status = .notChecked
                $0.headline = "Not checked"
                $0.reason = "The photo didn't reach the engine (\(error.localizedDescription)). Nothing is claimed about it. Take it again when you have signal."
            }
            show(Banner(status: .notChecked, title: "Photo not checked",
                        message: "It didn't reach the engine. Nothing is claimed about it.", shotID: id, persistent: true,
                        say: "Not checked. Take it again."))
        }
    }

    /// Which of the rep's own open lines a photo fulfils, asked of the relay (`POST /stt/own`). Nil when there are
    /// no open own lines; the task gives nil when the photo fulfils none or the relay did not answer.
    private func matchOwnLine(_ image: UIImage?, visit: String) -> Task<UUID?, Never>? {
        let open = ownLines.filter { !$0.done && !$0.title.trimmingCharacters(in: .whitespaces).isEmpty }
        guard !open.isEmpty, let data = image?.preparedForUpload(maxSide: 768).jpegData(compressionQuality: 0.75) else { return nil }
        let lines: [[String: Any]] = open.map { ["id": $0.id.uuidString, "title": $0.title] }
        return Task { @MainActor in
            struct Reply: Decodable { let id: String?; let shows: String? }
            guard let reply: Reply = try? await Backend.post("/stt/own", [
                "session_id": visit, "lines": lines, "data_url": "data:image/jpeg;base64," + data.base64EncodedString(),
            ], timeout: 12), let found = reply.id, let id = UUID(uuidString: found) else { return nil }
            svlog("own line: the photo shows '\(reply.shows ?? "")' and fulfils one of the rep's own lines")
            return id
        }
    }

    private func apply(_ response: UploadResponse, to id: UUID, ownLine: UUID? = nil) {
        let nudge = response.nudge
        svlog("photo: engine says status=\(nudge?.status ?? "nil") category=\(nudge?.category ?? "nil") issues=\(nudge?.qualityIssues ?? []) boxes=\(nudge?.boxes?.count ?? 0)")
        let status: CheckStatus
        switch nudge?.status {
        case "ok": status = .checked
        case "retake", "not_site_photo": status = .retake
        case "specialist_review": status = .person
        case "cannot_tell": status = .cantTell
        default: status = .notChecked
        }
        // A photo of something the checklist does not ask for (a mug, the garden, an inverter with no slot):
        // the engine files it under "other" or "unusable". That is not a problem to solve, so it is tagged "Not needed".
        let offTopic = ["other", "unusable"].contains(nudge?.category ?? "") || (nudge?.qualityIssues ?? []).contains("off_topic_cannot_tell")
        let notNeeded = offTopic && (status == .cantTell || status == .checked)
        let title = Self.title(for: nudge)
        // The words on screen: the flaw in plain words and what to do; never the heater's year (Verdict.swift).
        let verdict = Verdict.photo(status: nudge?.status, category: nudge?.category, issues: nudge?.qualityIssues ?? [],
                                    hazards: nudge?.hazards ?? [], hint: nudge?.silentHint, receipt: nudge?.receiptText ?? response.receipt,
                                    manufacturer: nudge?.manufacturer, model: nudge?.heaterModel)
        update(id) {
            $0.photoID = response.photoID
            $0.file = response.file
            $0.status = notNeeded ? .notNeeded : status
            $0.title = (notNeeded && title == "Other") ? "Photo" : title
            $0.headline = notNeeded ? "Not needed" : verdict.title
            $0.reason = notNeeded ? "This photo doesn't show anything the checklist asks for. It stays in Photos and isn't used." : verdict.line
            $0.boxes = (nudge?.boxes ?? []).map { box in
                var box = box
                box.label = Screen.onScreen(box.label, category: nudge?.category)
                return box
            }
            $0.hazards = nudge?.hazards ?? []
            $0.issues = nudge?.qualityIssues ?? []
            $0.manufacturer = nudge?.manufacturer
            $0.heaterModel = nudge?.heaterModel
            $0.serialNumber = nudge?.serialNumber
            $0.latency = nudge?.latency
        }
        take(response.result, response.revision)
        refreshSuggestions()

        // The photo fulfils one of the rep's own lines: that line is ticked, with this photo as its proof.
        if let ownLine, let index = ownLines.firstIndex(where: { $0.id == ownLine }) {
            let line = ownLines[index].title
            withAnimation(.snappy) {
                ownLines[index].done = true
                ownLines[index].shotID = id
                ownLines[index].photoTime = shot(id)?.time
            }
            // For the engine's checklist this photo may be "not needed"; for the rep's own line it is the answer.
            if notNeeded || status == .cantTell {
                update(id) {
                    $0.status = .checked
                    $0.title = "Your own line"
                    $0.headline = line
                    $0.reason = "This photo ticked your own checklist line."
                }
                show(Banner(status: .checked, title: "Done: \(line)", message: "Ticked on your checklist from this photo.", shotID: id,
                            say: "Done. \(Flag.firstSentence(line) ?? line)"))
                return
            }
            // The engine wants this photo too: its verdict is shown below, and the tick is kept in Info.
            keep(Banner(status: .checked, title: "Done: \(line)", message: "Ticked on your checklist from this photo.", shotID: id))
        }

        if notNeeded {
            show(Banner(status: .notNeeded, title: "Not needed", message: "This photo doesn't show anything the checklist asks for.", shotID: id,
                        say: "Not needed."))
            return
        }
        switch status {
        case .retake:
            retakeOf = id
            show(Banner(status: .retake, title: verdict.title, message: verdict.line, shotID: id, persistent: true,
                        say: verdict.say ?? "Take it again."))
        case .cantTell:
            show(Banner(status: .cantTell, title: verdict.title, message: verdict.line, shotID: id, persistent: true,
                        say: verdict.say ?? "Can't tell what that is."))
        case .person:
            // A note for the planner stays silent (`say` is nil for it), with one exception: a closed cabinet is
            // something the rep standing in front of it has to do now, so it is said: "Cabinet's closed. Open it."
            let closed = shot(id).map { $0.coverClosed && !$0.sealed } ?? false
            show(Banner(status: .person, title: verdict.title, message: verdict.line, shotID: id, say: closed ? verdict.say : nil))
        case .checked:
            show(Banner(status: .checked, title: verdict.title, message: verdict.line, shotID: id, say: verdict.say))
        default:
            show(Banner(status: .notChecked, title: "Photo not checked", message: verdict.line, shotID: id, persistent: true,
                        say: "Not checked. Take it again."))
        }
    }

    private static func title(for nudge: Nudge?) -> String {
        switch nudge?.category {
        case "meter_cabinet": return "Meter cabinet"
        case "meter_180": return "Meter 1.8.0 reading"
        case "hak", "hak_connection_box": return "Service connection box"
        case "roof", "roof_surface": return "Roof"
        case "roof_tile": return "Roof tile"
        case "scaffolding": return "Scaffolding area"
        case "solar_thermal": return "Solar thermal"
        case "heating", "heating_system": return "Heating"
        case "heating_nameplate": return "Heating nameplate"
        case "indoor_hp_location": return "Indoor unit location"
        case "outdoor_hp_location": return "Outdoor unit location"
        case "wall_penetration_inside", "wall_penetration_outside": return "Wall penetration"
        default:
            if let label = Screen.onScreen(nudge?.receiptLabel, category: nudge?.category) { return label.prefix(1).uppercased() + label.dropFirst() }
            return "Photo"
        }
    }

    private func update(_ id: UUID, _ change: (inout Shot) -> Void) {
        guard let i = shots.firstIndex(where: { $0.id == id }) else { return }
        withAnimation(.snappy) { change(&shots[i]) }
    }

    /// "Keep anyway": the salesperson overrules a retake request.
    func keep(_ id: UUID) {
        if retakeOf == id { retakeOf = nil }
        if banner?.shotID == id { banner = nil }
        if shot(id)?.coverClosed == true {
            // "It's sealed or locked": nothing more to do here; the electrician checks behind it.
            update(id) {
                $0.sealed = true
                $0.status = .person
                $0.headline = "Sealed or locked"
                $0.reason = "Left closed. The electrician will check what is behind it."
            }
        }
    }

    /// The card was swiped away.
    func dismissBanner() {
        withAnimation(.snappy) { banner = nil }
    }

    func armRetake(_ id: UUID) {
        withAnimation(.snappy) { retakeOf = id }
    }

    // MARK: Live Mode (cheap pre-gate before full 4 s photo check)

    /// Toggles continuous hands-free Live Mode. It is a recording (Samo, 29 Nov 07:40): switching it on puts the
    /// camera into the locked recording state (red shutter, the recording pill), and stopping the recording,
    /// from the shutter or from the chip, ends it.
    func toggleLiveMode() {
        withAnimation(.snappy) {
            if liveMode {
                liveMode = false
                liveGateTask?.cancel()
                liveGateTask = nil
                liveGateChecking = false
                recording = false
                recordingLocked = false
            } else {
                liveMode = true
                liveStatus = "Scanning — hold steady"
                lastLiveSaid = ""
                lastLiveSpoken = .distantPast
                recording = true
                recordingLocked = true
            }
        }
        svlog("live: mode \(liveMode ? "ON" : "off")")
        // Nobody watches the small chip while walking around: with the agent on, Live Mode talks.
        if liveMode { sayLive("Live mode on.", gap: 0) }
    }

    /// The last thing the agent said in Live Mode, and when: the same hint is not repeated back to back, and
    /// hints keep a few seconds apart so the agent does not talk over itself.
    private var lastLiveSaid = ""
    private var lastLiveSpoken = Date.distantPast

    /// Says a Live Mode hint aloud when the agent is on. The chip shows every hint; the voice says one only when
    /// it is new, or the same one again after 20 s, and never while it is still speaking.
    private func sayLive(_ text: String, gap: TimeInterval = 6) {
        // Only what to do, in a few words: "Too dark — turn on a light" is said as "Turn on a light."
        let line = Verdict.said(text) ?? ""
        guard voiceOn, liveMode || recording, !agentSpeaking, !line.isEmpty else { return }
        let since = Date().timeIntervalSince(lastLiveSpoken)
        guard since >= gap, line != lastLiveSaid || since > 20 else { return }
        lastLiveSaid = line
        lastLiveSpoken = Date()
        svlog("live: saying '\(line)'")
        speak(line, for: nil)
    }

    /// Instant on-device hint from the camera queue (focusing, too dark, heavy glare) — zero network calls.
    func setLiveLocalHint(_ hint: String) {
        guard liveMode || recording, checkingCount == 0, !liveGateChecking else { return }
        liveStatus = hint
        // Shown on the chip only. The phone's own guesses ("too dark", "glare") are not said: in a dim room they
        // come again and again, in the rep's ear, while the photo may be fine (Samo, 29 Nov 07:40).
    }

    /// Sends the single clearest candidate frame from the rolling camera window to `POST /api/live-gate`
    /// (outside `chain`, so it never blocks uploads or speech). Fires `onCapture` (full high-res still ->
    /// `/api/upload-photo`) ONLY when the gate says the frame is both needed for the visit and clear enough.
    func evaluateLiveFrame(_ image: UIImage, qa: ClientQAResult, onCapture: @escaping @MainActor () -> Void) {
        guard liveMode || recording else { return }
        guard !liveGateChecking, checkingCount == 0 else { return }
        guard Date().timeIntervalSince(lastLiveAutoCapture) > 3.5 else { return }
        guard let data = image.preparedForUpload(maxSide: 448).jpegData(compressionQuality: 0.72) else { return }

        let visit = sessionID
        liveGateChecking = true
        liveGateTask?.cancel()
        liveGateTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.liveGateChecking = false }
            do {
                let response: LiveGateResponse = try await Backend.post("/api/live-gate", [
                    "session_id": visit,
                    "data_url": "data:image/jpeg;base64," + data.base64EncodedString(),
                    "client_quality": qa.payload,
                ], timeout: 6)
                guard visit == self.sessionID, self.liveMode || self.recording else { return }
                self.liveGateEngine = response.engine
                svlog("live-gate: send=\(response.send ?? false) needed=\(response.needed ?? false) clear=\(response.clear ?? false) engine=\(response.engine ?? "?") ms=\(response.latencyMs ?? -1)")
                if response.send == true {
                    self.liveGatePassedCalls += 1
                    self.lastLiveAutoCapture = Date()
                    self.liveStatus = "Clear shot — checking full photo"
                    // The photo it now takes is announced like any other: "Photo captured. Checking."
                    onCapture()
                } else {
                    self.liveGateSavedCalls += 1
                    self.liveStatus = Screen.onScreen(response.hint) ?? "Aim at cabinet, heater or roof"
                    // The gate's own hint ("Move closer to the nameplate"): said when it is about a thing the
                    // visit needs. A frame of something the checklist does not ask for stays silent.
                    if response.needed == true, let hint = Screen.onScreen(response.hint) { self.sayLive(hint) }
                }
            } catch {
                guard visit == self.sessionID, !Backend.wasCancelled(error) else { return }
                if error.localizedDescription.contains("404") {
                    self.liveStatus = "Live gate not deployed on server yet"
                } else {
                    self.liveStatus = "Hold steady…"
                }
            }
        }
    }

    // MARK: Notification centre (everything that was shown during this visit, with its time)

    /// Every notification of this visit, oldest first.
    private(set) var notices: [Notice] = []
    /// How many came in since the notification centre was last open.
    private(set) var unseenNotices = 0

    func noticesSeen() { unseenNotices = 0 }

    /// The timeline: notifications less than a minute and a half apart form one block. Newest block first.
    func noticeGroups(_ shown: [Notice]) -> [NoticeGroup] {
        var groups: [[Notice]] = []
        for notice in shown {
            if let last = groups.last?.last, notice.time.timeIntervalSince(last.time) < 90 {
                groups[groups.count - 1].append(notice)
            } else {
                groups.append([notice])
            }
        }
        return groups.reversed().map { NoticeGroup(notices: $0.reversed()) }
    }

    private func keep(_ banner: Banner, detail: String? = nil) {
        // "Checking the photo" is only a moment; the verdict that follows is what is kept.
        guard banner.status != .checking else { return }
        let kind: Notice.Kind = banner.opensAgent ? .agent : banner.opensSearches ? (["doc.text", "square.and.pencil"].contains(banner.icon) ? .notes : .search)
            : banner.shotID != nil ? .photo : .checklist
        let urgent: Bool
        if let status = banner.status {
            urgent = [.retake, .cantTell, .toConfirm, .notChecked].contains(status)
        } else {
            urgent = banner.tone == Palette.redDark
        }
        notices.append(Notice(time: Date(), banner: banner, kind: kind, urgent: urgent, detail: detail))
        unseenNotices += 1
    }

    /// `detail`: the long explanation, kept in Info with the notification.
    func show(_ new: Banner, detail: String? = nil) {
        keep(new, detail: detail)
        withAnimation(.snappy) { banner = new }
        // The agent says the short line when there is one. Without one, only what the rep has to act on is
        // read out (a retake, a photo that can't be told, one not checked); conflicts and planner notes stay silent.
        if let line = new.say {
            speak(line, for: new.id)
        } else if let status = new.status, status.spokenAloud {
            speak(Verdict.said(new.message) ?? new.message, for: new.id)
        }
        // Every card goes away by itself after three seconds (Samo, 29 Nov 09:40); it stays in Info. Only
        // "Checking the photo" waits for its verdict, which replaces it.
        guard new.status != .checking else { return }
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(3))
            if banner?.id == new.id { withAnimation(.snappy) { banner = nil } }
        }
    }

    var attentionCount: Int { shots.filter { $0.status.needsAttention }.count }
    var checkingCount: Int { shots.filter { $0.status == .checking }.count }

    // MARK: Checklist, as the engine has it

    /// What is still needed, in the engine's words (blocking flags only; context cues NEVER inflate openCount).
    var needs: [Flag] { problems + notCaptured }
    /// Flags that may be shown: never the heater's age, and no conflict on an answer the rep has set himself.
    private var shownFlags: [Flag] {
        (result?.flags ?? []).filter { flag in
            guard flag.shown else { return false }
            if flag.type == "conflict", let item = flag.targetItemID, setByRep(item) { return false }
            return true
        }
    }
    /// Problems in what was captured that the rep can fix here (a retake, a conflict): the red count.
    var problems: [Flag] { shownFlags.filter { $0.type != "missing" && (!$0.forPlanner || fixableHere($0)) && !settled($0) } }
    /// What the checklist still wants and nobody has photographed yet: listed, never counted in red.
    var notCaptured: [Flag] { shownFlags.filter { $0.type == "missing" && !$0.forPlanner } }
    /// What the engine noticed for the planner (an old meter cabinet, a closed cover): shown, nothing to do on site.
    var plannerNotes: [Flag] { shownFlags.filter { $0.forPlanner && !fixableHere($0) } }

    /// The photo a flag is about, when it names one of this visit's photos.
    func shot(for flag: Flag) -> Shot? {
        guard let file = flag.photoFile else { return nil }
        return shots.last { $0.file == file }
    }

    /// A closed cabinet the installer has not yet called sealed: theirs to open and photograph again.
    private func fixableHere(_ flag: Flag) -> Bool {
        guard flag.photoIssue != nil, let shot = shot(for: flag) else { return false }
        return shot.coverClosed && !shot.sealed
    }

    /// The installer already dealt with it (said the cabinet is sealed).
    private func settled(_ flag: Flag) -> Bool {
        (shot(for: flag)?.sealed == true && !flag.forPlanner) || agreedSince(flag) || agreedLater(flag)
    }

    /// A conflict settles itself: after the moment it arose, the people in the room agreed on an answer the
    /// checklist can take. Seen from the engine's own answer: the item is filled with a value, it does not ask
    /// for a planner's confirmation, and its evidence was said later than everything the conflict quotes.
    /// A conflict whose evidence carries no time can't be judged this way and stays.
    private func agreedSince(_ flag: Flag) -> Bool {
        guard flag.type == "conflict", flag.photoFile == nil, let item = flag.targetItemID, let answer = result?.items?[item],
              answer.status == "filled", answer.value?.text?.isEmpty == false, answer.needs_planner_confirm != true,
              let raised = (flag.evidence ?? []).compactMap(\.timeSeconds).max(),
              let agreed = (answer.evidence ?? []).filter({ $0.type == "transcript" || $0.type == "voice_note" }).compactMap(\.timeSeconds).max()
        else { return false }
        return agreed > raised
    }
    var openCount: Int { problems.count }

    /// The leave list: first what the offer needs, last what can wait for the installation.
    var neededForOffer: [Flag] { needs.filter { !$0.canWait } }
    var canWaitForInstall: [Flag] { needs.filter(\.canWait) }

    /// The rep set this checklist item (saved by the engine, or still on its way).
    private func setByRep(_ itemID: String) -> Bool {
        if edits[itemID] != nil { return true }
        return (result?.items?[itemID]?.evidence ?? []).contains { $0.type == "user_edit" }
    }

    /// The room the last photo was taken in, as the engine sorted it.
    private var hereZone: (key: String, zone: VisitResult.Zone)? {
        guard let file = shots.last(where: { $0.file != nil })?.file else { return nil }
        guard let found = result?.zones?.first(where: { ($0.value.photos ?? []).contains(file) }) else { return nil }
        return (found.key, found.value)
    }

    /// Its name in plain words, for "Still needed here".
    var hereName: String? {
        switch hereZone?.key {
        case "roof": return "Roof"
        case "meter_hak": return "Meter cabinet"
        case "heating_access": return "Boiler room"
        case "outdoor_hp": return "Outdoor unit"
        default: return nil
        }
    }

    /// What is still needed in that room, so it gets done before walking on.
    var needsHere: [Flag] {
        guard hereName != nil, let codes = hereZone?.zone.flags else { return [] }
        return needs.filter { flag in flag.code.map(codes.contains) ?? false }
    }

    /// Everything else that is still needed.
    var needsElsewhere: [Flag] {
        let here = Set(needsHere.map(\.id))
        return needs.filter { !here.contains($0.id) }
    }

    /// Scope 2 read-only context layer cues & non-blocking drift notes (never auto-fill or block handoff).
    var inspectionCues: [InspectionCue] { buildingPriors?.inspectionCues ?? [] }
    var auditDiscrepancies: [AuditDiscrepancy] { buildingPriors?.auditDiscrepancies ?? [] }
    var contextCueCount: Int { inspectionCues.count + auditDiscrepancies.count }

    /// The engine's checklist for this visit, in the order of its template.
    private var engineSections: [AnswerSection] {
        guard let result else { return [] }
        let answers = result.items ?? [:]
        let slots = result.imageSlots ?? [:]
        var out: [AnswerSection] = []
        for (b, block) in (schema?.blocks ?? []).enumerated() {
            for (s, segment) in (block.segments ?? []).enumerated() {
                var rows: [AnswerRow] = []
                for item in segment.items ?? [] {
                    guard let id = item.id else { continue }
                    if item.type == "Image" {
                        for part in item.parts ?? [] {
                            guard let partID = part.id else { continue }
                            let files = (slots[partID] ?? []).compactMap(\.text)
                            // The whole checklist is listed, as in the demo: 57 lines. (For an hour on 29 Nov the
                            // photos and questions the engine marks as outside the job were left out; Samo wants
                            // the full list as the default. A line can be taken off by hand with "Edit".)
                            let match = shots.last { shot in files.contains { $0 == shot.file } }
                            // A photo in the slot is not a tick by itself: the tick needs the engine's "ok" for that photo.
                            var status: CheckStatus = files.isEmpty ? .missing : .checked
                            var value: String? = nil
                            if let match {
                                if match.coverClosed {
                                    status = .person
                                    value = "The cover is closed in this photo, so what is behind it still has to be checked."
                                } else if match.status != .checked {
                                    status = match.status
                                    value = match.headline
                                }
                            }
                            rows.append(AnswerRow(id: partID, title: part.title ?? item.title ?? "Photo", status: status, value: value,
                                                  source: files.isEmpty ? nil : "Photo", shotID: match?.id, kind: .photo))
                        }
                    } else if let answer = answers[id], answer.status != "signature_human_only" {
                        var row = Self.row(id, answer)
                        // The source of a photo-derived answer is that photo: show it beside the answer.
                        if let file = answer.evidence?.first(where: { $0.type == "photo" })?.file {
                            row.shotID = shots.last { $0.file == file }?.id
                        }
                        switch item.type {
                        case "Radio": row.kind = .choice
                        case "Checkbox": row.kind = .choices
                        case "Freetext": row.kind = .text
                        default: break
                        }
                        row.options = (item.parts ?? []).compactMap { $0.text ?? $0.title }
                        row.chosen = item.type == "Freetext" ? (row.value.map { [$0] } ?? []) : Self.chosen(answer.value)
                        if let pending = edits[id] {
                            // The rep's own edit shows at once, before the engine has confirmed it.
                            row = AnswerRow(id: id, title: row.title, status: .filled, value: pending.value.joined(separator: ", "),
                                            source: "Edited by you", shotID: row.shotID, kind: row.kind, options: row.options,
                                            chosen: pending.value, edit: pending.state, editedByRep: true)
                        }
                        rows.append(row)
                    }
                }
                if !rows.isEmpty {
                    out.append(AnswerSection(id: "\(b)-\(s)", title: (segment.name ?? block.name ?? "Checklist").uppercased(), rows: rows))
                }
            }
        }
        if out.isEmpty, !answers.isEmpty {
            let rows = answers.filter { $0.value.status != "signature_human_only" }
                .map { Self.row($0.key, $0.value) }
                .sorted { $0.title < $1.title }
            out = [AnswerSection(id: "all", title: "CHECKLIST", rows: rows)]
        }
        return out
    }

    private static func row(_ id: String, _ answer: Answer) -> AnswerRow {
        let status: CheckStatus
        switch answer.status {
        case "filled": status = .filled
        case "conflict": status = .toConfirm
        case "needs_human": status = .person
        default: status = .missing
        }
        var row = AnswerRow(id: id, title: answer.title ?? "Item", status: status, value: Screen.withoutHeaterAge(answer.value?.text))
        if (answer.evidence ?? []).contains(where: { $0.type == "user_edit" }) {
            // The rep's word is the source, whatever the engine had read before.
            row.source = "Edited by you"
            row.editedByRep = true
        } else if let evidence = answer.evidence?.first {
            switch evidence.type {
            case "photo": row.source = "Photo"
            case "transcript", "voice_note":
                row.source = evidence.timeSeconds.map { "Said at \(clock($0))" } ?? "Said"
                row.quote = Screen.quoteWithoutHeaterAge(evidence.quote)
            case "user_edit": row.source = "Edited"
            default: row.source = nil
            }
        }
        // Unsure answers: the engine's own flag when it sends one, else its confidence under the frozen 0.75.
        // A confidence of exactly 0 means "not rated", not "unsure". The rep's own edit is never unsure.
        row.confidence = answer.confidence
        let threshold = UserDefaults.standard.object(forKey: "proofThreshold") as? Double ?? 0.75
        let low = answer.needs_planner_confirm ?? ((answer.confidence ?? 0) > 0 && (answer.confidence ?? 1) < threshold)
        row.uncertain = status == .filled && row.value != nil && low && !row.editedByRep
        return row
    }

    private static func chosen(_ value: JSONValue?) -> [String] {
        switch value {
        case .array(let items)?: return items.compactMap(\.text)
        case .null?, nil: return []
        case let single?: return single.text.map { [$0] } ?? []
        }
    }

    // MARK: Corrections (the rep's own word beats the engine's reading)

    /// The rep sets an answer. It shows at once as "Edited by you"; the engine stores it, re-checks the
    /// flags that hang on it and puts it on the office's page.
    func correct(_ itemID: String, to value: [String], asList: Bool) {
        edits[itemID] = PendingEdit(value: value, state: .sending)
        let visit = sessionID
        enqueue { [self] in
            guard visit == sessionID else { return }
            let sent: Any = asList ? value : (value.first ?? "")
            let override: [String: Any] = ["value": sent, "note": "Edited on site"]
            let photosBefore = knownPhotos
            do {
                let response: SessionResponse = try await Backend.post("/api/refine", [
                    "session_id": visit, "check_stage": "mid_visit",
                    "overrides": [itemID: override],
                    "client_context_md": clientContext, "company_context_md": companyContext,
                ], timeout: 30)
                guard visit == sessionID else { return }
                await noticeLoss(response.visitMeta, sentWith: photosBefore, visit: visit)
                guard visit == sessionID else { return }
                take(response.result, response.revision)
                // Our copy goes once the engine has it, unless the rep changed it again meanwhile.
                if edits[itemID]?.value == value { edits[itemID] = nil }
                engineNote = nil
            } catch {
                guard visit == sessionID else { return }
                if edits[itemID]?.value == value { edits[itemID]?.state = .failed }
                engineNote = "The correction wasn't saved: \(error.localizedDescription)"
            }
        }
    }

    var filledCount: Int { sections.reduce(0) { $0 + $1.done } }
    var totalCount: Int { sections.reduce(0) { $0 + $1.rows.count } }

    // MARK: Client context (one Markdown note per project, written by the team)

    var clientContext: String {
        get {
            // The demo project starts with a filled note; a note the rep wrote always wins over it.
            let fallback = project == "CODE University" ? Self.demoClientNote : Self.contextTemplate
            guard let stored = UserDefaults.standard.string(forKey: "context." + project), !Self.isBlank(stored) else { return fallback }
            return stored
        }
        set { UserDefaults.standard.set(newValue, forKey: "context." + project) }
    }

    /// One Markdown note for the whole company: what you sell, your rules, how you work. It applies to every
    /// visit and is sent with every engine call as `company_context_md`.
    var companyContext: String {
        get {
            guard let stored = UserDefaults.standard.string(forKey: "context.company"), !Self.isBlank(stored) else { return Self.demoCompanyNote }
            return stored
        }
        set { UserDefaults.standard.set(newValue, forKey: "context.company") }
    }

    /// A note with headings only (the empty form) counts as not written yet.
    static func isBlank(_ note: String) -> Bool {
        !note.split(whereSeparator: \.isNewline).contains { line in
            let text = line.trimmingCharacters(in: .whitespaces)
            return !text.isEmpty && !text.hasPrefix("#")
        }
    }

    /// The demo company: a made-up installer. What it sells, what it does not do, its prices and its rules,
    /// so a spoken line can be checked against it ("can you fit a gas boiler?", "I'll give you 15% off").
    static let demoCompanyNote = """
    # Company

    Sonnwerk Haustechnik (a made-up installer, for the demo). Homes and small commercial buildings in Berlin.

    ## What we sell
    - Heat pumps: air-to-water only, 6 to 16 kW a unit, up to four units together for a larger building.
    - PV systems on pitched and flat roofs, hybrid inverters, batteries of 5 to 15 kWh.
    - Wallboxes: 11 kW only.

    ## What we do not do
    - No gas or oil boilers: we do not fit them and we do not repair them.
    - No ground-source heat pumps and no drilling.
    - No 22 kW wallboxes and no fast chargers.
    - No work on a roof with asbestos: a specialist firm removes it first.
    - We never open a sealed or locked cover on site. The grid operator does that.

    ## Prices and discounts
    - Heat pump, installed: 8 kW from 24,900 euros, 12 kW from 28,400 euros, 16 kW from 33,900 euros.
    - Wallbox 11 kW, installed: 1,490 euros with up to 10 m of cable. Each extra metre 18 euros.
    - Meter cabinet upgrade: 2,300 to 3,100 euros.
    - The site visit is free.
    - Discount on site: 5% at most. More needs the office's yes.
    - Deposit 30% at the order. Delivery 8 to 10 weeks after the order.

    ## Our rules for every visit
    - Never name a subsidy amount on site. The office confirms it after the application.
    - Never promise an installation date on site.

    ## What the office always needs
    - The meter cabinet open, the main fuse readable, the free rows visible.
    - The nameplate of the heater that is there now.
    - The place for the outdoor unit, with the distance to the neighbour's boundary.
    - The way from the entrance to the plant room: every door, the lift and the stairs.

    """

    /// The demo customer, made up: the campus building the team films in. What the office already knows about
    /// it, part of it from the emails and WhatsApp messages before the visit (marked), so the agent can give
    /// a rundown at the door and a claim on site can be checked against the record.
    static let demoClientNote = """
    # Client

    CODE University, campus building in Berlin. Made-up data for the demo. Lines marked (Email) or (WhatsApp) came from the messages before this visit.

    ## Contact
    - J. Brandt, facility manager. Ask at the front desk (WhatsApp).
    - facility@code-demo.example

    ## Household
    - About 600 students and staff use the building on weekdays, 8 to 22 h.
    - Two electric cars in the staff fleet, a third is ordered for spring 2027 (WhatsApp).
    - Annual consumption about 185,000 kWh (bill of 2025) (Email).

    ## House
    - Campus building, built 1962, 3,400 m2 on four floors. The café on the ground floor has a separate meter.
    - Gas boiler in the basement plant room.
    - Plant room ceiling height 240 cm. Doorway to the plant room 85 cm.
    - The plant room is reached by the service lift, 90 cm wide (Email).

    ## History with us
    - March 2023: we replaced the meter cabinet in the basement and upgraded the main fuse to 3 x 63 A (invoice 2023-0312). Two free rows were left.
    - 14 October 2026: they reported a breaker tripping in the café. Cause: an overloaded coffee machine circuit. Fixed the same day, no part replaced. No report since.

    ## What they want
    Air-to-water heat pump plus 11 kW EV wallbox. No PV, no battery.
    - Two wallboxes in the courtyard car park, more later (WhatsApp).
    - The work should happen in the semester break, February to March (Email).

    ## Watch out for
    - Park in the courtyard; the gate code comes from the front desk (WhatsApp).
    - The courtyard side is 3 m from the neighbour's boundary.
    - Another firm quoted them 16 kW and they expect a discount (Email).
    - Lectures run until 18 h: no drilling or loud work before then (Email).

    """

    static let companyTemplate = """
    # Company

    ## What we sell

    ## Our rules for every visit

    ## Prices and discounts

    ## What the office always needs

    """

    static let contextTemplate = """
    # Client

    ## Household

    ## House

    ## What they want

    ## Watch out for

    """

    // MARK: Listening (the engine does the speech to text; the phone only records)

    /// Non-empty while someone is speaking or a piece is being written down.
    private(set) var liveText = ""

    /// What the caption line shows: the last thing written down.
    var caption: String? {
        let last = spoken.last?.text ?? ""
        if last.isEmpty { return nil }
        return last.count > 100 ? "…" + last.suffix(100) : last
    }

    /// Someone is speaking, or a piece is being written down: the views show moving dots.
    var listeningBusy: Bool { !liveText.isEmpty }

    /// True while the engine is re-reading the conversation to update the checklist.
    var transcribing = false
    private var listenStarted = Date()
    private var needsSync = false

    /// The microphone is on only because the rep is talking to the agent (the Agent button): nothing is written
    /// into the visit's conversation, and the microphone goes off again when the chat with the agent ends.
    private(set) var agentOnlyMic = false
    /// This visit has the agreement to use the microphone stored on the engine (the relay asks for it).
    private(set) var consentStored = false
    /// "Listen to the conversation" is on (not just the microphone for the agent).
    var listeningToVisit: Bool { listening && !agentOnlyMic }

    func startListening(forAgent: Bool = false) {
        speechNote = nil
        if listening {
            // The microphone is already on for the agent: from now on it also takes the conversation down.
            if !forAgent { agentOnlyMic = false }
            return
        }
        Task {
            svlog("listen: tapped, asking for the microphone")
            guard await Listener.permission() else {
                svlog("listen: microphone permission DENIED")
                speechNote = "Microphone access is off for this app (Settings > Site Visit)."
                return
            }
            svlog("listen: microphone allowed, session \(sessionID)")
            listener.onHearing = { [weak self] hearing in
                guard let self else { return }
                self.hearing = hearing
                self.refreshLiveText()
                // In a chat with the agent, the end of speech is the end of a question: say so at once.
                if hearing { self.lastSpeechAt = Date() }
                if self.agentMode {
                    if hearing {
                        // He goes on: it is listening again, and may say its short line again at the real end.
                        self.ackTask?.cancel()
                        if !self.agentThinking { self.agentHeardEnd = false }
                        if Date().timeIntervalSince(self.ackSaidAt) > 4 { self.acknowledged = false }
                    } else {
                        self.lastSpeechAt = Date()
                        self.acknowledgeSoon()
                    }
                }
            }
            listener.onLevel = { [weak self] level in
                guard let self else { return }
                // Quiet room about 0.004, normal speech 0.02 to 0.08.
                let shown = CGFloat(min(1, max(0, (level - 0.004) / 0.06)))
                self.micLevels.removeFirst()
                self.micLevels.append(shown)
            }
            listener.onPiece = { [weak self] wav, level in self?.writeDown(wav, level: level) }
            do {
                let visit = sessionID
                let stored: SessionResponse = try await Backend.post("/api/consent", ["session_id": visit, "consent": true, "ai_disclosed": true])
                // Storing consent moves the visit's revision on the engine, and the leave check sends the one the app knows.
                if visit == sessionID, let now = stored.revision, now > revision { revision = now }
                listenStarted = Date()
                installerLevel = 0
                try listener.start()
                consentStored = true
                agentOnlyMic = forAgent
                withAnimation(.snappy) { listening = true }
            } catch {
                svlog("listen: start threw \(error)")
                speechNote = "Listening didn't start: \(error.localizedDescription)"
            }
        }
    }

    // Pieces are written down in parallel and shown in the order they were spoken.
    private var hearing = false
    private var nextPiece = 0
    private var nextToShow = 0
    private var written: [Int: [(speaker: String, text: String)]] = [:]

    private func refreshLiveText() {
        // Not words: the views draw moving dots while this is non-empty.
        liveText = (hearing || nextToShow < nextPiece) ? "…" : ""
    }

    // Who spoke is decided by the relay's speaker-recognition model (a voice print per piece; the first
    // voice after "Listen" is the installer). The loudness rule below is only the fallback when that model
    // gives no answer. The rep can flip any line by tapping its name.
    private var installerLevel: Float = 0

    private func speaker(forLevel level: Float) -> String {
        guard level > 0 else { return "Installer" }
        if installerLevel == 0 {
            installerLevel = level          // whoever speaks first after "Listen" holds the phone
            return "Installer"
        }
        if level >= installerLevel * 0.45 {
            installerLevel = max(installerLevel * 0.9 + level * 0.1, level * 0.8)
            return "Installer"
        }
        return "Customer"
    }

    private func writeDown(_ wav: Data, level: Float) {
        let index = nextPiece
        nextPiece += 1
        refreshLiveText()
        // Fallback only, for when the relay's voice model does not answer: louder means nearer the phone.
        let byLoudness = speaker(forLevel: level)
        let context = spoken.suffix(3).map(\.text).joined(separator: " ")
        let visit = sessionID
        // The app's own voice was playing while this piece was recorded (an answer, a short line, a line about
        // a photo): the relay writes it down but does not take it for a person's voice.
        let ownVoice = agentSpeaking || Date().timeIntervalSince(agentSpokeAt) < 3 || Date().timeIntervalSince(ackSaidAt) < 3
        Task { @MainActor in
            var text = ""
            var who = byLoudness
            do {
                let response: PieceResponse = try await Backend.post("/stt/transcribe", [
                    "session_id": visit, "audio_base64": wav.base64EncodedString(), "context": context, "consent": true,
                    "own_voice": ownVoice,
                ], timeout: 30)
                text = (response.text ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                // Who spoke comes from the relay's speaker-recognition model, which compares the voices.
                switch response.speaker {
                case "installer": who = "Installer"
                case "customer": who = "Customer"
                default: break
                }
                svlog("listen: piece \(index) voice says \(response.speaker ?? "nothing") (score \(response.voice_score.map { String(format: "%.2f", $0) } ?? "-"))")
                // What was said stays out of the log: who spoke, how loud and how much is enough to follow it.
                svlog("listen: piece \(index) (\(who), level \(String(format: "%.4f", level)), installer level \(String(format: "%.4f", installerLevel))): \(text.count) characters")
                speechNote = nil
            } catch {
                svlog("listen: piece \(index) FAILED \(error.localizedDescription)")
                speechNote = "A piece of the conversation wasn't written down: \(error.localizedDescription)"
            }
            // Words that belong to a visit no longer on screen are not written into the next one.
            guard visit == sessionID else { return }
            written[index] = [(who, text)]
            while let ready = written[nextToShow] {
                written[nextToShow] = nil
                nextToShow += 1
                for turn in ready { heard(turn.text, speaker: turn.speaker) }
            }
            refreshLiveText()
        }
    }

    /// True once two different voices have been heard (or the rep said who a line belongs to). Until then
    /// the single voice is shown and sent as just "Speaker": first-voice-is-the-installer is only a guess.
    var rolesKnown: Bool {
        spoken.contains { $0.speaker == "Installer" } && spoken.contains { $0.speaker == "Customer" }
    }

    /// The name to show for a line.
    func speakerName(_ line: SpokenLine) -> String {
        guard rolesKnown else { return "Speaker" }
        return line.speaker == "Customer" ? project : line.speaker
    }

    /// The rep corrects who said a line.
    func flipSpeaker(of id: Int) {
        guard let i = spoken.firstIndex(where: { $0.id == id }) else { return }
        let line = spoken[i]
        withAnimation(.snappy) {
            spoken[i] = SpokenLine(id: line.id, seconds: line.seconds, speaker: line.speaker == "Installer" ? "Customer" : "Installer", text: line.text,
                                   pieces: line.pieces)
        }
        syncTranscript()
    }

    /// The last moments of microphone loudness (0...1, oldest first): the voice graph while listening.
    private(set) var micLevels: [CGFloat] = Array(repeating: 0, count: 9)
    /// True while the agent's voice is actually playing.
    private(set) var agentSpeaking = false

    func stopListening() {
        guard listening else { return }
        agentOnlyMic = false
        micLevels = Array(repeating: 0, count: micLevels.count)
        withAnimation(.snappy) { listening = false }
        listener.stop()
        liveText = ""
    }

    /// One finished turn from Gradium: show it at once, then let the engine catch up on the checklist.
    private var lastLineEnded = Date.distantPast

    private func finished(_ text: String, speaker: String = "Installer") {
        guard !text.isEmpty else { return }
        withAnimation(.snappy) {
            let now = Date().timeIntervalSince(listenStarted)
            let piece = SpokenLine.Piece(seconds: now, text: text)
            // Small pieces from the same person, one after another, read as one line. Not after a question:
            // what follows a question is an answer, most likely from the other person, even when the voice
            // model heard one speaker.
            if let last = spoken.last, last.speaker == speaker, Date().timeIntervalSince(lastLineEnded) < 5,
               !last.text.trimmingCharacters(in: .whitespaces).hasSuffix("?") {
                spoken[spoken.count - 1] = SpokenLine(id: last.id, seconds: last.seconds, speaker: speaker, text: last.text + " " + text,
                                                      pieces: last.pieces + [piece])
            } else {
                spoken.append(SpokenLine(id: (spoken.last?.id ?? -1) + 1, seconds: now, speaker: speaker, text: text, pieces: [piece]))
            }
        }
        lastLineEnded = Date()
        syncTranscript()
        if let line = spoken.last { lookUp(line) }
    }

    // MARK: Looking things up while people talk (Tavily, through the relay)

    /// What was looked up during this visit, newest last. Shown under the line that caused it.
    private(set) var lookups: [Lookup] = []
    private var lookingUp: Set<Int> = []

    /// Asks the relay whether the line calls for a web search: an "I don't know what the newest … is",
    /// a factual question, or a checkable claim about products, rules or subsidies. One lookup per line.
    /// The subjects searched in this visit, oldest first. A later search or detail on the same subject joins its thread.
    private(set) var searchThreads: [SearchThread] = []
    private var lookupChain: Task<Void, Never>?

    func entries(of thread: SearchThread) -> [Lookup] { lookups.filter { $0.threadID == thread.id } }

    private func lookUp(_ line: SpokenLine) {
        // Samo's lookups, as they were in 6835b52 (his decision, 29 Nov 06:05: the rules the ios-helper added in
        // 114abe4 and 7ec46b0 are out). Every line of four words or more, from either speaker, may be looked up;
        // the relay decides whether it holds a question, a checkable claim, or something the notes speak to.
        guard line.text.split(separator: " ").count >= 4,
              !lookups.contains(where: { $0.lineID == line.id }), !lookingUp.contains(line.id) else { return }
        lookingUp.insert(line.id)
        let context = spoken.filter { $0.id != line.id }.suffix(3).map(\.text).joined(separator: " | ")
        let visit = sessionID
        // One lookup at a time, in the order things were said: a follow-up line must see the thread
        // its predecessor opened.
        let previous = lookupChain
        lookupChain = Task { @MainActor in
            await previous?.value
            defer { lookingUp.remove(line.id) }
            let open: [[String: Any]] = searchThreads.map { ["id": $0.id, "title": $0.title] }
            guard let response: AssistResponse = try? await Backend.post("/stt/assist", [
                "session_id": visit, "text": line.text, "context": context, "threads": open, "consent": true,
                "client_context_md": clientContext, "company_context_md": companyContext,
            ], timeout: 45), response.need == true, visit == sessionID,
                  !lookups.contains(where: { $0.lineID == line.id }) else { return }
            let kind = response.kind ?? "question"
            // The answer is shown as the relay gave it, with its sources.
            let answer = (kind == "info" ? (response.topic ?? line.text) : (response.answer ?? "")).trimmingCharacters(in: .whitespacesAndNewlines)
            guard !answer.isEmpty else { return }

            // Same subject as an open thread: join it. Otherwise this starts a new thread.
            var threadID = response.thread ?? "new"
            if !searchThreads.contains(where: { $0.id == threadID }) {
                threadID = "t\(searchThreads.count + 1)"
                let title = response.thread_title ?? response.topic ?? "Search"
                withAnimation(.snappy) { searchThreads.append(SearchThread(id: threadID, title: title)) }
            }
            // A fact newly established on site ("I just remeasured it: 185, not 180") is written into the customer
            // note. If the note no longer holds the old words, nothing is changed and nothing is claimed.
            if kind == "records", response.verdict == "update" {
                guard rewriteClientNote(old: response.update_old ?? "", new: response.update_new ?? "") else { return }
            }
            var lookup = Lookup(lineID: line.id, kind: kind, topic: response.topic ?? "",
                                verdict: response.verdict ?? "unclear", answer: answer, sources: response.sources ?? [])
            lookup.threadID = threadID
            lookup.said = line.text
            lookup.time = line.time
            svlog("lookup: \(kind) in thread \(threadID) -> \(lookup.verdict)")
            withAnimation(.snappy) { lookups.append(lookup) }

            if kind == "info" {
                let threadTitle = searchThreads.first { $0.id == threadID }?.title ?? ""
                show(Banner(icon: "plus.bubble", tone: Palette.blue, title: "Added to: \(threadTitle)", message: answer, opensSearches: true))
            } else {
                let found = Banner(icon: lookup.verdict == "update" && lookup.fromNotes ? "square.and.pencil" : lookup.fromNotes ? "doc.text" : "magnifyingglass",
                                   tone: lookup.tone, title: lookup.title, message: answer,
                                   opensSearches: true, persistent: !(lookup.fromNotes && lookup.verdict == "update"))
                show(found)
                // With the agent on, the answer to an open question is read aloud. A check of a claim or of the
                // notes is not: the homeowner stands next to the phone and may be the one who said it (hub M-0684).
                // Into the ear, so one sentence: the first of the answer. The card has the rest.
                if kind == "question" { speak(Flag.firstSentence(answer) ?? answer, for: found.id) }
            }
        }
    }

    /// Reads a WhatsApp chat or an email thread with the customer (pasted or picked by the rep) and files what
    /// matters for the visit under the fields of the customer info, each line marked with where it came from.
    /// Returns how many facts were added, or nil when the relay could not be asked.
    func importCustomerInfo(_ text: String, source: String) async -> Int? {
        struct Reply: Decodable {
            struct Fact: Decodable { let field: String; let text: String }
            let facts: [Fact]?
        }
        let visit = sessionID
        // The relay answers only for a visit the engine knows: make sure this one exists there.
        if result == nil { await refresh() }
        guard let reply: Reply = try? await Backend.post("/stt/import", [
            "session_id": visit, "source": source, "text": String(text.suffix(24_000)), "client_context_md": clientContext,
        ], timeout: 60), visit == sessionID else { return nil }
        let facts = (reply.facts ?? []).map { (field: $0.field, text: $0.text, source: source) }
        fileFacts(facts)
        return facts.count
    }

    /// Files facts under the fields of the customer info, each marked with where it came from, and lets the
    /// engine read the changed info.
    private func fileFacts(_ facts: [(field: String, text: String, source: String)]) {
        guard !facts.isEmpty else { return }
        var note = clientContext
        for fact in facts {
            let line = "- " + fact.text.trimmingCharacters(in: .whitespacesAndNewlines) + " (\(fact.source))"
            let heading = "## " + fact.field
            if let at = note.range(of: heading, options: .caseInsensitive) {
                // After the last line of that field: before the next heading, or at the end.
                let rest = note[at.upperBound...]
                let end = rest.range(of: "\n## ")?.lowerBound ?? note.endIndex
                let head = String(note[..<end]).trimmingCharacters(in: .newlines)
                note = head + "\n" + line + "\n" + String(note[end...])
            } else {
                note = note.trimmingCharacters(in: .whitespacesAndNewlines) + "\n\n" + heading + "\n" + line + "\n"
            }
        }
        clientContext = note
        svlog("info: \(facts.count) facts added to the customer info")
        syncClientContext()
    }

    /// What the connectors hold for this customer (the relay's `POST /stt/sync`: Gmail and WhatsApp Business,
    /// when the company has connected them), filed into the customer info. Nil when the relay could not be asked.
    func syncCustomerMessages() async -> (gmail: Bool, whatsapp: Bool, added: Int)? {
        struct Reply: Decodable {
            struct Fact: Decodable { let field: String; let text: String; let source: String? }
            struct Configured: Decodable { let gmail: Bool?; let whatsapp: Bool? }
            let configured: Configured?
            let facts: [Fact]?
        }
        let visit = sessionID
        if result == nil { await refresh() }
        guard let reply: Reply = try? await Backend.post("/stt/sync", [
            "session_id": visit, "client_context_md": clientContext,
        ], timeout: 90), visit == sessionID else { return nil }
        let facts = (reply.facts ?? []).map { (field: $0.field, text: $0.text, source: $0.source ?? "Messages") }
        fileFacts(facts)
        return (reply.configured?.gmail ?? false, reply.configured?.whatsapp ?? false, facts.count)
    }

    /// Puts a fact established on site into this project's customer note: `old` (words standing in the note) is
    /// replaced by `new`; with no old words the fact is added under "Updated on site". The engine then reads
    /// the changed note (its cues and the scope of the visit follow). The company note is never touched: it is
    /// the company's rules, not something a visit changes. False when there was nothing to change.
    @discardableResult
    func rewriteClientNote(old: String, new: String) -> Bool {
        let new = new.trimmingCharacters(in: .whitespacesAndNewlines)
        let old = old.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !new.isEmpty else { return false }
        var note = clientContext
        if !old.isEmpty {
            guard let range = note.range(of: old) ?? note.range(of: old, options: .caseInsensitive) else { return false }
            note.replaceSubrange(range, with: new)
        } else {
            let heading = "## Updated on site"
            if !note.contains(heading) { note = note.trimmingCharacters(in: .whitespacesAndNewlines) + "\n\n" + heading + "\n" }
            note = note.trimmingCharacters(in: .newlines) + "\n- " + new + "\n"
        }
        clientContext = note
        svlog("note: customer note changed (\(old.isEmpty ? "added" : "replaced"))")
        syncClientContext()
        return true
    }

    // MARK: Conflicts that the conversation has settled

    /// Conflicts the people in the room have settled since they arose, by the conflict's key, with the agreed version.
    private var settledConflicts: [String: String] = [:]
    /// How many spoken lines there were when a conflict was last put to the check, so it is asked again only after new speech.
    private var settleAsked: [String: Int] = [:]

    /// A conflict's key: the same conflict arising again later, from newer words, is a new one.
    private func conflictKey(_ flag: Flag) -> String {
        let raised = (flag.evidence ?? []).compactMap(\.timeSeconds).max().map { String(Int($0)) } ?? "-"
        return flag.id + "@" + raised
    }

    func agreedLater(_ flag: Flag) -> Bool { settledConflicts[conflictKey(flag)] != nil }

    /// The engine repeats a conflict after the people have agreed ("gas" against "oil", then "it is oil, you are
    /// right"). After each sync the open conflicts and the conversation go to the relay (`POST /stt/settled`),
    /// and those that later speech settled leave the checklist; Info gets a "Settled" entry with the agreed version.
    private func checkSettled(_ visit: String) async {
        let open = saidTasks.filter { $0.type == "conflict" && settleAsked[conflictKey($0)] != spoken.count }
        guard !open.isEmpty, !spoken.isEmpty else { return }
        let lines: [[String: Any]] = spoken.suffix(80).map { ["t": Int($0.seconds), "speaker": $0.speaker, "text": $0.text] }
        var conflicts: [[String: Any]] = []
        for flag in open {
            settleAsked[conflictKey(flag)] = spoken.count
            var entry: [String: Any] = ["id": conflictKey(flag), "text": flag.text ?? ""]
            if let raised = (flag.evidence ?? []).compactMap(\.timeSeconds).max() { entry["raised"] = Int(raised) }
            conflicts.append(entry)
        }
        struct Reply: Decodable {
            struct Row: Decodable { let id: String; let settled: Bool; let how: String? }
            let results: [Row]
        }
        guard let reply: Reply = try? await Backend.post("/stt/settled", [
            "session_id": visit, "conflicts": conflicts, "lines": lines, "consent": true,
        ], timeout: 30), visit == sessionID else { return }
        for row in reply.results where row.settled {
            guard let flag = open.first(where: { conflictKey($0) == row.id }) else { continue }
            let title = task(for: flag).title
            svlog("conflict settled by what was said: \(title)")
            withAnimation(.snappy) { settledConflicts[row.id] = row.how ?? "" }
            let how = (row.how ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            show(Banner(status: .checked, title: "Settled", message: how.isEmpty ? "\(title): no longer open." : how, opensChecklist: true),
                 detail: "\(title). " + (how.isEmpty ? "Settled by what was said later." : how))
        }
    }

    // MARK: "Hey agent": the rep's own assistant

    /// True from "hey agent" until "bye agent" or half a minute of silence: what is said goes to the agent,
    /// not into the visit's conversation.
    private(set) var agentMode = false
    private(set) var agentThinking = false
    /// The rep has stopped talking and the question is on its way (being written down, then answered): from this
    /// moment the pill says "thinking", not "listening", although the words are not back yet.
    private(set) var agentHeardEnd = false
    /// What the agent is doing while it thinks, for the pill: "" or "searching the web".
    private(set) var agentStage = ""
    /// The chat with the agent for this project, oldest first. It outlives the visit, so "what did we talk
    /// about three minutes ago" can be answered after a "bye agent" and a new "hey agent".
    private(set) var agentChat: [AgentTurn] = []
    private var agentBuffer: [String] = []
    private var agentFlush: Task<Void, Never>?
    private var agentIdle: Task<Void, Never>?
    /// When the agent's voice last stopped: what the microphone picks up of it must not come back as a question.
    private var agentSpokeAt = Date.distantPast

    // MARK: The agent answers at once

    /// Short lines the agent says the moment the rep stops talking, so there is no silence while the answer is
    /// made. They are fetched once in the agent's voice and kept on the phone, so they play with no wait.
    private static let ackLines = ["Got it.", "On it.", "Okay.", "Let me check.", "One sec.", "Sure thing.", "Checking."]
    private static let readyLine = "Yes?"
    private static let searchLine = "Searching the web."
    private var voiceClips: [String: Data] = [:]
    private var loadingClips = false
    private var lastAck = ""
    private var acknowledged = false
    private var ackSaidAt = Date.distantPast
    private var ackTask: Task<Void, Never>?
    /// When speech was last heard (it started, or a piece of it ended).
    private var lastSpeechAt = Date.distantPast
    /// How long it has to be quiet before the agent takes a question as finished. Under this a pause is a
    /// breath: she waits. (0.55 s made her talk into the middle of a sentence, Samo on the phone, 29 Nov 10:57.)
    private static let questionEnds: TimeInterval = 1.1

    private static func clipFile(_ line: String) -> URL {
        let name = "agent-line-" + line.lowercased().filter(\.isLetter) + ".pcm"
        return FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].appendingPathComponent(name)
    }

    /// Makes sure the short lines are on the phone: read from the phone's cache when they were fetched before,
    /// else fetched in the agent's voice ONE AT A TIME and never while a question is being answered (nine at
    /// once made the voice service refuse the answer itself, 29 Nov 10:35). Until a line is here it is streamed.
    private func loadVoiceClips() {
        let wanted = Self.ackLines + [Self.readyLine, Self.searchLine]
        for line in wanted where voiceClips[line] == nil {
            if let kept = try? Data(contentsOf: Self.clipFile(line)), kept.count > 2000 { voiceClips[line] = kept }
        }
        guard !loadingClips, voiceClips.count < wanted.count else { return }
        loadingClips = true
        let visit = sessionID
        Task { @MainActor in
            defer { loadingClips = false }
            if result == nil { await refresh() }
            for line in wanted where voiceClips[line] == nil {
                // Not while the agent is busy: its answer comes first.
                while agentThinking || agentSpeaking || !agentBuffer.isEmpty { try? await Task.sleep(for: .milliseconds(500)) }
                guard visit == sessionID else { return }
                var request = URLRequest(url: Backend.baseURL.appendingPathComponent("/stt/speak"), timeoutInterval: 20)
                request.httpMethod = "POST"
                request.setValue("application/json", forHTTPHeaderField: "Content-Type")
                request.setValue(Backend.visitToken(for: visit), forHTTPHeaderField: "X-Visit-Token")
                request.httpBody = try? JSONSerialization.data(withJSONObject: ["session_id": visit, "text": line])
                if let (data, response) = try? await URLSession.shared.data(for: request),
                   (response as? HTTPURLResponse)?.statusCode == 200, data.count > 2000 {
                    voiceClips[line] = data
                    try? data.write(to: Self.clipFile(line), options: .atomic)
                }
                try? await Task.sleep(for: .milliseconds(300))
            }
            svlog("agent: \(voiceClips.count) of \(wanted.count) short lines on the phone")
        }
    }

    /// Says one of the kept lines right now; streamed when it is not on the phone yet.
    private func sayClip(_ line: String) {
        ackSaidAt = Date()
        if let clip = voiceClips[line] {
            voice.play(pcm: clip)
        } else {
            speak(line, for: nil, always: true)
        }
    }

    /// The rep has stopped talking to the agent: after a third of a second of quiet (so a breath is not taken
    /// for the end) the agent says a short line, once a question.
    private func acknowledgeSoon() {
        ackTask?.cancel()
        ackTask = Task { @MainActor in
            // The microphone has already waited 0.4 s of quiet before it called this the end of a piece; with
            // the rest of `questionEnds` it is the end of the question.
            try? await Task.sleep(for: .milliseconds(Int((Self.questionEnds - 0.4) * 1000)))
            guard !Task.isCancelled, agentMode, !hearing, !agentThinking, !agentSpeaking,
                  Date().timeIntervalSince(lastSpeechAt) >= Self.questionEnds - 0.45,
                  !agentBuffer.isEmpty || nextToShow < nextPiece else { return }
            withAnimation(.snappy) { agentHeardEnd = true }
            if !acknowledged { acknowledge() }
        }
    }

    private func acknowledge() {
        guard !acknowledged else { return }
        acknowledged = true
        let line = Self.ackLines.filter { $0 != lastAck }.randomElement() ?? "Okay."
        lastAck = line
        svlog("agent: acknowledged")
        sayClip(line)
    }

    /// The agent's own short line, heard back through the microphone, is not something the rep said.
    private func isOwnShortLine(_ text: String) -> Bool {
        guard Date().timeIntervalSince(ackSaidAt) < 5 else { return false }
        func bare(_ s: String) -> String { s.lowercased().filter(\.isLetter) }
        let heard = bare(text)
        return (Self.ackLines + [Self.readyLine, Self.searchLine]).contains { bare($0) == heard }
    }

    private static let wakeWords = try! NSRegularExpression(
        // As the speech-to-text writes it: "Hey agent", "Hey, Agent.", "Hi agents", "OK agent".
        pattern: #"\b(hey|hi|hello|hallo|ok|okay|hay)[\s,.!]+(agent|agents|agente|ajent)\b[\s,.!?]*"#, options: [.caseInsensitive])
    private static let byeWords = try! NSRegularExpression(
        pattern: #"\b(bye|bye[- ]bye|goodbye|good bye|by|thanks|thank you|that's all|that is all)[\s,.!]+(agent|agents)\b"#, options: [.caseInsensitive])

    private func loadAgentChat() {
        agentChat = UserDefaults.standard.data(forKey: "agentChat." + project).flatMap { try? JSONDecoder().decode([AgentTurn].self, from: $0) } ?? []
    }

    private func saveAgentChat() {
        if agentChat.count > 80 { agentChat.removeFirst(agentChat.count - 80) }
        if let data = try? JSONEncoder().encode(agentChat) { UserDefaults.standard.set(data, forKey: "agentChat." + project) }
    }

    /// Every piece of speech that was written down comes through here. Normally it is part of the visit's
    /// conversation. After "hey agent" it is a question for the agent instead.
    private func heard(_ text: String, speaker: String) {
        guard !text.isEmpty else { return }
        let range = NSRange(text.startIndex..., in: text)
        if agentMode {
            // The agent's own voice, picked up by the microphone, is not a question.
            if agentSpeaking || Date().timeIntervalSince(agentSpokeAt) < 1.5 || isOwnShortLine(text) { return }
            if Self.byeWords.firstMatch(in: text, range: range) != nil { leaveAgent(spoken: true); return }
            agentBuffer.append(text)
            scheduleAgentFlush()
            return
        }
        if let wake = Self.wakeWords.firstMatch(in: text, range: range), let found = Range(wake.range, in: text) {
            // What came before the call still belongs to the conversation; what comes after is the question.
            let before = text[..<found.lowerBound].trimmingCharacters(in: .whitespacesAndNewlines)
            let after = text[found.upperBound...].trimmingCharacters(in: .whitespacesAndNewlines)
            if before.split(separator: " ").count >= 2 { finished(before, speaker: speaker) }
            enterAgent()
            if !after.isEmpty {
                agentBuffer.append(after)
                // The question came in the same breath as "hey agent" and he has stopped: answer at once.
                if !hearing { acknowledge() }
                scheduleAgentFlush()
            } else {
                // Only "hey agent": the agent says it is listening.
                sayClip(Self.readyLine)
            }
            return
        }
        // The microphone is on only to hear "hey agent": anything else is not taken down.
        if agentOnlyMic { return }
        finished(text, speaker: speaker)
    }

    private func enterAgent() {
        svlog("agent: called")
        // Only the small blue pill shows the chat (Samo, 29 Nov 09:00): no card.
        withAnimation(.snappy) { agentMode = true }
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        agentBuffer = []
        acknowledged = false
        agentHeardEnd = false
        loadVoiceClips()
        voice.stop()
        restartAgentIdle()
    }

    /// Ends the chat: "bye agent", the pill tapped, or half a minute with nothing said.
    func leaveAgent(spoken said: Bool) {
        guard agentMode else { return }
        svlog("agent: left (\(said ? "bye" : "quiet or tapped"))")
        agentFlush?.cancel()
        agentIdle?.cancel()
        agentBuffer = []
        withAnimation(.snappy) {
            agentMode = false
            agentThinking = false
            agentHeardEnd = false
            if banner?.opensAgent == true { banner = nil }
        }
        if said { speak("Bye.", for: nil, always: true) }
        // The microphone stays on to hear the next "hey agent" for as long as the Agent switch is on.
    }

    /// A question is sent once the rep has stopped talking: the microphone cuts speech into pieces at every
    /// short pause, so the pieces are collected until nothing more is being said or written down.
    private func scheduleAgentFlush() {
        restartAgentIdle()
        agentFlush?.cancel()
        agentFlush = Task { @MainActor in
            // The last piece comes back from being written down more than a second after he stopped, so the
            // question is sent almost at once when nothing more is being said.
            try? await Task.sleep(for: .milliseconds(60))
            guard !Task.isCancelled, agentMode else { return }
            if hearing || nextToShow < nextPiece { scheduleAgentFlush(); return }
            // Not before it has been quiet long enough to be the end (the microphone's own 0.4 s counts).
            let quiet = Date().timeIntervalSince(lastSpeechAt) + 0.4
            if quiet < Self.questionEnds {
                try? await Task.sleep(for: .milliseconds(Int((Self.questionEnds - quiet) * 1000) + 20))
                guard !Task.isCancelled, agentMode else { return }
                if hearing || nextToShow < nextPiece { scheduleAgentFlush(); return }
            }
            let question = agentBuffer.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
            agentBuffer = []
            guard question.split(separator: " ").count >= 2 else { return }
            await askAgent(question)
        }
    }

    private func restartAgentIdle() {
        agentIdle?.cancel()
        agentIdle = Task { @MainActor in
            try? await Task.sleep(for: .seconds(30))
            guard !Task.isCancelled, agentMode else { return }
            // Still busy (thinking, speaking, the rep talking): wait another round.
            if agentThinking || agentSpeaking || hearing || !agentBuffer.isEmpty { restartAgentIdle(); return }
            leaveAgent(spoken: false)
        }
    }

    /// What the agent is given about the visit: the two notes, the checklist as it stands, what was said, what was looked up.
    private var agentContext: [String: Any] {
        let rows = sections.flatMap(\.rows)
        let answered = rows.filter { $0.status == .filled || $0.status == .checked }.map { "- \($0.title): \($0.value ?? "done")" }
        let open = rows.filter { $0.status == .missing }.map { "- \($0.title)" + ($0.kind == .photo ? " (photo)" : "") }
        let fix = problems.map { "- " + task(for: $0).title }
        let checklist = "ANSWERED (\(answered.count)):\n" + answered.prefix(40).joined(separator: "\n")
            + "\nTO FIX WHILE HERE (\(fix.count)):\n" + fix.joined(separator: "\n")
            + "\nSTILL OPEN (\(open.count)):\n" + open.prefix(60).joined(separator: "\n")
            + "\nPHOTOS TAKEN: \(shots.count)"
        let said = spoken.suffix(40).map { "[\($0.time)] \(speakerName($0)): \($0.text)" }.joined(separator: "\n")
        let looked = lookups.suffix(8).map { "- \($0.topic): \($0.answer)" }.joined(separator: "\n")
        return ["company": companyContext, "client": clientContext, "checklist": checklist, "said": said, "lookups": looked]
    }

    private func askAgent(_ question: String) async {
        let visit = sessionID
        let now = Date()
        // The chat so far, each turn with how long ago it was, so "three minutes ago" means something.
        let history: [[String: Any]] = agentChat.suffix(24).map { ["role": $0.role, "text": $0.text, "ago": Int(now.timeIntervalSince($0.time))] }
        agentChat.append(AgentTurn(role: "user", text: question, time: now))
        saveAgentChat()
        agentThinking = true
        agentStage = ""
        struct Reply: Decodable { let say: String?; let text: String?; let searched: String?; let stage: String? }
        // While it thinks the agent says one short line, not more: "Searching the web." when a search starts,
        // or "One moment." if nothing has come after four seconds.
        // He has already heard a short line the moment he stopped talking (`acknowledge`). If it was missed
        // (a question typed in by a test, or the microphone cut it oddly) it is said now.
        if !acknowledged { acknowledge() }
        var saidWhileWaiting = false
        // The reply comes as lines: a stage line the moment a web search starts, then the answer.
        var reply: Reply?
        var request = URLRequest(url: Backend.baseURL.appendingPathComponent("/stt/agent"), timeoutInterval: 45)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(Backend.visitToken(for: visit), forHTTPHeaderField: "X-Visit-Token")
        request.httpBody = try? JSONSerialization.data(withJSONObject: [
            "session_id": visit, "text": question, "history": history, "context": agentContext, "consent": true, "stream": true,
        ])
        let asked = Date()
        do {
            let (bytes, response) = try await URLSession.shared.bytes(for: request)
            if (response as? HTTPURLResponse)?.statusCode == 200 {
                for try await line in bytes.lines {
                    guard let data = line.data(using: .utf8), let part = try? JSONDecoder().decode(Reply.self, from: data) else { continue }
                    if part.stage == "searching" {
                        withAnimation(.snappy) { agentStage = "searching the web" }
                        if !saidWhileWaiting {
                            saidWhileWaiting = true
                            sayClip(Self.searchLine)
                        }
                    } else if part.say != nil {
                        reply = part
                    }
                }
            } else {
                svlog("agent: refused with \((response as? HTTPURLResponse)?.statusCode ?? 0)")
            }
        } catch {
            svlog("agent: FAILED \(error.localizedDescription)")
        }
        if Task.isCancelled {
            // He went on talking before the answer came: nothing is said, the question goes back to the front
            // of what he is saying now and is asked again, whole, when he has finished.
            svlog("agent: he went on talking; the question is asked again with the rest")
            agentThinking = false
            agentStage = ""
            if agentChat.last?.role == "user", agentChat.last?.text == question { agentChat.removeLast() }
            if agentMode, visit == sessionID { agentBuffer.insert(question, at: 0) }
            return
        }
        acknowledged = false
        agentHeardEnd = false
        svlog("agent: reply after \(String(format: "%.1f", Date().timeIntervalSince(asked)))s")
        agentStage = ""
        agentThinking = false
        guard visit == sessionID, agentMode else { return }
        let say = (reply?.say ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let spoken = say.isEmpty ? "I couldn't answer that just now." : say
        agentChat.append(AgentTurn(role: "agent", text: spoken, time: Date(), full: reply?.text, searched: reply?.searched))
        saveAgentChat()
        svlog("agent: answered\(reply?.searched == nil ? "" : " after a web search")")
        let answer = Banner(icon: "bubble.left.fill", tone: Palette.blue, title: reply?.searched == nil ? "Agent" : "Agent · looked it up",
                            message: spoken, opensAgent: true, persistent: true)
        // Spoken, and kept in Info and in the chat; no card on the camera screen.
        keep(answer, detail: "You: \(question)\n\n" + (reply?.text ?? spoken))
        speak(spoken, for: nil, always: true)
        restartAgentIdle()
    }

    // MARK: Suggested checks

    /// What the app proposes to check besides the checklist, newest last. Shown under "Suggested".
    private(set) var suggestions: [Suggestion] = []
    /// Titles already proposed, taken or dismissed in this visit, so nothing comes twice.
    private var suggestedBefore: [String] = []
    private var suggestAskedFor = ""
    private var suggestTask: Task<Void, Never>?

    /// The rep takes a suggestion: it becomes his own line on the checklist.
    func take(_ suggestion: Suggestion) {
        withAnimation(.snappy) {
            suggestions.removeAll { $0.id == suggestion.id }
            ownLines.append(OwnLine(title: suggestion.title, done: false))
        }
    }

    func dismiss(_ suggestion: Suggestion) {
        withAnimation(.snappy) { suggestions.removeAll { $0.id == suggestion.id } }
    }

    /// Asks the relay (`POST /stt/suggest`) what else is worth checking, when the visit has moved on: a new
    /// spoken line, a new photo or changed customer info. At most once every 20 s, and not while one is running.
    func refreshSuggestions() {
        let state = "\(spoken.count)|\(spoken.last?.text.count ?? 0)|\(shots.count)|\(clientContext.count)"
        guard state != suggestAskedFor, suggestTask == nil, consentStored || !spoken.isEmpty || !shots.isEmpty else { return }
        suggestAskedFor = state
        let visit = sessionID
        suggestTask = Task { @MainActor in
            defer {
                suggestTask = nil
            }
            struct Reply: Decodable {
                struct Item: Decodable { let title: String; let why: String?; let from: String? }
                let suggestions: [Item]?
            }
            var context = agentContext
            context["photos"] = shots.map { "- \($0.title): \($0.headline)" }.joined(separator: "\n")
            let already = suggestedBefore + ownLines.map(\.title)
            if let reply: Reply = try? await Backend.post("/stt/suggest", [
                "session_id": visit, "context": context, "already": already, "consent": true,
            ], timeout: 40), visit == sessionID {
                let fresh = (reply.suggestions ?? []).filter { item in !suggestedBefore.contains { $0.caseInsensitiveCompare(item.title) == .orderedSame } }
                if !fresh.isEmpty {
                    suggestedBefore += fresh.map(\.title)
                    withAnimation(.snappy) {
                        suggestions += fresh.map { Suggestion(title: $0.title, why: $0.why ?? "", from: $0.from ?? "info") }
                        // A short list: the oldest give way.
                        if suggestions.count > 8 { suggestions.removeFirst(suggestions.count - 8) }
                    }
                    svlog("suggest: \(fresh.count) new, \(suggestions.count) shown")
                }
            }
            try? await Task.sleep(for: .seconds(20))
        }
    }

    private var laterRead: Task<Void, Never>?

    /// The engine answers a new spoken line in under a second and fills the checklist in the background in
    /// parallel. Long-poll `GET /api/session?wait_for_rev=...` so the answer appears the moment the engine
    /// commits it; fall back to tight short sleeps if connected to an older engine that ignores `wait_for_rev`.
    private func readAgainLater(_ visit: String, afterRevision: Int) {
        laterRead?.cancel()
        laterRead = Task { @MainActor in
            var known = (result?.items ?? [:]).values.filter { $0.status == "filled" }.count
            var targetRev = afterRevision + 1
            for _ in 0..<3 {
                guard !Task.isCancelled, visit == sessionID else { return }
                let started = Date()
                guard let now: SessionResponse = try? await Backend.get("/api/session", query: [
                    "session_id": visit,
                    "wait_for_rev": String(targetRev),
                    "wait_timeout": "12",
                ], timeout: 18), visit == sessionID, !Task.isCancelled else { return }
                let elapsed = Date().timeIntervalSince(started)
                let rev = now.revision ?? 0
                take(now.result, now.revision)
                let filled = (now.result?.items ?? [:]).values.filter { $0.status == "filled" }.count
                if filled != known {
                    svlog("sync: read again (\(String(format: "%.2f", elapsed))s), the engine now has \(filled) answers (was \(known))")
                    known = filled
                    Task { @MainActor [weak self] in await self?.checkSettled(visit) }
                }
                if rev >= targetRev {
                    if now.result?.meta?.backgroundDeltaPending == true {
                        targetRev = rev + 1
                        continue
                    }
                    return
                }
                // Older server ignored `wait_for_rev` and returned immediately: fall back to tight polling.
                if elapsed < 0.5 && now.result?.meta?.backgroundDeltaPending != false {
                    for wait in [0.6, 0.8, 1.0, 1.5, 2.0, 3.0] {
                        try? await Task.sleep(for: .seconds(wait))
                        guard !Task.isCancelled, visit == sessionID else { return }
                        guard let polled: SessionResponse = try? await Backend.get("/api/session", query: ["session_id": visit]),
                              visit == sessionID, !Task.isCancelled else { continue }
                        take(polled.result, polled.revision)
                        let polledFilled = (polled.result?.items ?? [:]).values.filter { $0.status == "filled" }.count
                        if polledFilled != known {
                            svlog("sync: read again, the engine now has \(polledFilled) answers (was \(known))")
                            known = polledFilled
                            Task { @MainActor [weak self] in await self?.checkSettled(visit) }
                        }
                        if (polled.revision ?? 0) >= targetRev && polled.result?.meta?.backgroundDeltaPending != true {
                            return
                        }
                    }
                }
                return
            }
        }
    }

    /// Sends the whole conversation so far to the engine, which fills the checklist from it.
    /// One run at a time; lines that arrive meanwhile go with the next run.
    private func syncTranscript() {
        needsSync = true
        guard !transcribing else { return }
        transcribing = true
        Task { @MainActor in
            while needsSync {
                needsSync = false
                // While only one voice has been heard, nobody knows whether it is the installer or the customer,
                // so the engine is not told it is the installer (it ignores an installer saying "I want 10 kW").
                let known = rolesKnown
                // Every piece is its own segment for the engine, also when the screen shows them as one line.
                // The engine is not told who spoke: it works that out from what is said, and it does that
                // well ("Homeowner requested 15 kW"). The voice model's names are for the screen only: in a loud
                // room it called nearly every line the installer's (phone log, 29 Nov 10:44: 13 lines, 0 answers),
                // and the engine takes no wish from a line it is told the installer said.
                let segments: [[String: Any]] = spoken.flatMap { line -> [[String: Any]] in
                    let who = "Speaker"
                    if line.pieces.isEmpty { return [["timeSeconds": line.seconds, "speaker": who, "text": line.text]] }
                    return line.pieces.map { ["timeSeconds": $0.seconds, "speaker": who, "text": $0.text] }
                }
                let visit = sessionID
                let photosBefore = knownPhotos
                do {
                    let analyzed: SessionResponse = try await Backend.post("/api/analyze", [
                        "session_id": visit, "mode": "gemini", "check_stage": "mid_visit",
                        "transcript": ["meetingName": "Live Site Visit", "segments": segments],
                        "replace_transcript": true, "client_context_md": clientContext, "company_context_md": companyContext,
                    ], timeout: 240)
                    guard visit == sessionID else { continue }
                    await noticeLoss(analyzed.visitMeta, sentWith: photosBefore, visit: visit)
                    guard visit == sessionID else { continue }
                    take(analyzed.result, analyzed.revision)
                    // For reading a visit afterwards: how much was sent and what the checklist holds now (no words).
                    let filled = (analyzed.result?.items ?? [:]).values.filter { $0.status == "filled" }.compactMap(\.title)
                    svlog("sync: \(segments.count) spoken lines sent (roles known: \(known)); the engine has \(filled.count) answers: \(filled.prefix(12).joined(separator: "; "))")
                    // Do not let `/stt/settled` delay waiting for the background checklist delta.
                    Task { @MainActor [weak self] in await self?.checkSettled(visit) }
                    if analyzed.result?.meta?.backgroundDeltaPending != false {
                        readAgainLater(visit, afterRevision: analyzed.revision ?? revision)
                    }
                    refreshSuggestions()
                } catch {
                    guard visit == sessionID else { continue }
                    svlog("sync: FAILED \(error.localizedDescription)")
                    engineNote = "The checklist didn't update from the conversation: \(error.localizedDescription)"
                }
            }
            transcribing = false
        }
    }

    // MARK: Voice assistant (Gradium speech, through the engine)

    /// The notification whose line was really played aloud ("Also spoken" shows only for that one).
    private(set) var spokenBanner: UUID?

    private var lastVoiceToggle = Date.distantPast

    /// Flips the voice switch. A second tap within a second is ignored: on the phone one press registered twice.
    func toggleVoice() {
        guard Date().timeIntervalSince(lastVoiceToggle) > 0.4 else {
            svlog("voice: second tap ignored")
            return
        }
        lastVoiceToggle = Date()
        withAnimation(.snappy) { voiceOn.toggle() }
        voiceToggled()
    }

    func voiceToggled() {
        svlog("voice: switch is now \(voiceOn ? "ON" : "off")")
        if voiceOn {
            speak("The agent is on.", for: nil)
            loadVoiceClips()
            // While the agent is on, the microphone listens for "hey agent" (and takes nothing else down,
            // unless "Listen to the conversation" is on too).
            if !listening { startListening(forAgent: true) }
        } else {
            voice.stop()
            agentSpeaking = false
            leaveAgent(spoken: false)
            if agentOnlyMic { stopListening() }
        }
    }

    private let voice = StreamPlayer()

    /// Says one line in the agent's voice. The audio is streamed and starts playing while it is still being made.
    private func speak(_ text: String, for bannerID: UUID?, always: Bool = false) {
        // `always`: the rep called the agent himself ("hey agent"), so it answers aloud even with the switch off.
        guard voiceOn || always, !text.isEmpty else { return }
        let visit = sessionID
        var request = URLRequest(url: Backend.baseURL.appendingPathComponent("/stt/speak"), timeoutInterval: 40)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // Like every call of a visit: its id and its token, so the relay can refuse anyone else.
        request.setValue(Backend.visitToken(for: visit), forHTTPHeaderField: "X-Visit-Token")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["session_id": visit, "text": text])
        if !listening {
            try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try? AVAudioSession.sharedInstance().setActive(true)
        }
        let asked = Date()
        voice.play(request, started: { [weak self] in
            guard let self, self.voiceOn || always, visit == self.sessionID else { return }
            svlog("voice: first sound after \(String(format: "%.2f", Date().timeIntervalSince(asked)))s")
            self.agentSpeaking = true
            if let bannerID { self.spokenBanner = bannerID }
        }, finished: { [weak self] in
            self?.agentSpeaking = false
            self?.agentSpokeAt = Date()
        })
    }
}

/// The office's link to an ended visit.
struct Handoff: Identifiable {
    let id = UUID()
    let project: String
    let url: URL
    let photos: Int
    let open: Int
    let notCaptured: Int
}

struct PieceResponse: Decodable {
    /// installer | customer, from the relay's voice model; and how close the voice is to the installer's (0...1).
    let speaker: String?
    let voice_score: Double?
    struct Turn: Decodable {
        let speaker: String?    // installer | customer | unknown
        let text: String?
    }
    let text: String?
    let turns: [Turn]?
    let error: String?
}

struct SpeechResponse: Decodable {
    let audio: String?
    let error: String?
    enum CodingKeys: String, CodingKey { case error, audio = "audio_base64" }
}

extension UIImage {
    /// Upright and at most 1600 px on the long side, so the engine's boxes line up with what is shown.
    func preparedForUpload(maxSide: CGFloat = 1600) -> UIImage {
        let scale = min(1, maxSide / max(size.width, size.height))
        let target = CGSize(width: (size.width * scale).rounded(), height: (size.height * scale).rounded())
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        return UIGraphicsImageRenderer(size: target, format: format).image { _ in
            draw(in: CGRect(origin: .zero, size: target))
        }
    }
}
