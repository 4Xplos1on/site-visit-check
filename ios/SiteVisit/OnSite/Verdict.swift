import Foundation

// The words the salesperson reads about a photo, built from the engine's photo check.
// Plain words: what is wrong and what to do. Foundation only, so it can be checked off a Mac
// (`ios/checks/verdict_check.swift`).
//
// Rules held here, not in the views:
// - the heater's year or age never reaches the screen (the engine puts it in its sentences);
// - a flag that compares the heater's age with what was said is never shown;
// - nothing here suggests questions to ask the homeowner.

struct Verdict: Equatable {
    /// Short: the flaw, or what was checked. "Too dark", "Service tag, not the nameplate".
    var title: String
    /// One sentence: what to do next, or what was found.
    var line: String

    /// What the agent says into the rep's ear for this verdict: a few words, the flaw and what to do. The rep is
    /// talking to the customer meanwhile, so nothing here is a sentence. Nil: nothing is said (a note for the planner).
    var say: String? {
        switch title {
        case "It's closed, so the inside isn't in the photo": return "Cabinet's closed. Open it."
        case "Service tag, not the nameplate": return "Service tag. Shoot the nameplate."
        case "A screen or a printout", "Not the real thing": return "Shoot the real thing."
        case "Finger in the photo": return "Finger on the lens. Again."
        case "Something is in the way": return "Something's in the way."
        case "Too dark": return "Too dark. Again."
        case "Too close": return "Too close. Step back."
        case "Blurry": return "Blurry. Hold still."
        case "Glare": return "Glare. Change the angle."
        case "Label not readable": return "Can't read the label. Move closer."
        case "Can't tell what this shows": return "Can't tell what that is."
        case "Take it again": return "Take it again."
        case "Not checked": return "Not checked. Take it again."
        case "Nameplate readable": return "Nameplate's good."
        case "For the planner": return nil
        default: return title.hasSuffix(" checked") ? title + "." : nil
        }
    }

    /// A hint as it is said: only what to do. "Too dark — turn on a light" is said as "Turn on a light."
    static func said(_ hint: String?) -> String? {
        guard var text = hint?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        if let dash = text.range(of: " — ") ?? text.range(of: " - ") { text = String(text[dash.upperBound...]) }
        // One sentence at most.
        if let stop = text.firstIndex(where: { ".!?".contains($0) }) { text = String(text[..<stop]) }
        text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let first = text.first else { return nil }
        return first.uppercased() + text.dropFirst() + "."
    }

    /// Builds the verdict from the engine's `nudge` fields.
    static func photo(status: String?, category: String?, issues: [String], hazards: [String],
                      hint: String?, receipt: String?, manufacturer: String? = nil, model: String? = nil) -> Verdict {
        let codes = Set(issues + hazards)
        let thing = Self.thing(category)

        // A closed cabinet: the installer is standing in front of it, so say what to do. A door that opens by
        // hand may be opened; a seal or a screwed cover never (that is the electrician's).
        if codes.contains("closed_cover") || hazards.contains(where: { $0.hasPrefix("closed_") }) {
            return Verdict(title: "It's closed, so the inside isn't in the photo",
                           line: "If the door opens by hand, open it and take the photo again. Never break a seal or unscrew a cover: if it's sealed or locked, say so below and the electrician will check it.")
        }

        switch status {
        case "retake", "cannot_tell", "not_site_photo":
            if let flaw = Self.flaw(codes, thing: thing, status: status) { return flaw }
            if status == "cannot_tell" {
                return Verdict(title: "Can't tell what this shows",
                               line: Screen.onScreen(hint, category: category) ?? "Photograph the equipment itself: the meter cabinet, the roof or the heating.")
            }
            if status == "not_site_photo" {
                return Verdict(title: "Not the real thing", line: "Photograph the equipment itself, not a picture of it.")
            }
            return Verdict(title: "Take it again",
                           line: Screen.onScreen(hint, category: category) ?? "The photo doesn't show enough of the \(thing). Take it again.")

        case "specialist_review":
            return Verdict(title: "For the planner",
                           line: Screen.onScreen(hint, category: category) ?? "Saved. The planner will look at this one.")

        case "ok":
            if category == "heating_nameplate" {
                let name = [manufacturer, model].compactMap { $0?.trimmingCharacters(in: .whitespaces) }
                    .filter { !$0.isEmpty }.joined(separator: " ")
                return Verdict(title: "Nameplate readable",
                               line: name.isEmpty ? "Saved for the planner." : "\(name), saved for the planner.")
            }
            return Verdict(title: "\(thing.prefix(1).uppercased() + thing.dropFirst()) checked",
                           line: Screen.onScreen(hint, category: category) ?? "Saved to the checklist.")

        default:
            return Verdict(title: "Not checked",
                           line: "Saved, but the check didn't run. Nothing is claimed about it.")
        }
    }

