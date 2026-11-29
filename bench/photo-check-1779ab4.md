# Photo bench on engine build 1779ab4 (Sun 29 Nov 10:36 to 10:46)

Engine commit `1779ab4`, run by the team's verifier on a test server of that commit, not the live host. The frozen bench (60 photos fixed by checksum, with the expected answer per photo set before any run), one photo per fresh session, one call at a time, a fresh nonce per call so no cache answers, **3 full runs** (180 calls). Group counts only; the photos are Reonic's and stay private.

**Rule for "safe to film":** every photo of that flaw caught on every run, at least 3 runs, at least 2 different photos.

## Flaws that must be caught (21 photos)

| Flaw | Photos | Caught of photo-runs | Photos caught every run | "Can't tell" | Median s | Safe to film |
|---|---|---|---|---|---|---|
| Closed cover | 3 | 9 of 9 | 3 of 3 | 0 | 3.9 | **yes** |
| Wrong object or off-topic | 3 | 9 of 9 | 3 of 3 | 3 (counted as caught) | 3.0 | **yes** |
| Dark | 2 | 6 of 6 | 2 of 2 | 0 | 3.4 | **yes** |
| Blur | 3 | 6 of 9 | 2 of 3 | 0 | 3.4 | no (one photo missed every run) |
| Glare | 1 | 3 of 3 | 1 of 1 | 0 | 3.0 | no (one photo only) |
| Paper tag instead of nameplate | 1 | 3 of 3 | 1 of 1 | 0 | 3.4 | no (one photo only) |
| Drawn photo with a flaw | 1 | 3 of 3 | 1 of 1 | 0 | 2.5 | no (one photo only) |
| Obstructed | 3 | 0 of 9 | 0 of 3 | 0 | 3.5 | no |
| Too close | 3 | 0 of 9 | 0 of 3 | 0 | 3.2 | no |
| Cropped cabinet | 1 | 0 of 3 | 0 of 1 | 0 | 3.0 | no |
| **All flaws** | **21** | **39 of 63** | **13 of 21** | 3 | | |

## Good photos (must be accepted, 24 photos)

| Group | Photos | Accepted of photo-runs | False retake | "Can't tell" | Sent to review | Median s |
|---|---|---|---|---|---|---|
| Good (Reonic) | 20 | 57 of 60 | 0 | 0 | 3 (one photo, every run) | 3.5 |
| Good (drawn) | 4 | 9 of 12 | 0 | 0 | 3 (one photo, every run) | 3.0 |

## Minor flaws (flagging optional, 15 photos)

Flagged 10 of 45 photo-runs: label unreadable 6 of 9 (3 as "can't tell"), glare 4 of 18, blur, dark, obstructed, too close 0.

## Speed

Median 3.29 s per photo over 180 calls, max 7.3 s (laptop to a test server over a private network, one call at a time).

## What may be said

- Safe on film: a closed cabinet cover, a wrong or off-topic photo, a dark photo. The closed-cover line tells the rep to open a door only if it opens by hand and never to break a seal or unscrew a cover.
- A number for the README: on this build, 13 of 21 flaw photos caught on every one of 3 runs, 0 false retakes on 24 good photos (6 of 72 good photo-runs went to review). Not to be said: anything about obstructed, too-close or cropped photos (0 caught).
- Not measured here: the live host after a deploy of this commit; rerun the bench on it before citing it as live.

## Where the photos and labels come from

48 of the 60 photos are Reonic's AI-generated hackathon samples and are not in this repository; the rest are our own drawn and edited images. The expected answers were drafted by one of our agents with a Gemini model (the engine's family), not by an independent person. The bench runner and the per-photo rows stay in the team's private repository.
