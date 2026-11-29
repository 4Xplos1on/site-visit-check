# Site-visit check: a second pair of eyes for the first visit to a home

**When an installer's salesperson visits a home for a solar or heat pump offer, the app checks each photo while they are still in the room, and before they leave it tells them what is still missing. The office gets every answer with the photo or the words it came from.**

A hackathon prototype of a feature for an installer's site-visit app, built at Big Berlin Hack 3 (28 to 29 Nov 2026, Berlin) for Reonic's track by team Horúce Mačičky. Not made by, affiliated with or connected to Reonic.

- **Video (2 min):** [VIDEO LINK]
- **What to read first:** [What it does](#what-it-does), [What we measured](#what-we-measured) and [Where it fails](#where-it-fails). The technical part starts at [How it is built](#how-it-is-built).

## The problem

The first visit to a home is usually done by a salesperson, not a technician. They take the photos and leave. A planner in the office then designs the system from those photos and finds out too late that a photo is too dark or blurred, or shows the wrong thing: a service sticker instead of the heater's nameplate, a closed cover over the fuses. Then someone calls the customer, guesses, or drives back. Reonic's brief calls an old meter cabinet "one of the most expensive surprises".

## What it does

**For the salesperson, in the house:**

1. **After each photo, a quick answer.** The app sends each photo to the engine as it is taken and shows "checked", "retake" with the reason ("Blurry", "Too dark"), or "for the office" when a person has to judge it (for example a closed cover that only an electrician may open). Nobody picks a checklist slot; the photo is filed for them.
2. **Before leaving, one last check.** "Before you leave" lists what is still missing or doesn't add up, for example the homeowner said "redone recently" but the photo shows an old fuse board, while the salesperson can still fix it.
3. **A voice agent (built, no measured run).** With the homeowner's agreement the app listens. The agent is built to say a short line by itself when something matters, answers questions after "hey agent", and looks up facts said in the house on the web with Tavily. Its spoken lines are wired to Gradium text to speech (streaming).

**For the office:**

4. **Every answer with its evidence.** A link per visit shows each checklist answer with the photo or the quoted words it came from, and any correction made on site.
5. **Searching across visits.** Asking past visits for something small and specific, with the quoted line the answer comes from. This is a prototype on a separate branch of the engine; it is not in this repository's build yet.

## What we measured

Every number comes from a script that makes the same calls as the app; nothing was timed on a phone. The build each number ran on is in brackets (every number ran with Reonic's example checklist, which is not in this repository); details are in [How we know it works](#how-we-know-it-works).

1. **After each photo:**
   - On our own drawn test visit, 25 of 25 photo answers were as expected over 5 visits, and the blurred photo was sent back every time; median 4.13 s from upload to answer (live engine `b698282`). Our drawn fence photo went to the office instead of passing; once, in another check, a photo call timed out after 14.37 s and was shown as not checked.
   - On 9 real phone photos taken by a team member, with the expected answers written by hand before any run: 27 of 27 right over 3 runs, median 3.25 s (`b698282` on a local server). The photographer also worked on the photo check, so the key is human but not independent.
   - On a frozen set of 60 photos, mostly Reonic's AI-generated test photos: 13 of 21 photos with a flaw caught on all 3 runs, no good photo sent back (6 of 72 good photo-runs went to the office); median 3.29 s (test build `1779ab4`, which was tuned against this set). Obstructed, too-close and cropped photos were not caught.
2. **Before leaving:**
   - On our drawn test visit (live engine `b698282`, photos first, then the conversation), the list named the retake, the asbestos roof, both said-against-seen conflicts, the neighbour's bedroom and the missing distance to the neighbours on 5 of 5 visits, in about one second. The planted heat pump plus wallbox load was never listed (0 of 5).
   - On five end-of-visit cases we wrote (engine `b698282`): 5 of 5 test visits flag the missing fact or the said-against-seen conflict with its quote and photo, and clear once fixed, 3 runs each.
3. **The voice agent:** no number; built, no recorded run.
4. **Searching across visits:** no number; a prototype on a separate branch.

**Does the whole pipeline beat one prompt?** Run on engine `b698282` at 11:29 to 11:51, sealed; not scored: no blind count in time.

## Value for installers

**The rep gets a warning while a retake is still possible.** The aim: a photo that would have sent someone back is redone in the house, and the planner reads each answer with its source photo or quote instead of calling the customer.

What a miss costs, in the words of Reonic's team (calls with us, Sat 28 Nov): installers are booked months ahead, so a second visit is "not just half an hour that they're there" but also the drive there and back; a missing measurement for a battery or a heat pump means "you have to go back and measure"; and the worst case, cost-wise, is "going there again".

Reonic's brief names the measures: time saved per visit, fewer second visits, fewer surprises on installation day. **We have measured none of them and claim no minutes saved.** What we measured is the step before: which flawed photos are sent back at capture, and which missing facts are named before leaving (above). The next test would be a staged pilot: planners work matched, unseen visits, alternating raw photos and this checklist, timing each handoff and counting the questions they would still have to ask.

## Where it fails

- **Before leaving, the heat pump plus wallbox load is never listed** (0 of 5 on our drawn visit, live `b698282`), and the narrowest passage and the heater nameplate are listed as missing although the client note and photo 02 give them (items of Reonic's checklist on `b698282`; the bundled checklist has its own).
- **Said against seen, hot water:** with the small-heater photo, when the homeowner spoke before the photo, the last check dropped the conflict (0 of 3 on a local server at b698282, hub M-1009). With the tank photo it held 3 of 3 in both orders on the live engine (M-1013).
- **Some flaws are not caught reliably** (photo bench, `1779ab4`): one of 3 blurred photos missed on every run, too close 0 of 3, obstructed 0 of 3, a cropped cabinet 0 of 1; of photos with only some glare, 4 of 18 runs were flagged.
- **The photo line that adapts to the job** (what the planner still needs for a heat pump against PV) is not claimed as a rate: on new photos it did not hold up in our verifier's check. One case holds: on the old wooden meter board, the wallbox job asks for the main fuse rating, the heat-pump-only job does not (items of Reonic's checklist on `b698282`; the bundled checklist has its own).
- **A photo check can time out:** once in the verifier's runs on `b698282` it took 14 s, and the answer read "Photo saved, check unavailable right now".
- **Photos into the right checklist slot:** 30 of Reonic's 48 sample photos land in the slot our answer key names first, 38 of 48 counting its second choices, and 5 of 5 of our own synthetic photos (one photo per visit, engine `7a88c99`). The answer key was drafted by one of our agents with Gemini and not checked by a person. The misses are mostly roof photos filed as the heat pump's outdoor location and flawed meter cabinet photos left unfiled.
- **Other checklists:** the engine loads a second checklist built from the same blocks (a 22-item conditional sample) and its office page renders, but no run has filled it yet. Offline, on engine `7a88c99` (before this copy's checklist changes; not rerun), the extractor fills 0 of its 12 fields because it targets the item ids of Reonic's example checklist (neutral ids in this copy), and the server holds one checklist for all visits at a time. Making it work for any checklist is not done.
- **Importing email and WhatsApp:** the Gmail and WhatsApp connectors in this repository (`reonic/connectors.py`) have offline tests only here; the team's separate WhatsApp work is not part of this repository.
- **Asking the homeowner by text is a dry run in this engine** (no Vonage key; the live engine's status page reports it as a dry run); nothing is sent.
- **Nothing is timed on a phone.** Every number above comes from a script making the app's calls, run from a laptop or a cloud machine, or from a local server of the engine; there is no recorded end-to-end run on the iPhone.
- **Visits survive a restart** only if the host keeps a visit store on disk; it is set on the live host and not tested there.

## Data and privacy

- **Reonic's data is not in this repository.** Their sample photos, transcripts and checklist files were used only for the hackathon: on our machines and, for our checks, sent to Google's Gemini through our own Vertex AI project. The engine code used the item IDs and some item titles of Reonic's example checklist; in this public copy they are replaced with neutral IDs and our own wording, and no Reonic file is copied in. The engine runs on our bundled synthetic checklist, a 22-item conditional sample (`reonic/holdout/conditional_checklist_sample.json`); Reonic's own checklist is not shipped. Every number was measured on `b698282` with Reonic's checklist.
- **Our own sample:** `samples/synthetic-visit/` holds drawn photos marked as synthetic and a transcript we wrote. Its planted conflict is the brief's hot-water example (a small heater under the sink is said, photo 02 shows a tank); expected answers are in `expected.json`.
- **Listening is off by default.** The engine refuses audio until the homeowner's agreement is recorded; photos alone always work. A real deployment must ask every adult present first.
- **Photos are stored without location data.** The stored flags and corrections carry no salesperson ID.
- **No keys in the repository:** `.env` is ignored; `.env.example` lists names only. Secret scan: gitleaks found no leaks in this repository at commit `1b49464` (Sun 29 Nov 13:14).

## What it is not

- Not a Reonic product, and not connected to Reonic's systems. It reads their checklist format.
- Not a design or quoting tool, and not the final word on hazards: it flags "possible", a person decides. A cabinet door that opens by hand may be opened; it never tells anyone to break a seal, unscrew a cover or open anything locked.
- Not a live video overlay: each photo is checked after the shutter, not on the live camera view. A Live Mode that picks the clearest camera frame about once a second is built, not yet tried on a phone.
- Not a rating of salespeople.

## How it is built

Everything below is for readers who want the engineering: the steps, the measurements in full, the partner technologies, the API and the setup. **The build this text describes:** this copy is engine `b5806ea` = `b698282` plus an export patch (Reonic's checklist IDs and titles replaced, names in dialogs and partner text changed, see [Data and privacy](#data-and-privacy)); every number ran on `b698282`. Speech relay `b698282`, app `f1524af`, partner status read Sun 29 Nov 11:17 on that engine.

### Step by step

Two screens: **the iPhone app** for the salesperson in the house, and **the engine's web planner page** (`/reonic-ui`) for the planner in the office, showing the same visit. Behind the app are two services: **the engine** (photos, checklist, flags, corrections) and **a small speech relay** (speech to text, lookups, the app's spoken voice). What happens at each photo and what happens only at a full check:

1. **At each photo (seconds): the photo check.** The rep takes a photo in the app. It then shows one of: checked, retake (a short line that names the reason, for example "Blurry" or "Too dark"), for the planner (specialist review, for example a closed cover that only an electrician may open), can't tell, or not checked (the engine did not answer; nothing is claimed). Boxes on the photo mark what the check looked at.
2. **A retake replaces the bad photo.** The next photo is sent as its replacement; the old one and everything concluded from it are dropped.
3. **At each photo, and fully at a check: the checklist fills itself.** The app never asks the rep to pick a slot. At each photo the engine files it into a photo slot and updates the flags; the full check ("Before you leave", or after each turn of the conversation; it takes longer than a photo check) re-sorts all photos across the visit and fills answers from the photos and the conversation. Each answer carries a value, a status (filled, unknown, conflict, needs a person, signature for a person only), its evidence (the photo or the transcript quote) and a confidence value. In our script every answer filled from the conversation carried its quote; the confidence value is not measured.
4. **Flags for the planner.** For example: old meter cabinet, replacement likely; possible asbestos roof, specialist to confirm; closed cover, not verified. The red count on the camera screen is the number of open flags. "Before you leave" runs one more full check and lists the open flags (one known exception under [Where it fails](#where-it-fails)). A fact the offer depends on that nobody has recorded yet (for example the hot-water setup or the roof pitch (items of Reonic's checklist on `b698282`; the bundled checklist has its own)) is listed there too, with the checklist item it belongs to, the distance to the neighbours included: 3 of 3 runs on engine `b698282`, laptop script making the app's calls, not timed on a phone. A visit left before any photo reads "nothing captured yet" with its 7 missing lines (2 of 2).
5. **The conversation (built; no recorded end-to-end run on the iPhone).** With the homeowner's agreement the app cuts the microphone into pieces at the pauses and sends each piece to the speech relay, where Gemini writes it down (`ios/SiteVisit/OnSite/Listener.swift`, `reonic/stt_relay.py`). The conversation goes to the engine after each turn, so answers and conflicts between what was said and what a photo shows can fill in. When someone asks or states a fact worth checking, the relay runs one Tavily web search and answers only from the results, with the sources (`assist` in `reonic/stt_relay.py`; one recorded run, see [Partner technologies](#partner-technologies)). The app's short spoken lines are Gradium text to speech, streamed through the relay (`ios/SiteVisit/OnSite/StreamPlayer.swift`; built, no recorded call of that route).
6. **The rep's correction (measured by script, not yet on a phone).** The rep sets an answer in the app ("Edited by you", `OnSiteModel.swift`, `correct`), the planner on the web page; both go to `POST /api/refine`, and every later check keeps the edit as evidence. On engine `b698282` (laptop script making the app's calls, not timed on a phone), the correction cleared its conflict 3 of 3 times in 0.33 to 0.35 s.


### How it works: separate steps, not one prompt

Separate steps, each its own function, instead of one prompt. The model reads; code decides. The names are the functions and routes in the engine (`reonic/`):

```mermaid
flowchart TD
  subgraph P["At each photo: POST /api/upload-photo"]
    P1["Gemini reads one resized photo<br/>fast_nudge_photo_gemini"] --> P2["Rules in code: capture flaw means retake,<br/>closed cover means specialist review"]
    P2 --> P3["Visit state: revision number,<br/>location data stripped"]
  end
  subgraph F["Full check: POST /api/analyze"]
    F1["Each photo against the checklist's slots<br/>_triage_photo_gemini"] --> F3["Slots sorted across the visit<br/>_reconcile_photo_slots"]
    F2["Facts from the conversation, each with its quote<br/>_extract_transcript_gemini_full / _delta"] --> F4
    F3 --> F4["Cross-check in code: resolve_visit<br/>quotes verified, said against seen,<br/>old cabinet and asbestos rules, who sees what"]
    F4 --> F5["Each checklist answer: value, status,<br/>evidence, confidence; flags"]
  end
  S["Speech relay: transcribe (Gemini),<br/>sent on by the app"] --> F2
  R["Correction: POST /api/refine"] --> F4
  P3 --> F1
```

| Step | What it does | Where |
|---|---|---|
| 1. Load the checklist | Reads a checklist built from Reonic's building blocks (blocks, segments, items, show and hide conditions, photo slots, signatures). Tried on Reonic's example checklist and on our bundled synthetic one, on which a clean clone boots; other companies' checklists not tried | `reonic/schema.py`, `reonic/holdout/conditional_checklist_sample.json` |
| 2. Photo check at capture | Two Gemini calls per photo on a resized image, run in parallel: the main read (what it shows, which category, quality issues, hazards, boxes) and a second opinion on the same photo. Then code: when the model reports a capture-fixable issue (dark, blur, glare, too close, finger) the status becomes a retake, whatever the model's own status said; a closed cover becomes specialist review and never "open it"; a brochure, screen or service paper instead of the hardware becomes a retake | `reonic/pipeline.py` (`fast_nudge_photo_gemini`), route `POST /api/upload-photo` |
| 3. Visit state | One record per visit with a revision number, so a late answer never overwrites a newer retake or correction; photos are re-encoded without location data on upload | `reonic/visit_state.py`; `reonic/demo_server.py` (`_strip_exif_gps_bytes`) |
| 4. Full photo triage and slot sorting | Each photo against the checklist's photo slots, then across the visit (a wide cabinet shot against a close-up of one meter) | `reonic/pipeline.py` (`_triage_photo_gemini`, `_reconcile_photo_slots`), route `POST /api/analyze` |
| 5. Facts from the conversation | Claims from the transcript or voice notes, each with its quote; a quote that is not found word for word in one turn of the transcript is dropped as evidence | `reonic/pipeline.py` (`_extract_transcript_gemini`), `reonic/listener/`, `reonic/constraints.py` (`_verify_evidence_refs`) |
| 6. Cross-check in code | Photos against words, the brief's rules of thumb (old meter cabinet, asbestos roof) and access rules (a narrow basement door or low ceiling against a heat pump tank, from measurements said in the conversation), conflicts kept with both sides, signatures left to a person | `reonic/constraints.py` (`resolve_visit`) |
| 7. Who sees what | A fixed table by type of issue marks each flag for the rep (settle it on site) or for the planner. The app does not use the marks yet: its "Still needed" list shows every flag | `reonic/interrupt_policy.json` |
| 8. Correction | Edits from the rep or the planner stored per visit and applied on every re-check | `reonic/demo_server.py` (`/api/refine`) |
| 9. Speech relay | Speech to text with Gemini behind the visit token and the recorded consent, a silence gate so silence never becomes words, one Tavily search for a fact worth checking, Gradium text to speech for the app's voice | `reonic/stt_relay.py` (`transcribe`, `assist`, `_tavily`, `/speak`) |
| 10. The app | Camera, banners, boxes, retake, checklist, before-you-leave, listening, corrections; holds no keys | `ios/SiteVisit/OnSite/` |

**What is measured and what is only built** (each step has a test in our plan; until it passes we say "built"). On engine `b698282`, laptop script making the app's calls, not timed on a phone, on our synthetic visit, uncached, 3 runs per row, every visit reset:

- photo checked on capture: 12 of 12 right, median 3.4 s, slowest 4.5 s; the blurred cabinet sent to retake with the reason named 3 of 3; the sharp retake clears the line and fills the slot;
- talk fills fields with their quote: 3 of 3, 5.3 to 5.4 s from the transcript line being sent to the field (written lines, no audio);
- said against seen: both planted conflicts with the quote and the photo, 3 of 3 with the talk before the photos and 3 of 3 with it after, in the full check; the before-leaving list dropped one when the talk came first ([Where it fails](#where-it-fails)); "18 kW" said against 24 kW on the nameplate, 3 of 3; no false roof conflict (0 of 3);
- correction: 3 of 3 cleared the conflict, 0.33 to 0.35 s;
- "Before you leave": 3 of 3, under 0.2 s, listing the retake, the asbestos roof, the cabinet conflict, the missing photos, the passage and the distance to the neighbours; an empty visit reads "nothing captured yet" (2 of 2);
- the office link: 3 of 3 pages with the quotes and photos;
- the same photo sent twice is kept once (2 of 2).

The team's verifier, who built none of these steps, on the same engine `b698282`, 3 fresh visits per case, laptop script making the app's calls, not timed on a phone:

- the checklist follows the job: 36 of 36 test visits (20 frozen, 16 held out and written by another model family) show no item from the wrong job, 3 runs each. Not every needed item was asked: one held-out visit missed the indoor-unit photo slot (35 of 36 complete);
- before leaving: 5 of 5 test visits flag the missing fact or the said-against-seen conflict with its quote and photo, and clear once fixed, 3 runs each.

34 of these 41 test visits were written by Claude and GPT-family sessions, not by Gemini, and the 16 held-out ones were never shown to the builders.

The team's test records are not in this repository. Photo slots are counted under [Where it fails](#where-it-fails); confidence is not measured.

Confidence is a number from 0 to 1 per answer. Some come from the model, some are fixed per rule in code. It is not calibrated, so the app leads with the evidence, not the number.

**Models:** in the engine, `gemini-4-hydrogen` for photos (`REONIC_VISION_MODEL`) and `gemini-4-neon` for the full conversation check (`REONIC_TRANSCRIPT_MODEL`, both in `reonic/pipeline.py`), and a smaller model for the fast pass after each line (`REONIC_LIVE_LISTENER_MODEL`, `reonic/demo_server.py`); in the speech relay, `gemini-3.5-transcribe-live` and `gemini-4-hydrogen` for speech to text and `gemini-4-hydrogen` for the assistant and what to look up (`reonic/stt_relay.py`); the fast pass is `gemini-3.5-flash-lite`. All through the Google Gen AI SDK on Vertex AI or with an API key. These are the defaults in the code at `b698282`; a host can override them.

### How we know it works

**Checks of each step on the live engine:** the list under [How it works](#how-it-works-separate-steps-not-one-prompt), engine `b698282`, laptop script making the app's calls, not timed on a phone. The team's test records are not in this repository.

**The photo check on a frozen set of 60 photos** (`bench/photo-check-1779ab4.md`): 3 full runs on engine build `1779ab4`, which carries the photo prompts of the build above, on a test server, one call at a time. The engine was tuned against this set, so it is not unseen data.

**Real photos with a human key:** 9 real phone photos taken by a team member, expected verdicts written by hand before any run: 27 of 27 right over 3 runs on engine b698282, median 3.25 s. Limits: 9 photos; the photographer also worked on the photo check, so a human key, not an independent one; run on a local server of `b698282`, not the live host, without visit notes; the tilted, overexposed photo got "can't tell" but tilt or overexposure was never named.

**The 60-photo bench on test build `1779ab4`** (expected answers drafted by one of our agents with a Gemini model, not by an independent person):

| What | Result |
|---|---|
| Flawed photos caught on every one of 3 runs | **13 of 21** (39 of 63 photo-runs) |
| Caught on every run, at least 2 photos | closed cover 3 of 3, wrong or off-topic photo 3 of 3, dark 2 of 2 |
| Not caught | obstructed 0 of 3, too close 0 of 3, cropped cabinet 0 of 1; blur 2 of 3 photos |
| Good photos sent to retake | **0** of 72 photo-runs; 66 accepted, 6 to specialist review (2 photos, every run) |
| Time per photo | median 3.29 s, slowest 7.3 s, 180 calls |

**Against a plain required-photo rule.** If a required photo slot counts as done once any photo is attached, every flawed photo passes. That is true by construction, not a measured run, and we have not measured how planners accept photos today.

**The full checklist against one prompt:** Run on engine `b698282` at 11:29 to 11:51, sealed; not scored: no blind count in time.

**Not measured yet:** how often the old meter cabinet and the asbestos roof flags are right on photos we did not draw (we have seen them fire, but have no rate), and anything with real site photos or a real planner.

**Earlier runs, tuned on:** `reonic/bench_v3_*_5_8.json` and `bench_v31_*` score the checklist on four visits we iterated on; read them as development runs, not a result.

**Partner calls:** `evidence/partners-live.json` is the live engine's own status page on `b698282`, read Sun 29 Nov 11:17 CET.

**Tests on a clean clone** (no Reonic data): Python 28 ran, 1 skipped (the end-to-end flow needs Reonic's full checklist); Node 26 of 26 pass, at commit `1b49464` (Sun 29 Nov 13:14). On an earlier tree (Sun 29 Nov 10:33), a fresh reader on Windows with a new virtual environment and no keys passed every setup step. Commands under [Setup](#setup).

### Partner technologies

| Partner | What it does here | File | State |
|---|---|---|---|
| Google DeepMind (Gemini) | Reads every photo at capture, sorts photos into slots, extracts facts from the conversation | `reonic/pipeline.py` | Live: every photo verdict on engine `b698282` in our script is a Gemini answer. The status page (`evidence/partners-live.json`, 11:17) marks Gemini live from its credentials alone |
| Gradium | The app's spoken voice: short lines streamed as text to speech through the relay, so the key stays on the server. The engine also has Gradium routes for voice notes and text to speech (`/api/voice-note`, `/api/tts`). Speech to text in the app is Gemini, not Gradium | `reonic/stt_relay.py` (`/speak`), `ios/SiteVisit/OnSite/StreamPlayer.swift`; `reonic/partners.py` (`gradium_tts_wav`, `gradium_transcribe_wav`) | Live for voice-note transcription; the app's voice is built, no recorded call. Engine `b698282`: the status page shows a successful Gradium call (voice-note transcription) since the engine's last start (`demonstrated_live`, set only after a successful call, `reonic/partners.py`; `evidence/partners-live.json`, 11:17) |
| Tavily | In the app: when someone states a fact worth checking, the relay runs one web search and answers only from the results, with the sources. In the engine: an equipment datasheet lookup that cites the page | `reonic/stt_relay.py` (`assist`, `_tavily`); `reonic/partners.py` (`fetch_tavily_equipment_spec`) | Live on engine `b698282`: the status page shows a successful Tavily search since the engine's last start (`evidence/partners-live.json`, 11:17). On the app's path, the relay's lookup answered a question about a heater model's dimensions from 3 real sources at 10:14, finding only the depth (relay `8b3ea53`, a script making the app's call) |
| Vonage | Built to text the homeowner a link to upload a missing photo; never sent | `reonic/partners.py` (`vonage_send_retake_sms`), `/api/send-retake-sms` | Dry run only, no key |
| Aikido | Security scan of this repository | none (a scan, not code) | Not run |

Gemini, Gradium and Tavily are the partner technologies used in the code.

**Other tools:** Python 3 with the standard-library HTTP server; `google-genai`; Pillow; SwiftUI (iOS 17 and up, built with Xcode, project generated by XcodeGen from `ios/project.yml`); AVFoundation for the camera and microphone; the Geist typeface (SIL Open Font License, `ios/SiteVisit/Fonts/OFL.txt`); plain HTML and JavaScript for the engine's web pages; Node's test runner for the browser code; gitleaks for the secret scan. Built with AI coding agents. All code was written at the hackathon: the engine's first commit is Sat 28 Nov 16:38, the app's Sat 28 Nov 23:31.

### API

Two services. Every visit route needs the visit's token (`X-Visit-Token`), which the engine returns when a visit starts; the relay checks it against the engine and refuses audio without the homeowner's recorded agreement.

**Engine routes the iPhone app calls** (`reonic/demo_server.py`):

| Route | What it does |
|---|---|
| `GET /api/schema` | The checklist the visit is filled against |
| `POST /api/consent` | Stores whether the homeowner agreed to listening |
| `POST /api/building-context` | Stores the job and client notes for the visit |
| `POST /api/upload-photo` | Checks one photo at capture: verdict, reason, boxes, the slot it fills |
| `POST /api/live-gate` | Live Mode: a fast yes or no on whether a camera frame is worth a full check |
| `POST /api/analyze` | Full check of the visit (`check_stage` `mid_visit` or `departure`, the "Before you leave" list), with the conversation so far |
| `POST /api/refine` | A correction from the rep or the planner; every later check keeps it |
| `GET /api/session?id=<visit>` | The visit as it stands (404 until the visit exists) |
| `GET /handoff/<visit>` | The office page: every answer with its photo or quote |

**Speech relay routes the app calls** (`reonic/stt_relay.py`, all `POST`, under `/stt/`):

| Route | What it does |
|---|---|
| `/stt/transcribe` | One piece of speech (16 kHz WAV) to text with Gemini; silence comes back empty |
| `/stt/assist` | Decides whether a line holds a fact worth checking; if so one Tavily search, answered only from the results |
| `/stt/speak` | The agent's short spoken line, streamed as Gradium text to speech |
| `/stt/settled` | Which open conflicts later speech has settled |
| `/stt/own` | Which of the rep's own checklist lines a photo fulfils |
| `/stt/agent` | The rep's assistant after "hey agent" |
| `/stt/import` | A pasted chat or e-mail thread, read as facts for the visit |
| `/stt/sync` | What the Gmail and WhatsApp connectors would return for this customer (built, offline tests only, never connected to an account) |
| `/stt/suggest` | Further checks proposed from how the visit is going |

**Other engine routes:** `GET /reonic-ui` (planner page), `GET /api/version`, `GET /api/partners` (partner status), `/api/voice-note`, `/api/stt-token` and `/api/tts` (Gradium), `POST /api/equipment-lookup` and `/api/rule-citation` (Tavily), `/api/send-retake-sms` (Vonage, dry run), and development routes for benches, exports and analytics (`/api/bench`, `/api/export-reonic`, `/api/conformance-audit`, `/api/analytics`, `/api/corrections`, `/api/firm-sheet`). Request and response shapes: `reonic/contract.md`.

### Setup

#### Engine

Checked on a fresh clone on Windows with no keys and no Reonic data (Sun 29 Nov 10:33, an earlier tree): it installs, boots and serves the bundled synthetic checklist.

Windows (PowerShell):

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
python -m reonic.demo_server --port 8765
```

On macOS or Linux use `source .venv/bin/activate` and `cp .env.example .env`. If PowerShell blocks the activation script, run `Set-ExecutionPolicy -Scope Process Bypass` first, or use `.venv\Scripts\activate.bat` in cmd. `.env.example` lists names only; fill in your own values.

**Try it offline:** to see it without running anything, watch the video. To run it, open `http://127.0.0.1:8765/reonic-ui` on your own machine (the team's server is not open to the public). Without Gemini access an uploaded photo shows "not checked: offline server"; the checklist and the pages work.

- **Gemini:** set `VERTEX_PROJECT` (or `GOOGLE_CLOUD_PROJECT`) and run `gcloud auth application-default login`, or set `GEMINI_API_KEY`. Without either the engine runs offline and cannot read new photos; its pages say so.
- **Speech relay** (the app's listening, lookups and voice): `python -m reonic.stt_relay --port 8770 --engine-url http://127.0.0.1:8765`. Same Google access; `GRADIUM_API_KEY` for the voice; `TAVILY_API_KEY` optional.
- **Optional:** `GRADIUM_API_KEY`; `TAVILY_API_KEY` (works without); `VONAGE_API_KEY`, `VONAGE_API_SECRET`, `VONAGE_FROM`; the visit-token switch (`.env.example` turns it off for a local run; a shared server must keep it on, so every visit needs its token); `REONIC_DATA_DIR`, `REONIC_IMAGES_DIR` if you have Reonic's hackathon data (not in this repository).
- **Routes:** see [API](#api).
- **Tests:** `python -m unittest reonic/tests/test_public_clone_and_killer_flow.py reonic/tests/test_listener_adapter.py -v` and `node --test reonic/tests/test_overlay.mjs reonic/tests/test_client_qa.mjs`.

#### iPhone app

From the app's own notes (`ios/README.md`); not rerun for this README.

1. A Mac with Xcode 16 or newer; once: `sudo xcodebuild -license accept`.
2. Open `ios/SiteVisit.xcodeproj`, pick an iPhone or a simulator (iOS 17 and up), press Run. After adding files: `cd ios && xcodegen generate`.
3. In the app, More > Engine: the address of your engine (the built-in default is the placeholder `https://your-engine.example`). The app holds no keys.

## License

MIT, see `LICENSE`.
