import Foundation

typealias Packet = URLSessionWebSocketTask.Message

protocol Channel: AnyObject {
    func open(receive: @escaping (Packet) -> Void, lost: @escaping (Bool) -> Void)
    func send(_ packet: Packet)
    func close(ending: Bool)
}

struct Server {
    let origin: URL

    init?(_ input: String) {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard var parts = URLComponents(string: text), parts.scheme?.lowercased() == "https",
              let host = parts.host, !host.isEmpty, !host.contains("%"),
              parts.user == nil, parts.password == nil, (1...65535).contains(parts.port ?? 443),
              parts.path.isEmpty || parts.path == "/", parts.query == nil, parts.fragment == nil else { return nil }
        parts.scheme = "https"
        parts.host = host.lowercased()
        if parts.port == 443 { parts.port = nil }
        parts.path = ""
        guard let url = parts.url else { return nil }
        origin = url
    }

    func contains(_ url: URL?) -> Bool {
        guard let url else { return false }
        return url.scheme == "https" && url.user == nil && url.password == nil &&
            url.host?.lowercased() == origin.host && (url.port ?? 443) == (origin.port ?? 443)
    }

    func request(cookies: [HTTPCookie]) -> URLRequest? {
        guard let session = cookies.first(where: {
            $0.name == "session" && $0.isSecure && $0.isHTTPOnly && $0.path == "/" &&
                $0.domain.lowercased() == origin.host && ($0.expiresDate ?? .distantFuture) > Date()
        }), var parts = URLComponents(url: origin, resolvingAgainstBaseURL: false) else { return nil }
        parts.scheme = "wss"
        parts.path = "/chat/call"
        guard let url = parts.url else { return nil }
        var request = URLRequest(url: url, timeoutInterval: 45) // over the 15 s ping: a silent call is not a dead one
        request.allHTTPHeaderFields = HTTPCookie.requestHeaderFields(with: [session])
        request.setValue(origin.absoluteString, forHTTPHeaderField: "Origin")
        return request
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

final class Socket: Channel {
    private let session: URLSession
    private let task: URLSessionWebSocketTask
    private var lost: ((Bool) -> Void)?
    private var inFlight = 0

    init(_ request: URLRequest) {
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.httpShouldSetCookies = false
        config.urlCredentialStorage = nil
        config.urlCache = nil
        session = URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: .main)
        task = session.webSocketTask(with: request)
    }

    func open(receive: @escaping (Packet) -> Void, lost: @escaping (Bool) -> Void) {
        self.lost = lost
        task.resume()
        read(receive)
        heartbeat()
    }

    private func read(_ receive: @escaping (Packet) -> Void) {
        task.receive { [weak self] result in
            guard let self, lost != nil else { return }
            switch result {
            case .failure(let error): failed(error)
            case .success(let packet):
                receive(packet)
                if lost != nil { read(receive) }
            }
        }
    }

    private func heartbeat() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in
            guard let self, lost != nil else { return }
            let timeout = DispatchWorkItem { [weak self] in self?.failed(URLError(.timedOut)) }
            DispatchQueue.main.asyncAfter(deadline: .now() + 8, execute: timeout)
            task.sendPing { [weak self] error in
                timeout.cancel()
                if let error { self?.failed(error) } else { self?.heartbeat() }
            }
        }
    }

    func send(_ packet: Packet) {
        // Drop live input under backpressure rather than accumulating old speech.
        if case .data = packet, inFlight >= 5 { return }
        inFlight += 1
        task.send(packet) { [weak self] error in
            self?.inFlight -= 1
            if let error { self?.failed(error) }
        }
    }

    private func failed(_ error: Error) {
        let status = (task.response as? HTTPURLResponse)?.statusCode ?? 0
        let tls = (-1206 ... -1200).contains((error as NSError).code)
        lost?(tls || (300..<500).contains(status) || Self.finalClose(task.closeCode.rawValue))
    }

    static func finalClose(_ code: Int) -> Bool {
        code >= 4000 || [1000, 1002, 1003, 1007, 1008, 1009].contains(code)
    }

    func close(ending: Bool) {
        lost = nil
        guard ending else { session.invalidateAndCancel(); return }
        task.send(.string("{\"type\":\"end\"}")) { [task] _ in task.cancel(with: .normalClosure, reason: nil) }
        session.finishTasksAndInvalidate()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [task] in task.cancel() }
    }
}
