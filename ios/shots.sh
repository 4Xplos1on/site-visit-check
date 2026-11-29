#!/bin/bash
# Build, install and screenshot every screen on a booted simulator.
# Usage: ./shots.sh <simulator-udid> <output-folder>
set -e
D="$1"; OUT="$2"; mkdir -p "$OUT"
cd "$(dirname "$0")"
xcodebuild -project SiteVisit.xcodeproj -scheme SiteVisit -destination "platform=iOS Simulator,id=$D" -derivedDataPath build -quiet build 2>&1 | grep -E "error|BUILD FAILED" && exit 1
xcrun simctl install "$D" build/Build/Products/Debug-iphonesimulator/SiteVisit.app
shot() { # name, launch args...
  local name="$1"; shift
  xcrun simctl terminate "$D" com.horucemacicky.sitevisit >/dev/null 2>&1 || true
  xcrun simctl launch "$D" com.horucemacicky.sitevisit "$@" >/dev/null
  python3 -c "import time; time.sleep(2.5)"
  xcrun simctl io "$D" screenshot "$OUT/$name.png" >/dev/null 2>&1
}
shot 01-home
shot 02-home-menu -menu YES
shot 03-calendar -tab calendar
shot 04-tasks -tab tasks
shot 05-projects -tab projects
shot 06-project -screen project
shot 07-documentation -screen documentation
shot 08-note -screen documentation -sheet note
shot 09-photo -screen documentation -sheet photo
shot 10-checklist -screen checklist
shot 11-meeting -screen meeting
shot 12-workbook -screen workbook
shot 13-more -tab more
# On-site mode talks to the live engine. Pass a photo as the third argument to send it through the real path:
#   ./shots.sh <udid> <out> /path/to/photo.jpg
if [ -n "$3" ]; then
  shot 20-onsite -onsite 1 -testPhoto "$3"; python3 -c "import time; time.sleep(14)"; xcrun simctl io "$D" screenshot "$OUT/20-onsite.png" >/dev/null 2>&1
  shot 21-checklist -onsite 1 -testPhoto "$3" -onsiteSheet checklist; python3 -c "import time; time.sleep(14)"; xcrun simctl io "$D" screenshot "$OUT/21-checklist.png" >/dev/null 2>&1
  shot 22-photos -onsite 1 -testPhoto "$3" -onsiteSheet vault; python3 -c "import time; time.sleep(12)"; xcrun simctl io "$D" screenshot "$OUT/22-photos.png" >/dev/null 2>&1
fi
shot 23-context -screen context
xcrun simctl terminate "$D" com.horucemacicky.sitevisit >/dev/null 2>&1 || true
xcrun simctl launch "$D" com.horucemacicky.sitevisit >/dev/null
echo "done: $OUT"
