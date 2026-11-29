# ios: the iPhone app (SwiftUI)

The salesperson's side of the project. The on-site mode (`SiteVisit/OnSite/`) is our feature: camera, the photo check at capture, retake, listening with the homeowner's agreement, the checklist filling itself, "Before you leave", corrections and the agent's short spoken lines. The surrounding screens (`SiteVisit/Screens/`: home, calendar, documentation and others) show static sample data so the on-site mode sits in a familiar installer app. The app holds no keys: every model call goes through the engine or the speech relay (`reonic/`).

## Run it

1. A Mac with Xcode 16 or newer; once per Mac: `sudo xcodebuild -license accept`.
2. Open `ios/SiteVisit.xcodeproj`, pick an iPhone or a simulator (iOS 17 and up), press Run.
3. In the app, More > Engine: set the address of your engine (main README, [Setup](../README.md#setup)). The built-in default is a placeholder, `https://your-engine.example`, so set your own.
4. After adding or removing files: `cd ios && xcodegen generate` (`project.yml` is the source of the project file).
5. Screenshots of every screen on a booted simulator: `./shots.sh <simulator-udid> <output-folder>`.

Portrait, light mode.

## The calls the app makes

Every call carries the visit's token (`X-Visit-Token`); all of them are in `SiteVisit/OnSite/Backend.swift` and `OnSiteModel.swift`. The full list with one line each is in the main README, [API](../README.md#api).

## Checks that run without a Mac

`checks/`: Swift checks of the app's own decoding, on-screen wording and speech path, compiled with the open Swift toolchain (its own README).
