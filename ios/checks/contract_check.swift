// Live contract check: the app's own decoder (SiteVisit/OnSite/Backend.swift, Lenient.swift, Verdict.swift)
// against the live engine, without a Mac. Compile those three files with this one as main.swift:
//   swiftc Backend.swift Lenient.swift Verdict.swift main.swift -o contract && ./contract good.jpg flawed.jpg
// Photos: samples/synthetic-visit/photos/01-meter-cabinet-open.jpg (the good retake) and 04-meter-cabinet-blurry.jpg
// (the flawed first try) on main: drawn, no real home.
// It makes one visit "contract-check-<random>", prints what the phone would show, and resets that visit at the end.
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
func noYear(_ s: String) -> Bool { s.range(of: #"(19|20)\d{2}"#, options: .regularExpression) == nil }

struct Reset: Decodable { @Lenient var cleared: Bool? }
struct Version: Decodable { @Lenient var commit: String? }
struct Raw: Decodable {}

let args = CommandLine.arguments
guard args.count >= 3, let retake = FileManager.default.contents(atPath: args[1]),
      let blurry = FileManager.default.contents(atPath: args[2]) else {
    print("usage: contract <good.jpg> <flawed.jpg> [<another-photo.jpg> <transcript.json>]"); exit(2)
}
let visit = "contract-check-" + UUID().uuidString.prefix(8).lowercased()
print("engine: \(Backend.baseURL.absoluteString)  visit: \(visit)")

func upload(_ data: Data, replacing: String? = nil) async throws -> (UploadResponse, Double) {
    let start = Date()
    let response: UploadResponse = try await Backend.post("/api/upload-photo", [
        "session_id": visit, "upload_id": UUID().uuidString,
        "data_url": "data:image/jpeg;base64," + data.base64EncodedString(),
        "object_label": "primary", "supersedes_photo_id": replacing, "check_stage": "mid_visit", "client_context_md": "",
    ])
    return (response, Date().timeIntervalSince(start))
}

func say(_ r: UploadResponse) -> Verdict {
    let n = r.nudge
    return Verdict.photo(status: n?.status, category: n?.category, issues: n?.qualityIssues ?? [], hazards: n?.hazards ?? [],
                         hint: n?.silentHint, receipt: n?.receiptText ?? r.receipt, manufacturer: n?.manufacturer, model: n?.heaterModel)
}

// A named function, not one closure: the compiler checks it statement by statement.
func run() async throws {
        // Which engine this run is about (GET /api/version exists since f3f83e1).
        let version: Version? = try? await Backend.get("/api/version")
        print("engine commit: " + (version?.commit ?? "not reported"))
        // 1. A flawed photo: the first call of a visit. Backend.swift sends the visit's token from this call on.
        let (bad, t1) = try await upload(blurry)
        let v1 = say(bad)
        print(String(format: "  blurry: %.1f s, status %@, title '%@', line '%@', boxes %d", t1, bad.nudge?.status ?? "nil",
                     v1.title, v1.line, bad.nudge?.boxes?.count ?? 0))
        // The sample pictures are the same bytes every run. When the engine answers from an earlier check of
        // them, the seconds above are not what a new camera shot takes.
        print("  answered from an earlier check of the same picture: blurry \(bad.nudge?.cacheHit == true)")
        check("first answer decodes with a photo id", bad.photoID != nil && bad.nudge?.status != nil, bad.photoID ?? "nil")
        check("flawed photo asks for a retake", bad.nudge?.status == "retake", bad.nudge?.status ?? "nil")
        check("verdict names the flaw, not the receipt", !v1.line.contains("detail not visible") && v1.title != "Take it again", v1)

        // 2. The retake replaces it.
        let (good, t2) = try await upload(retake, replacing: bad.photoID)
        let v2 = say(good)
        print(String(format: "  retake: %.1f s, status %@, title '%@', line '%@'", t2, good.nudge?.status ?? "nil", v2.title, v2.line))
        print("  answered from an earlier check of the same picture: retake \(good.nudge?.cacheHit == true)")
        // An old cabinet shown well is accepted either plainly or as a note for the planner; never sent back.
        check("retake accepted", ["ok", "specialist_review"].contains(good.nudge?.status ?? ""), good.nudge?.status ?? "nil")
        let slots = good.result?.imageSlots ?? [:]
        let filled = slots.filter { !$0.value.isEmpty }
        check("the retake fills a photo slot", filled.values.contains { $0.contains { $0.text == good.file } }, filled)
        check("the flawed photo left every slot", !slots.values.contains { $0.contains { $0.text == bad.file } })
        check("no year on screen in the verdict", noYear(v2.title + v2.line), v2)
        let shownFlags = (good.result?.flags ?? []).filter(\.shown)
        check("no year in any shown flag", shownFlags.allSatisfy { noYear($0.headline + ($0.detail ?? "")) })
        print("  flags shown: \(shownFlags.count) of \(good.result?.flags?.count ?? 0); urgency: \(shownFlags.map { $0.urgency ?? "-" })")

        // 3. Reading the visit back, with the token.
        let now: SessionResponse = try await Backend.get("/api/session", query: ["session_id": visit])
        check("visit reads back with the token", (now.revision ?? 0) >= (good.revision ?? 1), now.revision ?? -1)

        // 4. The office page opens with the token, and so do its photos.
        func status(_ url: URL) async -> Int {
            ((try? await URLSession.shared.data(from: url))?.1 as? HTTPURLResponse)?.statusCode ?? 0
        }
        if let url = Backend.handoffURL(visit: visit) {
            let (data, resp) = try await URLSession.shared.data(from: url)
            let page = String(decoding: data, as: UTF8.self)
            check("handoff page opens", (resp as? HTTPURLResponse)?.statusCode == 200, (resp as? HTTPURLResponse)?.statusCode ?? 0)
            // Random ids (the visit, photo file names, the token in photo links) can contain four digits that look like a year.
            let words = page.replacingOccurrences(of: visit, with: "")
                .replacingOccurrences(of: #"upload_[0-9a-f]+\.jpg|token=[A-Za-z0-9_\-]+"#, with: "", options: .regularExpression)
            check("handoff page has no product name and no year", !page.contains("SiteGate") && noYear(words))
            if let img = page.range(of: #"src=['"](/photos/[^'"]+)['"]"#, options: .regularExpression) {
                let path = page[img].dropFirst(5).dropLast().replacingOccurrences(of: "&amp;", with: "&")
                let photo = URL(string: Backend.baseURL.absoluteString + path)!
                let code = await status(photo)
                check("the office page's photo loads", code == 200, code)
            } else {
                check("the office page shows a photo", false, "no <img src='/photos/...'>")
            }
        }

        // 5. The gate: without the token the visit, its page and its photo are refused.
        // (Reported, not failed, while the engine's token check is off.)
        var bare = URLComponents(url: Backend.baseURL.appendingPathComponent("api/session"), resolvingAgainstBaseURL: false)!
        bare.queryItems = [URLQueryItem(name: "session_id", value: visit)]
        var closed: [String: Int] = [:]
        closed["visit"] = await status(bare.url!)
        closed["office page"] = await status(Backend.baseURL.appendingPathComponent("handoff/" + visit))
        closed["photo"] = await status(Backend.baseURL.appendingPathComponent("photos/" + (good.file ?? "none")))
        closed["visit list"] = await status(Backend.baseURL.appendingPathComponent("api/sessions"))
        let closedLine: String = closed.keys.sorted().map { key in "\(key) \(closed[key] ?? 0)" }.joined(separator: ", ")
        print("  without a token: " + closedLine)
        check("without a token everything of the visit is refused", closed.values.allSatisfy { $0 == 403 }, closed)

        // 6. The rep corrects an answer (C7): the engine stores it with the rep's edit as its source,
        //    the visit reads back with it, and the office page shows it.
        let schema: ChecklistSchema = try await Backend.get("/api/schema")
        let allItems: [ChecklistSchema.Item] = (schema.blocks ?? []).flatMap { $0.segments ?? [] }.flatMap { $0.items ?? [] }
        let radios: [ChecklistSchema.Item] = allItems.filter { $0.type == "Radio" && ($0.parts?.count ?? 0) >= 2 }
        if let radio = radios.first, let itemID = radio.id, let option = radio.parts?.last?.text, let title = radio.title {
            let start = Date()
            let override: [String: Any] = ["value": option, "note": "Edited on site"]
            let _: SessionResponse = try await Backend.post("/api/refine", [
                "session_id": visit, "check_stage": "mid_visit", "overrides": [itemID: override],
            ])
            let after: SessionResponse = try await Backend.get("/api/session", query: ["session_id": visit])
            let took = Date().timeIntervalSince(start)
            let item = after.result?.items?[itemID]
            print(String(format: "  correction: '%@' set to '%@', saved and read back in %.2f s", title, option, took))
            check("correction: the engine has the new value", item?.value?.text == option && item?.status == "filled", item?.value?.text ?? "nil")
            check("correction: its source is the rep's edit", (item?.evidence ?? []).contains { $0.type == "user_edit" })
            check("correction: saved and read back within 3 s", took < 3, took)
            if let url = Backend.handoffURL(visit: visit) {
                let page = String(decoding: (try await URLSession.shared.data(from: url)).0, as: UTF8.self)
                check("correction: the office page shows it", page.contains("<strong>\(title)</strong></td><td>filled</td><td>\(option)</td>"))
            }
        } else {
            check("correction: the checklist has a choice item to set", false)
        }
        // Several options (a list) and free text (a string), in one call like two quick edits.
        let boxes: [ChecklistSchema.Item] = allItems.filter { $0.type == "Checkbox" && ($0.parts?.count ?? 0) >= 2 }
        let texts: [ChecklistSchema.Item] = allItems.filter { $0.type == "Freetext" }
        if let box = boxes.first, let boxID = box.id, let free = texts.first, let freeID = free.id {
            let two: [String] = (box.parts ?? []).prefix(2).compactMap { $0.text }
            let list: [String: Any] = ["value": two, "note": "Edited on site"]
            let typed: [String: Any] = ["value": "typed on site", "note": "Edited on site"]
            let _: SessionResponse = try await Backend.post("/api/refine", [
                "session_id": visit, "check_stage": "mid_visit", "overrides": [boxID: list, freeID: typed],
            ])
            let after: SessionResponse = try await Backend.get("/api/session", query: ["session_id": visit])
            let boxValue = after.result?.items?[boxID]?.value?.text
            let freeValue = after.result?.items?[freeID]?.value?.text
            check("correction: several options are stored", boxValue == two.joined(separator: ", "), boxValue ?? "nil")
            check("correction: free text is stored", freeValue == "typed on site", freeValue ?? "nil")
        } else {
            check("correction: the checklist has a checkbox and a free-text item", false)
        }

        // 6b. Optional and slow (the engine reads a conversation, about a minute): what was said against what
        //     a photo shows, and the rep settling it. Needs two more arguments: one more photo and a transcript
        //     file (samples/synthetic-visit: photos/02-boiler-hot-water-tank.jpg, transcript.json).
        if args.count >= 5, let another = FileManager.default.contents(atPath: args[3]),
           let spoken = FileManager.default.contents(atPath: args[4]),
           let transcript = try JSONSerialization.jsonObject(with: spoken) as? [String: Any] {
            let _ = try await upload(another)
            let read: SessionResponse = try await Backend.post("/api/analyze", [
                "session_id": visit, "mode": "gemini", "check_stage": "mid_visit",
                "transcript": transcript, "replace_transcript": true,
            ], timeout: 240)
            let flagsBefore: [Flag] = read.result?.flags ?? []
            let ageFlags: [Flag] = flagsBefore.filter { !Screen.shows(flagCode: $0.code, text: nil) }
            print("  with the conversation: \(flagsBefore.count) flags, \(ageFlags.count) of them a heater-age flag the app hides")
            let conflict: Flag? = flagsBefore.first { $0.type == "conflict" && $0.shown && $0.targetItemID != nil }
            if let conflict, let target = conflict.targetItemID {
                let current: String = read.result?.items?[target]?.value?.text ?? ""
                let options: [String] = allItems.first { $0.id == target }?.parts?.compactMap { $0.text } ?? []
                let confirmed: String = options.contains(current) ? current : (options.first ?? "confirmed on site")
                let start = Date()
                let settle: [String: Any] = ["value": confirmed, "note": "Edited on site"]
                let settled: SessionResponse = try await Backend.post("/api/refine", [
                    "session_id": visit, "check_stage": "mid_visit", "overrides": [target: settle],
                ])
                let took = Date().timeIntervalSince(start)
                let left: [Flag] = (settled.result?.flags ?? []).filter { $0.type == "conflict" && $0.targetItemID == target }
                print(String(format: "  conflict '%@' on its item settled by the rep in %.2f s; conflicts left on that item: %d",
                             conflict.code ?? "?", took, left.count))
                check("conflict: the engine drops it once the rep has set the item", left.isEmpty, left.map { $0.code ?? "?" })
                check("conflict: settled within 3 s", took < 3, took)
                if let url = Backend.handoffURL(visit: visit), let words = conflict.text?.prefix(30) {
                    let page = String(decoding: (try await URLSession.shared.data(from: url)).0, as: UTF8.self)
                    check("conflict: the office page no longer lists it", !page.contains(words))
                }
            } else {
                check("conflict: the conversation and the photo gave a conflict to settle", false, flagsBefore.map { $0.code ?? "?" })
            }
        }

        // 7. A write to the visit without its token: the engine binds the token the app chose on the
        //    first call and refuses every later call without it (hub M-0491, live since M-0512).
        var bareWrite = URLRequest(url: Backend.baseURL.appendingPathComponent("api/analyze"))
        bareWrite.httpMethod = "POST"
        bareWrite.setValue("application/json", forHTTPHeaderField: "Content-Type")
        bareWrite.httpBody = try JSONSerialization.data(withJSONObject: ["session_id": visit, "mode": "catalog", "check_stage": "mid_visit"])
        let (bareData, bareResp) = try await URLSession.shared.data(for: bareWrite)
        let leaked = String(decoding: bareData, as: UTF8.self).contains("access_token")
        let bareCode = (bareResp as? HTTPURLResponse)?.statusCode ?? 0
        print("  a write without the token answers \(bareCode); the token is in that answer: \(leaked)")
        check("a write without the token is refused and leaks no token", bareCode == 403 && !leaked, bareCode)

        // 8. One odd field must not sink the answer.
        let odd = #"{"revision":"seven","photo_id":"ph_x","nudge":{"status":"retake","quality_issues":["dark"],"latency_sec":"slow","bounding_boxes":[{"box_2d":["a"],"label":3}]},"result":{"flags":[{"code":"missing_photo_1","text":"Missing required photo: 'Roof tile' (PV > PV: Roof planning).","evidence":"none"}],"items":{"a":{"status":5}}}}"#
        let parsed = try JSONDecoder().decode(UploadResponse.self, from: Data(odd.utf8))
        check("odd fields: status still read", parsed.nudge?.status == "retake" && parsed.photoID == "ph_x", parsed.nudge?.status ?? "nil")
        check("odd fields: flags still read", parsed.result?.flags?.count == 1)
        check("odd fields: verdict still names the flaw", say(parsed).title == "Too dark")

        let reset: Reset = try await Backend.post("/api/reset-session", ["session_id": visit])
        check("visit reset", reset.cleared == true)
}

let done = DispatchSemaphore(value: 0)
Task {
    do {
        try await run()
    } catch {
        print("FAIL engine call: \(error.localizedDescription)"); failures += 1
    }
    done.signal()
}
done.wait()
print(failures == 0 ? "ALL PASS" : "\(failures) FAILED")
exit(failures == 0 ? 0 : 1)
