# Fuse for iOS

On macOS with Xcode 15.2+ and XcodeGen, run from `fuse-mobile/ios`:

```sh
xcodegen generate --spec project.json
open Fuse.xcodeproj
```

Select the Fuse scheme. For a device, set a unique bundle identifier and your
Team under **Fuse → Signing & Capabilities**, leave automatic signing on, and
run on iOS 17.2+. Use Product → Test on an iOS simulator for the fake socket,
audio and timer tests. Generated files are local; regenerating resets signing
changes unless you put them in your local spec.

Enter your Fuse HTTPS origin (optional port, no path), with a certificate
trusted by iOS. Sign in normally. Only the server address persists across
launches. Sign out to change server. The web chat provides the call controls;
there are no speech services or provider keys in the app. WKWebView uses a
nonpersistent store. The native socket uses only the dashboard session cookie.

## Real-device checks

- Deny the first microphone prompt: no recording. Allow it in Settings, start
  a call, and confirm speech and replies with the selected chat and model.
- Test Home and screen lock while talking, listening and playing several
  phrases. Interrupt mid-reply. Verify queued speech stops, and that the
  speaking indicator lasts until playback actually drains.
- Pause during speech: output and the microphone indicator should stop.
  Resume in the same call. Connect and disconnect a Bluetooth headset and
  take a phone call. Resume explicitly after the interruption or route change.
- Briefly drop the network with a new chat already bound, then repeat while
  paused. Confirm the binding and pause survive with no replay. iOS may
  suspend the app while paused; a stale socket can reconnect on foregrounding.
- End by button and by voice. Also test changing chats, leaving the page and
  signing out. Verify capture stops and does not restart. Check that artifact
  frames cannot control calls and navigation cannot load a different server.

Background audio is for an active recording/playback session, not a guarantee
of execution after suspension, web content termination or force-quit.
