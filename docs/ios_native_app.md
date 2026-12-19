# Dourmouse for iPhone (native app)

A SwiftUI app that talks straight to the Dourmouse Mac server over Tailscale, in place of the Home Screen web page
(`ui/iphone.html`). It uses the existing backend as it is: no Python was changed.

Source: `ios/Dourmouse/`. Project definition: `ios/Dourmouse/project.yml` (XcodeGen). The generated
`Dourmouse.xcodeproj` is committed too.

## What is in it

| Screen | What it does | Backend route |
| --- | --- | --- |
| Pair | Mac address plus the 9 digit one-time code (type it, or scan a QR). The token goes into the Keychain, this device only. | `POST /api/phone/pair/finish` |
| Face ID gate | Every time the app opens or returns from the background. Falls back to the iPhone passcode. With no passcode set it stays locked. | none (local, `LocalAuthentication`) |
| Chat | Streams the reply, shows the shared conversation (laptop-typed turns too), voice input with Apple's Speech framework (on device when supported), photo or camera look. | `POST /api/chat`, `GET /api/phone/transcript`, `POST /api/phone/look` |
| Approvals | Approve or deny anything waiting, with "Show all" for the full text. | `POST /api/confirm`, `GET /api/confirm/details` |
| Today | The Today board: needs you, cards, agents. Pull to refresh. | `GET /api/os/today` |
| Device strip | Both, Mac or OnePlus, a hint added in front of what you ask (the same sentence the web page sent). | part of `/api/chat` |
| Stop everything | Big red button on Chat, Approvals and Today. | see limits below |
| Revoke this phone | Asks the Mac to forget the phone and deletes the token. | `POST /api/phone/unpair` |

Trading: there is no trading screen and no order route anywhere in the app. `Routes.swift` lists every call the app can
make, and a test fails if any path contains trade, order, broker, buy, sell and similar words, or is not on the Mac's
phone allow list (`dourmouse/phone/access.py`).

Addresses: the default is the Mac's `https://<mac>.<tailnet>.ts.net` from `tailscale serve`. The plain tailnet IP
(`100.64.0.0/10`, port 8765) over http also works. The app refuses http to anything that is not a Tailscale address.
`Info.plist` has one App Transport Security exception, for `ts.net` and its subdomains; IP numbers are not covered by
App Transport Security at all.

## Honest limits

- **Face ID is local, not the server passkey.** The web page registered a WebAuthn passkey with the Mac. A native app
  would need the Associated Domains capability for that, which a free Apple ID cannot sign. So the app gates itself with
  Face ID and keeps the token in the Keychain (`WhenUnlockedThisDeviceOnly`). The Mac sees no passkey for this phone and
  asks for no unlock. Anyone who can pass Face ID or the passcode on the phone can use it, same as any app.
- **Stop everything** sends the plain request "Stop everything you are doing right now." to the chat, the same as the web
  page. The Mac has no dedicated phone stop route. A real kill switch route would be a small backend addition; not made.
- **Pairing QR:** the app scans QR codes shaped `dourmouse://pair?url=https://mac.tailnet.ts.net&code=123456789` (or a
  link with `?code=`). The Mac does not yet draw such a QR (its `/mobile` QR holds a login URL), so for now type the code.
- **Approvals** shown are the ones raised in this phone's own conversation. Approvals raised in other Mac tabs are not
  visible (the phone allow list has `/api/attention`, the app does not use it yet).
- **Streaming:** the reply streams over the chat response. The shared transcript is polled every 0.7 s while a reply is
  live and every 2 s otherwise.
- **Notifications:** none. Free signing cannot use push (see below), so the app only updates while open.
- Server speech-to-text (`/api/speech`) is not used; Apple's Speech framework does it on the phone.

## What was verified here, and what was not

Checked on the Mac in this session (Command Line Tools only, no Xcode installed):

- The logic package `Packages/DourmouseKit` compiles for macOS 14, and its 40 tests (pairing, token handling, address rules,
  the API client with a stubbed network, chat stream parsing, approval and transcript state, Today decoding, the route
  allow list) pass: 229 checks, 0 failures. They are Swift Testing tests. `swift test` is broken on this Mac (the Command
  Line Tools `swift-package` binary fails to load and its Testing macro plugin does not match its framework), so they were
  run through a scratch wrapper that rewrites `#expect` to plain checks. In Xcode they run as written.
