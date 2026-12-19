#!/bin/bash
# One command: build Dourmouse and install it on a plugged-in iPhone, signed with a free Apple ID.
#   ios/Dourmouse/install_on_iphone.sh            build, install, launch
#   ios/Dourmouse/install_on_iphone.sh --sim      build and run in the iOS Simulator instead (no Apple ID needed)
# Env: TEAM_ID=XXXXXXXXXX  BUNDLE_ID=dev.you.dourmouse  DEVICE=<udid or name>
# Needs: Xcode (opened once), your Apple ID added in Xcode > Settings > Accounts, iPhone plugged in, unlocked,
# trusted, Developer Mode on. Free profiles last 7 days: run this again to re-sign. No passwords are read or stored.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nSTOP: %s\n' "$*" >&2; exit 1; }

MODE=device; [ "${1:-}" = "--sim" ] && MODE=sim
BUNDLE_ID="${BUNDLE_ID:-dev.dourmouse.phone}"
BUILD=build

say "Check Xcode"
xcodebuild -version >/dev/null 2>&1 || die "Xcode is not the active developer folder. Install Xcode, open it once, then run: sudo xcode-select -s /Applications/Xcode.app"
xcodebuild -checkFirstLaunchStatus >/dev/null 2>&1 || die "Xcode first launch not finished. Run once: sudo xcodebuild -runFirstLaunch   (and: sudo xcodebuild -license accept)"
command -v xcodegen >/dev/null || brew install xcodegen
xcodegen generate --quiet

if [ "$MODE" = sim ]; then
  say "Build for the iOS Simulator"
  SIM="${DEVICE:-$(xcrun simctl list devices available | grep -E 'iPhone' | grep -v unavailable | head -1 | sed -E 's/.*\(([0-9A-F-]{36})\).*/\1/')}"
  [ -n "$SIM" ] || die "No iPhone simulator found. Xcode > Settings > Components > install an iOS runtime."
  xcrun simctl boot "$SIM" 2>/dev/null || true
  open -a Simulator
  xcodebuild -project Dourmouse.xcodeproj -scheme Dourmouse -configuration Debug \
    -destination "id=$SIM" -derivedDataPath "$BUILD" CODE_SIGNING_ALLOWED=NO build | tail -5
  APP="$BUILD/Build/Products/Debug-iphonesimulator/Dourmouse.app"
  xcrun simctl install "$SIM" "$APP"
  xcrun simctl launch "$SIM" "$BUNDLE_ID"
  say "Running in the simulator"; exit 0
fi

say "Find your Apple ID team"
if [ -z "${TEAM_ID:-}" ]; then
  TEAM_ID="$(defaults export com.apple.dt.Xcode - 2>/dev/null | python3 -c '
import plistlib, sys
try:
    d = plistlib.loads(sys.stdin.buffer.read())
except Exception:
    sys.exit()
teams = d.get("IDEProvisioningTeamByIdentifier") or {}
found = []
for _, v in teams.items():
    for t in (v if isinstance(v, list) else [v]):
        if isinstance(t, dict) and t.get("teamID"):
            found.append((0 if t.get("isFreeProvisioningTeam") else 1, t["teamID"]))
found.sort()
print(found[0][1] if found else "")
')"
fi
[ -n "$TEAM_ID" ] || die "No Apple ID team found. In Xcode: Settings > Accounts > + > Apple ID, sign in, then run this again. Or pass TEAM_ID=XXXXXXXXXX."
echo "team $TEAM_ID"

say "Find the iPhone"
JSON="$(mktemp -t devs).json"
xcrun devicectl list devices --json-output "$JSON" >/dev/null 2>&1 || true
read -r UDID NAME STATE < <(python3 - "$JSON" "${DEVICE:-}" <<'PY'
import json, sys
want = sys.argv[2]
try:
    devs = json.load(open(sys.argv[1]))["result"]["devices"]
except Exception:
    devs = []
for d in devs:
    hw = d.get("hardwareProperties", {})
    if hw.get("platform") != "iOS":
        continue
    cp = d.get("connectionProperties", {})
    name = d.get("deviceProperties", {}).get("name", "iPhone").replace(" ", "_")
    ident = d.get("identifier", "")
    if want and want not in (ident, hw.get("udid"), name.replace("_", " ")):
        continue
    state = cp.get("tunnelState", "unknown")
    print(hw.get("udid", ident), name, state)
    break
PY
) || true
rm -f "$JSON"
[ -n "${UDID:-}" ] || die "No iPhone found. Plug it in with a cable, unlock it, tap Trust, turn on Developer Mode (Settings > Privacy & Security), then run again."
echo "iPhone $NAME ($UDID) $STATE"

say "Build and sign (Apple may ask Xcode to create a certificate; allow it if a dialog appears)"
xcodebuild -project Dourmouse.xcodeproj -scheme Dourmouse -configuration Debug \
  -destination "id=$UDID" -derivedDataPath "$BUILD" -allowProvisioningUpdates \
  DEVELOPMENT_TEAM="$TEAM_ID" PRODUCT_BUNDLE_IDENTIFIER="$BUNDLE_ID" CODE_SIGN_STYLE=Automatic build | tail -8
APP="$BUILD/Build/Products/Debug-iphoneos/Dourmouse.app"
[ -d "$APP" ] || die "Build did not produce $APP. If the error says the bundle id is taken, run again with BUNDLE_ID=dev.yourname.dourmouse"

say "Install"
xcrun devicectl device install app --device "$UDID" "$APP"

say "Launch"
if ! xcrun devicectl device process launch --device "$UDID" "$BUNDLE_ID" 2>&1 | tail -3; then :; fi

cat <<MSG

Installed. If it will not open ("Untrusted Developer"): iPhone > Settings > General > VPN & Device Management >
your Apple ID > Trust. Then open Dourmouse. The profile lasts 7 days; run this script again to renew it.
MSG
