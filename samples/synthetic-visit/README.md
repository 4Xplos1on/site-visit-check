# Synthetic sample visit

A fully synthetic site visit that a judge can run without Reonic's data: five drawn photos, a transcript the team wrote, and a voice note made with a computer voice. No Reonic photo, transcript or checklist is in this folder, and no real home or person.

| File | What | How it was made |
|---|---|---|
| `photos/01-meter-cabinet-open.jpg` | Open meter cabinet: wooden board, two meters, six screw-in fuses | Drawn by the team with Pillow |
| `photos/02-boiler-hot-water-tank.jpg` | Wall-hung gas boiler of a fictional brand (type plate without a year) piped to a large hot-water storage tank | same |
| `photos/03-garage-roof-fibre-cement.jpg` | Garage roof of grey corrugated sheets | same |
| `photos/04-meter-cabinet-blurry.jpg` | The cabinet again, blurred and dark (must be retaken) | same |
| `photos/05-outdoor-unit-spot.jpg` | Back wall, lawn, fence about 1 m away | same |
| `transcript.json` | 16 lines between a sales rep (Speaker 1) and a homeowner (Speaker 2), in Reonic's transcript format `{meetingName, segments: [{timeSeconds, speaker, text}]}` | Written by the team |
| `voice-note.txt` | The rep's voice note to the office, as text | Written by the team |
| `voice-note.wav` | The same note spoken (48 kHz, 16-bit, mono, 19 s) | Gradium text to speech through the engine's `POST /api/tts` (Sun 29 Nov 02:33 CET), from `voice-note.txt`; not transcribed back to check it |
| `expected.json` | What a correct run should find: which photo shows what, and 7 flags (2 contradictions, one of them Reonic's own hot-water example, a possible asbestos roof, a retake, a missing photo, 2 overlooked points) | Known by construction |

Every photo carries a yellow "SYNTHETIC TEST IMAGE" label. All cases are constructed; none is taken from a real visit.

## Run it

With the engine running (main README, [Setup](../../README.md#setup)) and Gemini access set: upload the photos on the planner page `/reonic-ui`, or send them to `POST /api/upload-photo` and the transcript to `POST /api/analyze` (request shapes in `reonic/contract.md`). Compare what comes back with `expected.json`. Without Gemini access the engine runs offline and marks each photo as not checked.