    /// The flaw the engine named, in plain words. Order: what the rep can fix first, most specific first.
    private static func flaw(_ codes: Set<String>, thing: String, status: String?) -> Verdict? {
        if codes.contains("service_paper_not_nameplate") {
            return Verdict(title: "Service tag, not the nameplate",
                           line: "This is a service tag. Photograph the metal plate on the unit.")
        }
        if !codes.isDisjoint(with: ["brochure_or_screen_not_hardware", "printed_manual_or_brochure", "digital_screen_recapture"]) {
            return Verdict(title: "A screen or a printout",
                           line: "Photograph the equipment itself, not a picture of it.")
        }
        if codes.contains("finger_obstruction") {
            return Verdict(title: "Finger in the photo", line: "Keep your finger off the lens and take it again.")
        }
        if codes.contains("obstructed") {
            return Verdict(title: "Something is in the way", line: "Move what covers the \(thing) and take it again.")
        }
        if codes.contains("dark") {
            return Verdict(title: "Too dark", line: "Turn on a light or the flash and take it again.")
        }
        if codes.contains("too_zoomed_in") {
            return Verdict(title: "Too close", line: "Step back so the whole \(thing) is in the photo.")
        }
        if codes.contains("blur") {
            return Verdict(title: "Blurry", line: "Hold the phone still and take it again.")
        }
        if !codes.isDisjoint(with: ["flash_glare", "sun_glare"]) {
            return Verdict(title: "Glare", line: "Change the angle so the light doesn't reflect, then take it again.")
        }
        if codes.contains("unreadable_label") {
            return Verdict(title: "Label not readable", line: "Move closer to the label and hold still.")
        }
        if codes.contains("model_timeout_or_error") {
            return Verdict(title: "Not checked", line: "The check took too long. Take the photo again.")
        }
        if codes.contains("off_topic_cannot_tell") {
            return Verdict(title: "Can't tell what this shows",
                           line: "Photograph the equipment itself: the meter cabinet, the roof or the heating.")
        }
        return nil
    }

    /// The engine has two names for some kinds of photo (one it has seen before comes back under the second).
    /// One name each, so every rule that looks at the kind of photo sees the same one.
    static func kind(_ category: String?) -> String? {
        switch category {
        case "heating_system": return "heating"
        case "roof_surface": return "roof"
        case "hak_connection_box": return "hak"
        default: return category
        }
    }

    /// What the photo is of, in the words a salesperson uses.
    static func thing(_ category: String?) -> String {
        switch kind(category) {
        case "meter_cabinet": return "meter cabinet"
        case "meter_180": return "meter reading"
        case "hak": return "service connection box"
        case "roof": return "roof"
        case "roof_tile": return "roof tile"
        case "scaffolding": return "scaffolding area"
        case "solar_thermal": return "solar thermal system"
        case "heating": return "heating"
        case "heating_nameplate": return "nameplate"
        case "decentralized_dhw": return "water heater"
        case "indoor_hp_location": return "indoor unit spot"
        case "outdoor_hp_location": return "outdoor unit spot"
        case "wall_penetration_inside", "wall_penetration_outside": return "wall opening"
        case "existing_wallbox": return "wallbox"
        default: return "equipment"
        }
    }
}

