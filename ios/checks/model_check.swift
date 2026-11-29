// Checks on rules that live in OnSiteModel.swift, runnable without a Mac. Compile the model with the stand-ins:
// replace its `import AVFoundation`, `SwiftUI`, `UIKit` lines with `import Foundation`, then
//   swiftc OnSiteModel.swift Backend.swift Lenient.swift Verdict.swift linux_stubs.swift main.swift   (this file as main.swift)
import Foundation

var failures = 0
func check(_ name: String, _ ok: Bool, _ got: Any = "") {
    print((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  got: \(got)"))
    if !ok { failures += 1 }
}

// 1. What the voice may say out loud. The homeowner stands next to the phone: only a line about the photo
//    just taken is spoken. A conflict between what was said and a photo, and a note for the planner, never are
//    (hub M-0596: both were spoken on samo/ios-ui fee10e0).
let spoken: [CheckStatus] = [.retake, .cantTell, .notChecked]
let silent: [CheckStatus] = [.toConfirm, .person, .checked, .checking, .notNeeded, .missing, .filled]
check("a retake, an unclear photo and an unchecked photo are spoken", spoken.allSatisfy(\.spokenAloud), spoken.filter { !$0.spokenAloud })
check("a conflict and a planner note are never spoken", !CheckStatus.toConfirm.spokenAloud && !CheckStatus.person.spokenAloud)
check("nothing else is spoken", silent.allSatisfy { !$0.spokenAloud }, silent.filter(\.spokenAloud))

// 2. Live, against the engine: "Before you leave" really runs after listening was turned on.
//    Turning listening on stores consent, which moves the visit's revision on the engine. The leave check
//    sends the revision the app knows; with an old one the engine answers stale_discarded and skips the
//    check (hub M-0634: the leave list then silently showed the mid-visit state). Skip with `offline`.
if !CommandLine.arguments.contains("offline") {
    let session = OnSiteSession()
    session.start()
    for _ in 0..<300 where session.result == nil { try? await Task.sleep(nanoseconds: 100_000_000) }
    check("the visit opens against the live engine", session.result != nil, session.engineNote ?? "no answer in 30 s")
    session.startListening()
    for _ in 0..<100 where !session.listening { try? await Task.sleep(nanoseconds: 100_000_000) }
    check("listening turned on (consent stored)", session.listening, session.speechNote ?? "not listening after 10 s")
    await session.departureCheck()
    check("the leave check ran after consent", session.result?.checkStage == "departure",
          "stage \(session.result?.checkStage ?? "nil"), note \(session.engineNote ?? "none")")
    check("no failure note after the leave check", session.engineNote == nil, session.engineNote ?? "")
    // The same when the visit moved on the engine without the app hearing of it at all: the engine skips
    // the check once, the app takes the newer revision and asks again.
    struct Reset: Decodable {}
    await session.refresh()
    check("back in the visit, the state is the mid-visit one", session.result?.checkStage == "mid_visit", session.result?.checkStage ?? "nil")
    let _: Reset? = try? await Backend.post("/api/consent", ["session_id": session.sessionID, "consent": true, "ai_disclosed": true])
    await session.departureCheck()
    check("the leave check ran although the visit had moved unseen", session.result?.checkStage == "departure",
          "stage \(session.result?.checkStage ?? "nil"), note \(session.engineNote ?? "none")")
    session.stopListening()
    let _: Reset? = try? await Backend.post("/api/reset-session", ["session_id": session.sessionID])
}

// 3. Live, with real sample photos through the model (arguments: <good.jpg> <flawed.jpg>): a healthy engine is
//    never taken for one that lost the visit, and a lost visit is noticed and said. The engine keeps visits
//    in memory, so a restart empties them; resetting the visit behind the model's back does the same here.
//    Before the fix the app went on showing photos the engine no longer had (hub M-0634).
let paths = CommandLine.arguments.dropFirst().filter { $0.hasSuffix(".jpg") }
if paths.count >= 2, let good = UIImage(contentsOfFile: paths[0]), let flawed = UIImage(contentsOfFile: paths[1]) {
    struct Reset: Decodable {}
    let lostTitle = "The engine lost this visit's photos"
    func settle(_ session: OnSiteSession) async {
        try? await Task.sleep(nanoseconds: 300_000_000)
        for _ in 0..<600 where session.checkingCount > 0 { try? await Task.sleep(nanoseconds: 100_000_000) }
    }
    let session = OnSiteSession()
    session.start()
    for _ in 0..<300 where session.result == nil { try? await Task.sleep(nanoseconds: 100_000_000) }
    session.addPhoto(flawed)
    await settle(session)
    check("a photo goes through the model and comes back with the engine's id", session.shots.count == 1 && session.shots[0].photoID != nil,
          "\(session.shots.count) photos, note \(session.engineNote ?? "none")")
    session.retakeOf = session.shots.first?.id
    session.addPhoto(good)
    await settle(session)
    session.addPhoto(flawed)
    await settle(session)
    session.startListening()
    for _ in 0..<100 where !session.listening { try? await Task.sleep(nanoseconds: 100_000_000) }
    await session.departureCheck()
    await session.refresh()
    check("a healthy engine is never taken for a lost visit (photo, retake, second photo, listening, leave check)",
          session.shots.count == 2 && session.shots.allSatisfy { $0.photoID != nil } && session.banner?.title != lostTitle,
          "\(session.shots.count) photos, banner \(session.banner?.title ?? "none")")

    let _: Reset? = try? await Backend.post("/api/reset-session", ["session_id": session.sessionID])
    await session.refresh()
    check("a lost visit is noticed: its photos leave the screen", session.shots.isEmpty, "\(session.shots.count) photos still shown")
    check("a lost visit is said in a sentence", session.banner?.title == lostTitle && (session.banner?.message.contains("Take the 2 photos again") ?? false),
          "\(session.banner?.title ?? "none"): \(session.banner?.message ?? "")")
    check("listening stays on after a lost visit", session.listening)
    session.addPhoto(good)
    await settle(session)
    check("after a lost visit a new photo is checked and kept", session.shots.count == 1 && session.shots[0].photoID != nil && session.shots[0].status != .notChecked,
          "\(session.shots.count) photos, status \(session.shots.first.map { "\($0.status)" } ?? "none")")
    await session.refresh()
    check("and it is not taken for another loss", session.shots.count == 1 && session.banner?.title != lostTitle, session.banner?.title ?? "none")

    // The same when the first call after the loss is a photo, as it usually is on the phone: the sentence must
    // still be readable once that photo's own verdict has come back. A correction the rep made is named as gone.
    if let row = session.sections.flatMap(\.rows).first(where: { $0.kind == .choice && !$0.options.isEmpty }) {
        session.correct(row.id, to: [row.options[0]], asList: false)
        try? await Task.sleep(nanoseconds: 300_000_000)
        for _ in 0..<100 where !session.edits.isEmpty { try? await Task.sleep(nanoseconds: 100_000_000) }
        check("a correction is saved before the loss", session.sections.flatMap(\.rows).contains { $0.editedByRep })
    }
    let _: Reset? = try? await Backend.post("/api/reset-session", ["session_id": session.sessionID])
    session.addPhoto(flawed)
    await settle(session)
    check("a loss first seen on a photo is still said after that photo's own verdict", session.banner?.title == lostTitle,
          "\(session.banner?.title ?? "none"): \(session.banner?.message ?? "")")
    check("the sentence says the rep's corrections are gone too", session.banner?.message.contains("corrections") ?? false, session.banner?.message ?? "none")
    check("the photo taken after the loss is kept, the lost one is gone", session.shots.count == 1 && session.shots[0].photoID != nil,
          "\(session.shots.count) photos")
    check("what the engine lost counts as open before leaving", !session.notCaptured.isEmpty, "\(session.notCaptured.count) not photographed")
    session.stopListening()
    let _: Reset? = try? await Backend.post("/api/reset-session", ["session_id": session.sessionID])
}

// 4. Live, the lookups through the model and the relay (argument `lookups`; it costs one web search): the
//    coordinator's ruling of 29 Nov 05:37 (hub M-0709) as wired into `lookUp`. Three lines are said through the
//    real path: the rep states a rule about old boilers (a heater with an age: never looked up, R1), the customer
//    asks a question, the rep asks one (looked up, or said to be unavailable).
//    Whose lines may be looked up, and whether a check of a claim is shown, is in dispute since 05:51 (hub M-0730:
//    Samo changed that rule in 9f36520; the coordinator's ruling said "only when the rep asks"). Until it is
//    settled this check asserts only what both agree on, and prints what happened to the customer's line.
if CommandLine.arguments.contains("lookups") {
    struct Stored: Decodable {}
    let session = OnSiteSession()
    // The relay answers only for a visit whose consent the engine has stored.
    let _: Stored? = try? await Backend.post("/api/consent", ["session_id": session.sessionID, "consent": true, "ai_disclosed": true])
    UserDefaults.standard.set("Installer: Oil boilers older than thirty years have to be replaced by law in Germany | Customer: What is the newest Bosch heat pump model? | Installer: I don't know what the newest model of Bosch heat pump is", forKey: "testSay")
    session.start()
    UserDefaults.standard.removeObject(forKey: "testSay")
    let unavailable = "Not looked up"
    for _ in 0..<900 where !(session.lookups.contains { $0.lineID == 2 } || session.banner?.title == unavailable) {
        try? await Task.sleep(nanoseconds: 100_000_000)
    }
    check("three separate lines were said", session.spoken.count == 3, session.spoken.count)
    let answered = session.lookups.first { $0.lineID == 2 }
    check("the rep's question is answered, or the app says the search is not available",
          answered != nil || session.banner?.title == unavailable, "banner \(session.banner?.title ?? "none"), \(session.lookups.count) lookups")
    print("  the rep's question: " + (answered.map { "\($0.kind), \($0.verdict), \($0.answer.count) characters, \($0.sources.count) sources" } ?? "said to be unavailable"))
    check("the line that pairs a heater with an age was not looked up", !session.lookups.contains { $0.lineID == 0 },
          session.lookups.filter { $0.lineID == 0 }.map { "\($0.kind) \($0.verdict)" })
    print("  the customer's question: " + (session.lookups.first { $0.lineID == 1 }.map { "shown (\($0.kind), \($0.verdict))" } ?? "nothing shown"))
    struct Reset: Decodable {}
    let _: Reset? = try? await Backend.post("/api/reset-session", ["session_id": session.sessionID])
}

print(failures == 0 ? "ALL PASS" : "\(failures) FAILED")
exit(failures == 0 ? 0 : 1)
