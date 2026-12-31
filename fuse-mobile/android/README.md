# Fuse for Android

Android 12+ with current Android System WebView. Open this directory as the
Gradle project in Android Studio or use JDK 17, Gradle 8.10.2 and Android SDK
35 (`ANDROID_HOME` set) here:

```sh
gradle testDebugUnitTest assembleDebug
adb install -r build/outputs/apk/debug/*-debug.apk
```

Unit tests use fake media and transport. For distribution use Android Studio's
**Build → Generate Signed Bundle / APK**, select this application and `release`.
Keep the signing keystore and passwords outside the checkout; retain the same
key for updates. No wrapper JAR, key or installer is included.

Enter the trusted HTTPS Fuse origin (including nondefault port). Sign in via
the existing dashboard. The certificate must be trusted by Android. To
change servers, sign out, then press Back at the root of WebView history.
Only the selected main `/chat` page can request calls. The service reads the
session cookie natively for the same-origin `/chat/call` upgrade. No external
speech service, on-disk voice queue or caption log. The page itself may use the
microphone only for dictation, on the selected origin.

## Real-device checks

- Reject HTTP, bad TLS and credential URLs. A subframe or another origin
  must not start or control a call. Deny microphone access, then grant it
  and notifications in Settings and retry.
- Start from an existing chat and a blank project chat. Confirm the selected
  model, private discussion, and only explicit handoffs reaching the agent.
  Speak over a multi-phrase reply: playback stops, with no stale phrases.
- Minimize, lock, speak and listen. Pause from the notification; verify mic
  indicator and speech stop. Resume there, return to the same chat and end.
- With a Bluetooth headset, check input and output, then disconnect it or
  take another call. Verify pause and explicit resume after regaining focus.
- Switch networks while talking and while paused. Verify the same call and
  bound thread, no replay, bounded retries, and no retries after revocation.
- Hang up by voice and from the UI. Also try logout, full navigation, renderer
  loss and task removal. Verify no lingering microphone, notification or audio.