enum Screen {
    // A year from 1950 to 2039, or words that state an age or a year of manufacture.
    private static let yearPattern = try! NSRegularExpression(
        pattern: #"\b(19[5-9]\d|20[0-3]\d)\b|\bbaujahr\b|\byears? old\b|\bmanufactur\w*\b|\bbuilt in\b|\byear\b|\bage\b"#,
        options: [.caseInsensitive])

    private static func hasYear(_ text: String) -> Bool {
        yearPattern.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil
    }

    /// The text without any bracket or sentence that carries a year or an age; nil when nothing is left.
    static func withoutYears(_ text: String?) -> String? {
        guard var text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        // Brackets first: "nameplate (THERMORA HX-24 C, year 1998, visible)" keeps "nameplate".
        let brackets = try! NSRegularExpression(pattern: #"\s*\([^()]*\)"#)
        for match in brackets.matches(in: text, range: NSRange(text.startIndex..., in: text)).reversed() {
            guard let range = Range(match.range, in: text), hasYear(String(text[range])) else { continue }
            text.removeSubrange(range)
        }
        // Then whole sentences, split after . ; ! ? followed by a space.
        var kept: [String] = []
        var current = ""
        let chars = Array(text)
        for (i, ch) in chars.enumerated() {
            current.append(ch)
            let atEnd = i == chars.count - 1
            if atEnd || (".;!?".contains(ch) && chars[i + 1] == " ") {
                let sentence = current.trimmingCharacters(in: .whitespaces)
                if !sentence.isEmpty, !hasYear(sentence) { kept.append(sentence) }
                current = ""
            }
        }
        let out = kept.joined(separator: " ").trimmingCharacters(in: .whitespaces)
        return out.isEmpty ? nil : out
    }

    private static let heaterWord = try! NSRegularExpression(
        // Also more than one ("boilers") and the German words inside a longer one ("Ölheizung", "Gaskessel").
        pattern: #"\b(boiler|heater|furnace|burner)s?\b|\bheating\b|\b\w*(heizung|kessel|therme)\w*\b"#, options: [.caseInsensitive])
    private static let ageOrYear = try! NSRegularExpression(
        pattern: #"\b(19[5-9]\d|20[0-3]\d)\b|\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty)[ -]+(years?|yrs?|jahre)\b|\bbaujahr\b|\byears? old\b"#,
        options: [.caseInsensitive])

    private static func matches(_ regex: NSRegularExpression, _ text: String) -> Bool {
        regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil
    }

    /// For answers and quotes taken from the conversation: the text without any clause that states the
    /// heater's age or year ("Gas boiler approx. 10 years old"). Other years stay (the house, the roof).
    /// Clauses end at ";" and at a full stop followed by a capital letter. Nil when nothing is left.
    static func withoutHeaterAge(_ text: String?) -> String? {
        guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        var clauses: [String] = []
        var current = ""
        let chars = Array(text)
        for (i, ch) in chars.enumerated() {
            current.append(ch)
            let next: Character? = i + 2 < chars.count ? chars[i + 2] : nil
            let sentenceEnd = ".!?".contains(ch) && i + 1 < chars.count && chars[i + 1] == " " && (next?.isUppercase ?? false)
            if i == chars.count - 1 || ch == ";" || sentenceEnd {
                clauses.append(current.trimmingCharacters(in: .whitespaces))
                current = ""
            }
        }
        let kept = clauses.filter { !$0.isEmpty && !(matches(heaterWord, $0) && matches(ageOrYear, $0)) }
        guard kept.count != clauses.count else { return text }
        var out = kept.joined(separator: " ").trimmingCharacters(in: .whitespaces)
        if out.hasSuffix(";") { out = String(out.dropLast()) + "." }
        guard let first = out.first else { return nil }
        return first.uppercased() + out.dropFirst()
    }

    /// For a quote shown as evidence: the speaker's words as they were, with any part stating the heater's
    /// age cut out and marked by an ellipsis, so an edited sentence is never read as theirs. Parts end at
    /// a comma, a semicolon or a full stop. Nil when nothing but the age was said.
    static func quoteWithoutHeaterAge(_ text: String?) -> String? {
        guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        var parts: [String] = []
        var current = ""
        let chars = Array(text)
        for (i, ch) in chars.enumerated() {
            current.append(ch)
            if i == chars.count - 1 || (",;.!?".contains(ch) && chars[i + 1] == " ") {
                parts.append(current.trimmingCharacters(in: .whitespaces))
                current = ""
            }
        }
        // The heater word may sit in one part and the age in the next ("the boiler, well, ten years old"):
        // once a sentence names the heater, every part of it with an age is cut.
        var out: [String] = []
        var heaterInSentence = false
        var cut = false
        for part in parts where !part.isEmpty {
            if matches(heaterWord, part) { heaterInSentence = true }
            if heaterInSentence && matches(ageOrYear, part) {
                if out.last != "\u{2026}" { out.append("\u{2026}") }
                cut = true
            } else {
                out.append(part)
            }
            if let last = part.last, ".!?".contains(last) { heaterInSentence = false }
        }
        guard cut else { return text }
        let kept = out.filter { $0 != "\u{2026}" }
        return kept.isEmpty ? nil : out.joined(separator: " ")
    }

    private static let question = try! NSRegularExpression(
        pattern: #"\?|\b(ask|confirm|check|verify|clarify)\b[^.;]*\b(homeowner|customer|owner|client|resident)\b"#,
        options: [.caseInsensitive])

    /// The app never suggests questions to ask the homeowner: a sentence that is a question, or that tells
    /// the rep to ask or confirm something with the homeowner, is dropped. Nil when nothing is left.
    static func withoutQuestions(_ text: String?) -> String? {
        guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        guard matches(question, text) else { return text }
        var kept: [String] = []
        var current = ""
        let chars = Array(text)
        for (i, ch) in chars.enumerated() {
            current.append(ch)
            if i == chars.count - 1 || (".!?".contains(ch) && chars[i + 1] == " ") {
                let sentence = current.trimmingCharacters(in: .whitespaces)
                if !sentence.isEmpty, !matches(question, sentence) { kept.append(sentence) }
                current = ""
            }
        }
        let out = kept.joined(separator: " ")
        return out.isEmpty ? nil : out
    }

    /// The one rule for engine text on its way to the screen: no heater year or age, no question for the
    /// homeowner. For a photo of the heating any year goes (a nameplate's year is the heater's); elsewhere
    /// only a clause that pairs a heater word with an age goes, so "built in 1974" on a roof flag stays.
    /// A web lookup's text as it may be shown, or nil. It is shown whole or not at all: when the rule for
    /// engine text would cut anything from it (a heater's age or year, a question for the homeowner), the
    /// whole lookup goes, because a fact check with its key clause cut out would mislead.
    static func lookup(_ text: String?) -> String? {
        guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        return onScreen(text) == text ? text : nil
    }

    static func onScreen(_ text: String?, category: String? = nil) -> String? {
        let heating = ["heating", "heating_nameplate", "decentralized_dhw"].contains(Verdict.kind(category) ?? "")
        return withoutQuestions(heating ? withoutYears(text) : withoutHeaterAge(text))
    }

    /// False for a flag that compares the heater's age with what was said (never on screen),
    /// or whose words are nothing but the heater's age or a question for the homeowner.
    static func shows(flagCode: String?, text: String?) -> Bool {
        let tokens = Set((flagCode ?? "").lowercased().split(separator: "_").map(String.init))
        if !tokens.isDisjoint(with: ["age", "year", "baujahr"]) { return false }
        if text != nil, onScreen(text) == nil { return false }
        return true
    }
}