- The SwiftUI app files, except `UIKitBridges.swift`, typecheck against the macOS SDK.
- `xcodegen generate` produced a valid project file (`plutil -lint` passes).

Not checked: any iOS build, the simulator, `UIKitBridges.swift` (camera and QR scanner, iOS only), Face ID, Speech,
a run on the iPhone, and a pairing against the live Mac server. Expect to fix small compile errors on the first Xcode
build. Nothing was signed, installed on the iPhone or run on the OnePlus.

## Steps for you, by hand

1. Install Xcode from the Mac App Store (large download, needs an iOS 17+ SDK). Open it once and accept the license and
   extra components. Then run `sudo xcode-select -s /Applications/Xcode.app` in Terminal.
2. Xcode > Settings > Accounts > add your free Apple ID.
3. In Terminal:
   ```bash
   cd ~/dourmouse-recon/ios/Dourmouse
   brew install xcodegen   # only if you want to regenerate; the project file is already committed
   xcodegen generate
   open Dourmouse.xcodeproj
   ```
4. Select the Dourmouse target > Signing & Capabilities > set Team to your Personal Team. If Xcode says the bundle
   identifier is not available, change `dev.dourmouse.phone` to something unique (also in `project.yml`).
5. Plug the iPhone into the Mac with a cable and tap Trust on the phone.
6. Enable Developer Mode on the iPhone: Settings > Privacy & Security > Developer Mode > on, restart, confirm. The switch
   only shows once Xcode has seen the phone (try a Run first if it is missing).
7. Pick your iPhone as the run destination and press Run (Cmd+R).
8. The first launch is refused as untrusted: Settings > General > VPN & Device Management > your Apple ID > Trust.
9. Make sure the Mac side is ready: Tailscale on both devices, Dourmouse bound for the tailnet (`docs/tailscale.md`),
   and `tailscale serve` for the https name. On the Mac start pairing to get the 9 digit code, then enter the Mac address
   and the code in the app.
10. Re-sign every 7 days: with the phone connected, press Run again in Xcode. The app stops opening when the profile
    expires; your pairing survives a re-sign because the Keychain item stays.

## No Xcode on your Mac: build in the cloud

`.github/workflows/ios-app.yml` builds the app on a GitHub Mac (which has Xcode), runs the DourmouseKit tests there with
`swift test`, and uploads an unsigned `Dourmouse.ipa`. It runs on every push to `iphone-native-app` that touches `ios/`,
or by hand (GitHub > Actions > ios-app > Run workflow).

1. Open the finished run, download the `Dourmouse-unsigned-ipa` artifact, unzip it.
2. Install Sideloadly (sideloadly.io) or AltStore (altstore.io) on the Mac.
3. Plug in the iPhone, tap Trust, turn on Developer Mode (Settings > Privacy & Security).
4. In Sideloadly choose the ipa, type your Apple ID yourself, press Start. Then trust the profile under Settings > General >
   VPN & Device Management.
5. Re-sign every 7 days, same as the Xcode route.

The iOS code had never been compiled when this was added, so the first cloud build may fail on small errors; read the
`build-log` artifact. macOS runner minutes cost about 10 times the Linux rate against the GitHub allowance.

## Free signing, checked against current sources

- Profiles from a free Personal Team last 7 days (Apple Developer forums, DTS). Confirmed.
- Push notifications and other advanced capabilities need the paid membership (Apple's membership comparison page).
  Confirmed; this includes Associated Domains, the reason for the Face ID limit above.
- At most 10 App IDs can be registered per 7 days with a free account (same comparison page). Confirmed.
- "Only 3 apps at once on a free Apple ID" is repeated by AltStore and Sideloadly. I found no Apple page stating it, so
  treat it as widely reported, not Apple documented. One app (this one) is well inside it either way.
- Wi-Fi re-signing: Xcode can install over the network once the phone has been paired by cable and "Connect via network" is
  ticked for it (Window > Devices and Simulators). I found no Apple page saying it works or fails for free accounts, so
  try it. AltStore (altstore.io) is the usual alternative: it re-signs from the Mac in the background over Wi-Fi.
  It is a separate third party tool and not set up here.
- A paid Apple Developer Program account (99 USD a year) gives a year of validity and removes these limits.

Sources: developer.apple.com/support/compare-memberships, the Apple developer forums thread on free profile lifetime,
Apple's "Enabling Developer Mode on a device" article, and the AltStore FAQ (faq.altstore.io).
