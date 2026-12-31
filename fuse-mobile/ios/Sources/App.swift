import SwiftUI
import WebKit
import AVFAudio

@main
struct FuseApp: App {
    @AppStorage("server") private var origin = ""
    @State private var input = ""
    @State private var error = ""
    @State private var showChange = true

    var body: some Scene {
        WindowGroup {
            if let server = Server(origin) {
                VStack(spacing: 0) {
                    if showChange {
                        Button("Change server") { input = origin; origin = "" }.padding(8)
                    }
                    Dashboard(server: server, showChange: $showChange) {
                        input = origin
                        origin = ""
                        error = "Cannot open Fuse. Check your server address, network and certificate."
                    }
                }
            } else {
                VStack(alignment: .leading, spacing: 16) {
                    Text("Fuse server").font(.title.bold())
                    TextField("https://your-server", text: $input)
                        .keyboardType(.URL).textInputAutocapitalization(.never)
                        .autocorrectionDisabled().textFieldStyle(.roundedBorder)
                    if !error.isEmpty { Text(error).foregroundStyle(.red) }
                    Button("Connect") {
                        guard let server = Server(input) else {
                            error = "Enter an HTTPS origin without credentials or a path."; return
                        }
                        error = ""
                        showChange = true
                        origin = server.origin.absoluteString
                    }.buttonStyle(.borderedProminent)
                }.padding()
            }
        }
    }
}

struct Dashboard: UIViewRepresentable {
    let server: Server
    @Binding var showChange: Bool
    let loadFailed: () -> Void

    func makeCoordinator() -> Bridge { Bridge(self) }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        let bridge = context.coordinator
        let controller = config.userContentController
        controller.add(bridge, contentWorld: Bridge.world, name: "fuseVoice")
        // The real handler lives in an isolated world. Only the top-level chat gets a relay.
        controller.addUserScript(WKUserScript(source: """
            if (location.pathname === '/chat') {
              window.addEventListener('fuse-native-request', e => {
                if (typeof e.detail === 'string' && e.detail.length < 65536)
                  window.webkit.messageHandlers.fuseVoice.postMessage(JSON.parse(e.detail));
              });
            }
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true, in: Bridge.world))
        controller.addUserScript(WKUserScript(source: """
            if (location.pathname === '/chat') {
              const voice = {postMessage(message) {
                window.dispatchEvent(new CustomEvent('fuse-native-request', {detail: JSON.stringify(message)}));
              }};
              Object.defineProperty(window, 'webkit', {value: {messageHandlers: {fuseVoice: voice}}});
            }
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        let web = WKWebView(frame: .zero, configuration: config)
        bridge.web = web
        web.navigationDelegate = bridge
        web.uiDelegate = bridge
        config.websiteDataStore.httpCookieStore.add(bridge)
        web.load(URLRequest(url: server.origin.appendingPathComponent("chat")))
        return web
    }

    func updateUIView(_ web: WKWebView, context: Context) {}

    static func dismantleUIView(_ web: WKWebView, coordinator: Bridge) {
        coordinator.stop()
        web.configuration.websiteDataStore.httpCookieStore.remove(coordinator)
        web.configuration.userContentController.removeScriptMessageHandler(forName: "fuseVoice", contentWorld: Bridge.world)
        web.stopLoading()
    }
}

final class Bridge: NSObject, WKNavigationDelegate, WKScriptMessageHandler, WKUIDelegate, WKHTTPCookieStoreObserver {
    static let world = WKContentWorld.world(name: "FuseVoice")
    weak var web: WKWebView?
    private let dashboard: Dashboard
    private var server: Server { dashboard.server }
    private var call: Call?
    private var pending: Message?
    private var document = UUID()
    private var trusted = false
    private var observation: NSKeyValueObservation?

    init(_ dashboard: Dashboard) { self.dashboard = dashboard }

