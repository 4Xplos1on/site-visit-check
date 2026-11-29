// Checks for SiteVisit/OnSite/Verdict.swift, runnable without a Mac:
//   swiftc ios/SiteVisit/OnSite/Verdict.swift ios/checks/verdict_check.swift -o /tmp/verdict_check && /tmp/verdict_check
// The engine inputs below are copied from live answers of the engine on agy-agent-2 (29 Nov, 01:51 to 02:00).
import Foundation

var failures = 0
func check(_ name: String, _ ok: Bool, _ got: Any = "") {
    print((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  got: \(got)"))
    if !ok { failures += 1 }
}
func noYear(_ s: String) -> Bool {
    s.range(of: #"(19|20)\d{2}|Baujahr|years old"#, options: .regularExpression) == nil
}

// 1. Nameplate accepted: the engine's receipt and hint carry "year 1998" and "1998".
let plate = Verdict.photo(status: "ok", category: "heating_nameplate", issues: [], hazards: [],
                          hint: "Readable nameplate: Thermora HX-24 C gas condensing boiler, 1998.",
                          receipt: "Checked: shows heating nameplate (THERMORA HX-24 C, year 1998, visible)",
                          manufacturer: "THERMORA", model: "HX-24 C")
check("nameplate ok has no year", noYear(plate.title + plate.line), plate)
check("nameplate ok names make and model", plate.line == "THERMORA HX-24 C, saved for the planner.", plate.line)

// 2. Paper service tag: the coordinator's wording (M-0404), not the engine's "showing Baujahr".
let slip = Verdict.photo(status: "retake", category: "heating_nameplate", issues: ["service_paper_not_nameplate"], hazards: [],
                         hint: "Please photograph the permanent heater manufacturer plate (Typenschild) showing Baujahr, not the maintenance card.",
                         receipt: "Retake needed: shows service paper, not the heater nameplate")
check("service tag named", slip.line == "This is a service tag. Photograph the metal plate on the unit.", slip.line)
check("service tag has no year word", noYear(slip.title + slip.line), slip)

// 3. Each flaw the engine catches gets its own plain line, never the generic receipt.
let generic = "Checked: shows meter cabinet (retake, detail not visible)"
let cases: [(String, [String], String)] = [
    ("dark", ["dark"], "Too dark"),
    ("too close", ["too_zoomed_in"], "Too close"),
    ("blur + too close", ["blur", "too_zoomed_in"], "Too close"),
    ("finger + glare + blur", ["blur", "finger_obstruction", "flash_glare"], "Finger in the photo"),
    ("glare", ["flash_glare"], "Glare"),
    ("brochure", ["brochure_or_screen_not_hardware"], "A screen or a printout"),
]
for (name, issues, title) in cases {
    let v = Verdict.photo(status: "retake", category: "meter_cabinet", issues: issues, hazards: [], hint: "", receipt: generic)
    check("flaw \(name) -> \(title)", v.title == title && !v.line.contains("detail not visible"), v)
}
let close = Verdict.photo(status: "retake", category: "meter_cabinet", issues: ["too_zoomed_in"], hazards: [], hint: nil, receipt: generic)
check("too close says what to fit in", close.line == "Step back so the whole meter cabinet is in the photo.", close.line)

// 4. Closed cabinet. Wording changed by Samo after his test on the phone (hub M-0599): a door that opens by hand
//    may be opened, a seal or a screwed cover never. Whatever the wording, the seal rule must be in the line.
let cover = Verdict.photo(status: "specialist_review", category: "meter_cabinet", issues: ["closed_cover"], hazards: ["closed_nar_cover"],
                          hint: "Lower NAR cover is closed and sealed. Specialist review required; do not open.", receipt: generic)
check("closed cabinet: says the inside is not in the photo", cover.title == "It's closed, so the inside isn't in the photo", cover.title)
check("closed cabinet: never break a seal or unscrew a cover", cover.line.contains("Never break a seal or unscrew a cover"), cover.line)

// 5. Off-topic and unknown answers.
let mug = Verdict.photo(status: "cannot_tell", category: "other", issues: [], hazards: [],
                        hint: "Photo does not show a PV or heat-pump site target.", receipt: "Not checked / can't tell")
check("off-topic", mug.title == "Can't tell what this shows", mug)
let none = Verdict.photo(status: nil, category: nil, issues: [], hazards: [], hint: nil, receipt: nil)
check("no answer -> not checked", none.title == "Not checked", none)

// 6. Accepted photo keeps the engine's finding and the next-shot nudge, without years.
let room = Verdict.photo(status: "ok", category: "heating", issues: [], hazards: [],
                         hint: "Boiler room space and gas boiler visible; also capture a close-up of the boiler nameplate.", receipt: "")
check("next-shot nudge kept", room.line.contains("also capture a close-up of the boiler nameplate"), room.line)
let built = Verdict.photo(status: "ok", category: "heating", issues: [], hazards: [],
                          hint: "Gas boiler visible, built 1998. Also photograph the nameplate.", receipt: "")
check("year sentence dropped, rest kept", built.line == "Also photograph the nameplate.", built.line)

// 7. Scrubbing and flag filtering.
check("bracket with year removed", Screen.withoutYears("Checked: shows heating nameplate (THERMORA HX-24 C, year 1998, visible)") == "Checked: shows heating nameplate",
      Screen.withoutYears("Checked: shows heating nameplate (THERMORA HX-24 C, year 1998, visible)") ?? "nil")
check("meter reading kept", Screen.withoutYears("Reading 1.8.0 483127 kWh visible.") == "Reading 1.8.0 483127 kWh visible.")
check("VDE rule number kept", Screen.withoutYears("Full replacement likely required under VDE-AR-N 4100 (electrician to confirm).") != nil)
check("boiler age conflict hidden", !Screen.shows(flagCode: "conflict_boiler_age_nameplate", text: "Boiler age conflict"))
check("heater age discrepancy hidden", !Screen.shows(flagCode: "heater_age_vs_nameplate", text: nil))
check("missing photo flag shown", Screen.shows(flagCode: "missing_photo_842e9534", text: "Missing required photo: 'Roof tile' (PV > PV: Roof planning)."))
check("old cabinet flag shown", Screen.shows(flagCode: "old_meter_cabinet_replacement",
      text: "Outdated meter cabinet (wooden board / screw fuses / legacy Ferraris meter): full replacement likely required under VDE-AR-N 4100 (electrician to confirm)."))

check("listener age flag hidden", !Screen.shows(flagCode: "listener_heater_age_vs_nameplate",
      text: "Homeowner said the heater is ~10 years old; nameplate reads 1998 (~28 years old (THERMORA HX-24 C))"))
check("listener cabinet conflict shown", Screen.shows(flagCode: "listener_meter_cabinet_vs_claim",
      text: "Homeowner described the meter cabinet as modern/adequate; photo shows wooden or Pertinax mounting board"))

// 8. Answers and quotes from the conversation: the heater's age goes, the rest stays (live answer, 29 Nov 02:25).
let building = "Built in 1974, approx. 160 m². Garage roof has grey corrugated sheets likely original from the 1970s. Gas boiler approx. 10 years old (serviced last winter); fuse box redone approx. 5 years ago."
let cleaned = Screen.withoutHeaterAge(building) ?? ""
check("heater age clause dropped from an answer", !cleaned.lowercased().contains("boiler") && !cleaned.contains("10 years"), cleaned)
check("the house's year and the fuse box stay", cleaned.contains("Built in 1974") && cleaned.contains("1970s") && cleaned.contains("fuse box redone approx. 5 years ago"), cleaned)
check("quote with a spelled-out age dropped", Screen.withoutHeaterAge("The boiler is about ten years old.") == nil)
// A quote shown as evidence is never rewritten: the age part is cut and marked (ruling, hub, 02:47).
check("quote: nothing but the age gives no quote", Screen.quoteWithoutHeaterAge("The boiler is about ten years old.") == nil)
check("quote: the age part is cut with an ellipsis, the rest is verbatim",
      Screen.quoteWithoutHeaterAge("The boiler is maybe ten years old, we had it serviced last winter.") == "\u{2026} we had it serviced last winter.",
      Screen.quoteWithoutHeaterAge("The boiler is maybe ten years old, we had it serviced last winter.") ?? "nil")
check("quote: untouched when no heater age is said",
      Screen.quoteWithoutHeaterAge("The fuse box was redone five years ago, the house is from 1974.") == "The fuse box was redone five years ago, the house is from 1974.")
check("text without a heater age is untouched", Screen.withoutHeaterAge("Basement") == "Basement"
      && Screen.withoutHeaterAge("Replace gas boiler with heat pump; planning to buy an electric car next spring.") == "Replace gas boiler with heat pump; planning to buy an electric car next spring.")

// 9. The rule for all engine text: years outside the heating stay, questions for the homeowner go.
let roofFlag = "Possible asbestos: grey corrugated fibre-cement sheets on a garage built in 1974. Do not drill or walk on it; specialist assessment needed."
check("roof flag with the house's year is shown whole", Screen.shows(flagCode: "roof_asbestos_suspected", text: roofFlag) && Screen.onScreen(roofFlag) == roofFlag,
      Screen.onScreen(roofFlag) ?? "nil")
let roofHint = Verdict.photo(status: "specialist_review", category: "roof", issues: [], hazards: ["asbestos_suspected"],
                             hint: "Corrugated fibre-cement roof, likely from the 1970s; possible asbestos.", receipt: "")
check("roof hint keeps its decade", roofHint.line.contains("1970s") && roofHint.line.contains("asbestos"), roofHint.line)
check("a question for the homeowner is dropped",
      Screen.onScreen("Hot water source unclear. Ask the homeowner how hot water is heated today.") == "Hot water source unclear.",
      Screen.onScreen("Hot water source unclear. Ask the homeowner how hot water is heated today.") ?? "nil")
check("a question mark sentence is dropped", Screen.onScreen("Is the boiler in the basement? Photograph the boiler room.") == "Photograph the boiler room.")
check("a flag that is only a question is hidden", !Screen.shows(flagCode: "hot_water_unknown", text: "Ask the customer how hot water is supplied."))
check("'electrician to confirm' is not a question for the homeowner",
      Screen.onScreen("Full replacement likely required under VDE-AR-N 4100 (electrician to confirm).") != nil)

// 10. Every kind of photo the engine names has its own words, under either of the engine's names for it
//     (a photo it has seen before comes back as heating_system, roof_surface, hak_connection_box). Hub M-0634:
//     the outdoor unit spot, and every photo seen before, read "Equipment checked".
func accepted(_ category: String, hint: String = "") -> Verdict {
    Verdict.photo(status: "ok", category: category, issues: [], hazards: [], hint: hint, receipt: "")
}
let kinds = ["meter_cabinet", "meter_180", "hak", "hak_connection_box", "roof", "roof_surface", "roof_tile", "scaffolding",
             "solar_thermal", "heating", "heating_system", "indoor_hp_location", "outdoor_hp_location",
             "wall_penetration_inside", "wall_penetration_outside", "existing_wallbox", "decentralized_dhw"]
let unnamed = kinds.filter { accepted($0).title == "Equipment checked" }
check("no kind of site photo reads 'Equipment checked'", unnamed.isEmpty, unnamed)
check("a photo seen before reads the same as a new one",
      accepted("heating_system").title == accepted("heating").title && accepted("roof_surface").title == accepted("roof").title
          && accepted("hak_connection_box").title == accepted("hak").title,
      [accepted("heating_system").title, accepted("roof_surface").title, accepted("hak_connection_box").title])
check("the outdoor unit spot is named", accepted("outdoor_hp_location").title == "Outdoor unit spot checked", accepted("outdoor_hp_location").title)
for heater in ["heating", "heating_system", "heating_nameplate", "decentralized_dhw"] {
    let seen = Verdict.photo(status: "specialist_review", category: heater, issues: [], hazards: [],
                             hint: "CLAGE unit, 2011 model. Also photograph its label.", receipt: "")
    check("no year on screen for a \(heater) photo", noYear(seen.title + seen.line) && seen.line.contains("label"), seen.line)
    check("no year in a box label on a \(heater) photo", noYear(Screen.onScreen("Unit, 2011 model", category: heater) ?? ""),
          Screen.onScreen("Unit, 2011 model", category: heater) ?? "nil")
}
let cached = try! JSONDecoder().decode(Nudge.self, from: Data(#"{"status":"ok","category":"heating_system"}"#.utf8))
check("the engine's second name is turned into the first when the answer is read", cached.category == "heating", cached.category ?? "nil")

// 11. A visit the engine lost. It keeps visits in memory: after a restart the next call makes the visit anew,
//     empty (hub M-0634: the app then froze on the old state). The sign is an answer that lists none of the
//     photos the engine had accepted. It must never fire on a healthy engine, whatever order answers arrive in.
func meta(_ photos: String) -> VisitMeta {
    try! JSONDecoder().decode(VisitMeta.self, from: Data(#"{"active_photos":["#.utf8) + Data(photos.utf8) + Data("]}".utf8))
}
let a = #"{"photo_id":"ph_a","supersedes_photo_id":null}"#
let bAfterA = #"{"photo_id":"ph_b","supersedes_photo_id":"ph_a"}"#
let c = #"{"photo_id":"ph_c"}"#
check("lost visit: the engine still has the photo, nothing is lost", !meta(a).lost(known: ["ph_a"]))
check("lost visit: one of two photos is enough", !meta(a).lost(known: ["ph_a", "ph_z"]))
check("lost visit: a retake whose answer is still on its way is not a loss", !meta(bAfterA).lost(known: ["ph_a"]))
check("lost visit: an engine with no photos, where the app has one, lost it", meta("").lost(known: ["ph_a"]))
check("lost visit: an engine with only a photo the app never saw lost the rest", meta(c).lost(known: ["ph_a", "ph_b"]))
check("lost visit: a visit without photos has nothing to lose", !meta("").lost(known: []))
let silentMeta = try! JSONDecoder().decode(VisitMeta.self, from: Data("{}".utf8))
check("lost visit: an answer that does not list photos proves nothing", !silentMeta.lost(known: ["ph_a"]))
let oddMeta = try! JSONDecoder().decode(VisitMeta.self, from: Data(#"{"active_photos":"none"}"#.utf8))
check("lost visit: an odd photo list proves nothing", !oddMeta.lost(known: ["ph_a"]))

// 12. A web lookup (samo/ios-ui 31b8113) is shown whole or not at all, and never when it says anything about
//     a heater's age or year: that must not be on screen, and a fact check with its key clause cut out would
//     mislead. The spoken line that would cause such a lookup is not sent for one either.
let plain = "The current Bosch gas condensing range is the Condens 9800i W."
check("lookup: an ordinary answer is shown as it is", Screen.lookup(plain) == plain, Screen.lookup(plain) ?? "nil")
check("lookup: nothing gives nothing", Screen.lookup(nil) == nil && Screen.lookup("  ") == nil)
let lawLine = "Oil boilers older than thirty years have to be replaced by law in Germany"
check("lookup: a spoken line about boilers older than thirty years is not looked up", Screen.lookup(lawLine) == nil, Screen.lookup(lawLine) ?? "nil")
let lawAnswer = "That does not hold in general. The duty to replace covers some oil boilers older than 30 years, with exceptions. Check the source."
check("lookup: an answer about the heater's age is dropped whole, not cut", Screen.lookup(lawAnswer) == nil, Screen.lookup(lawAnswer) ?? "nil")
check("lookup: a heater and a year", Screen.lookup("Gas heaters installed before 1991 must be replaced.") == nil)
check("lookup: the same in German, as one word", Screen.lookup("Eine Ölheizung, die 30 Jahre alt ist, muss ersetzt werden.") == nil)
check("lookup: a question back to the homeowner is dropped whole", Screen.lookup("It depends on the model. Ask the homeowner which one it is.") == nil)
let subsidy = "The subsidy for a heat pump covers up to 70 percent of eligible costs since 2024."
check("lookup: a year that is not a heater's stays", Screen.lookup(subsidy) == subsidy, Screen.lookup(subsidy) ?? "nil")
check("more than one boiler is still a heater", Screen.onScreen("Both boilers are 25 years old. The cellar is dry.") == "The cellar is dry.",
      Screen.onScreen("Both boilers are 25 years old. The cellar is dry.") ?? "nil")

// 13. Removed 29 Nov 06:05 with the rules it checked (Screen.asksLookup, lookupShown, webClaimChecks): Samo, whose
//     feature the lookups are, took them out of the app; lookUp in OnSiteModel.swift is as in 6835b52 again.

print(failures == 0 ? "ALL PASS" : "\(failures) FAILED")
exit(failures == 0 ? 0 : 1)