    func stop() {
        observation = nil
        trusted = false
        document = UUID()
        pending = nil
        call?.command("end")
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let frame = action.targetFrame else { decisionHandler(.cancel); return }
        if frame.isMainFrame && !server.contains(action.request.url) { decisionHandler(.cancel); return }
        if frame.isMainFrame && action.request.url?.path == "/logout" { stop() }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        decisionHandler(!response.isForMainFrame || server.contains(response.response.url) ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) { stop() }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        trusted = server.contains(webView.url) && webView.url?.path == "/chat"
        dashboard.showChange = !trusted
        guard trusted else { return }
        observation = webView.observe(\.url) { [weak self] web, _ in
            guard let self, let url = web.url else { return }
            guard server.contains(url), url.path == "/chat" else { stop(); return }
            let thread = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "t" }?.value
            if let call, call.thread != thread { call.command("end") }
            if let pending, pending["thread_id"] as? String != thread { cancelStart() }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        stop()
        dashboard.loadFailed()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { stop(); webView.reload() }

    private func allows(_ frame: WKFrameInfo) -> Bool {
        let origin = frame.securityOrigin
        return trusted && frame.isMainFrame && server.contains(web?.url) && web?.url?.path == "/chat" &&
            origin.protocol == "https" && origin.host.lowercased() == server.origin.host &&
            (origin.port == 0 ? 443 : origin.port) == (server.origin.port ?? 443)
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(allows(frame) && type == .microphone ? .prompt : .deny)
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.webView === web, allows(message.frameInfo), let body = message.body as? Message,
              let type = body["type"] as? String else { return }
        if type == "start" {
            guard call == nil, pending == nil, UIApplication.shared.applicationState == .active else { return }
            pending = body
            requestMicrophone()
        } else if pending != nil {
            if type == "end" { cancelStart() }
            if type == "pause" || type == "resume" { pending?["paused"] = type == "pause" }
            if type == "bind", let id = body["thread_id"] as? String { pending?["thread_id"] = id }
        } else if type == "bind" {
            if let id = body["thread_id"] as? String { call?.bind(id) }
        } else { call?.command(type) }
    }

    private func cancelStart(_ error: String? = nil) {
        pending = nil
        document = UUID()
        if let error { emit(["type": "error", "text": error]) }
        emit(["type": "ended"])
    }

    private func requestMicrophone() {
        let id = document
        AVAudioApplication.requestRecordPermission { [weak self] allowed in
            DispatchQueue.main.async { [weak self] in
                guard let self, document == id else { return }
                guard allowed else { cancelStart("Allow microphone access for Fuse in Settings."); return }
                web?.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] cookies in
                    guard let self, document == id, let start = pending else { return }
                    guard let request = server.request(cookies: cookies) else { cancelStart("Sign in to Fuse."); return }
                    pending = nil
                    call = Call(start: start, audio: Audio(), connect: { Socket(request) }) { [weak self] message in
                        self?.emit(message)
                    }
                    call?.begin()
                }
            }
        }
    }

    func cookiesDidChange(in cookieStore: WKHTTPCookieStore) {
        guard call != nil else { return }
        cookieStore.getAllCookies { [weak self, document] cookies in
            guard let self, document == self.document else { return }
            if server.request(cookies: cookies) == nil { call?.command("end") }
        }
    }

    private func emit(_ message: Message) {
        if message["type"] as? String == "ended" { call = nil }
        // The meter is only worth waking the page for while it can be seen.
        if message["type"] as? String == "level", UIApplication.shared.applicationState != .active { return }
        guard trusted, server.contains(web?.url), web?.url?.path == "/chat" else { return }
        web?.callAsyncJavaScript("""
            if (location.origin === origin && location.pathname === '/chat')
              window.dispatchEvent(new CustomEvent('fuse-voice', {detail: message}));
            """, arguments: ["origin": server.origin.absoluteString, "message": message],
            in: nil, in: .page, completionHandler: nil)
    }
}
