import XCTest

private final class FakeChannel: Channel {
    var receive: ((Packet) -> Void)?
    var lost: ((Bool) -> Void)?
    var sent: [Message] = []
    var frames: [Data] = []
    var closed: Bool?

    func open(receive: @escaping (Packet) -> Void, lost: @escaping (Bool) -> Void) {
        self.receive = receive
        self.lost = lost
    }

    func send(_ packet: Packet) {
        switch packet {
        case .string(let text): sent.append(try! JSONSerialization.jsonObject(with: Data(text.utf8)) as! Message)
        case .data(let data): frames.append(data)
        @unknown default: XCTFail()
        }
    }

    func close(ending: Bool) { closed = ending }

    func phrase(_ id: Int) {
        receive?(.string("{\"type\":\"audio\",\"id\":\(id)}"))
        receive?(.data(Data([UInt8(id)])))
    }
}

private final class FakeAudio: CallAudio {
    var interrupted: (() -> Void)?
    var frame: ((Data) -> Void)?
    var finished: ((Bool) -> Void)?
    var played: [Data] = []

    func record(_ frame: @escaping (Data) -> Void) { self.frame = frame }
    func play(_ data: Data, finished: @escaping (Bool) -> Void) {
        played.append(data)
        self.finished = finished
    }
    func flush() { finished = nil }
    func stop() { frame = nil }
}

final class CallTests: XCTestCase {
    private let sound = FakeAudio()
    private var channels: [FakeChannel] = []
    private var events: [Message] = []
    private var retries: [() -> Void] = []
    private var stable: (() -> Void)?
    private var socket: FakeChannel { channels.last! }
    private lazy var call = Call(start: ["thread_id": NSNull(), "model": "selected", "call_id": "ignored"],
                                  audio: sound, connect: { [unowned self] in
        channels.append(FakeChannel())
        return socket
    }, later: { [unowned self] delay, work in
        if delay < 15 { retries.append(work) } else { stable = work }
    }, emit: { [unowned self] in events.append($0) })

    override func setUp() {
        super.setUp()
        call.begin()
        socket.receive?(.string(#"{"type":"ready"}"#))
    }

    func testQueueAcknowledgesOnlyAfterActualPlayback() {
        socket.phrase(1)
        socket.phrase(2)
        socket.receive?(.string(#"{"type":"state","state":"listening"}"#))
        XCTAssertEqual(events.last?["state"] as? String, "speaking")
        XCTAssertEqual(sound.played, [Data([1])])
        XCTAssertEqual(socket.sent.count, 1)
        sound.finished?(true)
        XCTAssertEqual(socket.sent.last?["type"] as? String, "heard")
        XCTAssertEqual(socket.sent.last?["id"] as? Int, 1)
        XCTAssertEqual(sound.played, [Data([1]), Data([2])])
        sound.finished?(true)
        XCTAssertEqual(socket.sent.last?["id"] as? Int, 2)
        XCTAssertEqual(events.last?["state"] as? String, "listening")
    }

    func testMicrophoneLevelStopsWhileSpeaking() {
        let half = Data([0, 64, 0, 192]) // 16384, -16384
        sound.frame?(half)
        XCTAssertEqual(events.last?["value"] as? Double, 0.5)
        socket.phrase(1)
        sound.frame?(half)
        XCTAssertEqual(events.last?["state"] as? String, "speaking")
    }

    func testInterruptDropsQueueAndLateCompletion() {
        socket.phrase(1)
        socket.phrase(2)
        let old = sound.finished
        socket.receive?(.string(#"{"type":"interrupt"}"#))
        XCTAssertNil(sound.finished)
        old?(true)
        XCTAssertEqual(sound.played.count, 1)
        XCTAssertEqual(socket.sent.count, 1)
    }

    func testServerPauseStopsInputAndPlayback() {
        socket.phrase(1)
        socket.receive?(.string(#"{"type":"state","state":"paused"}"#))
        XCTAssertNil(sound.frame)
        XCTAssertNil(sound.finished)
        XCTAssertEqual(events.last?["state"] as? String, "paused")
    }

    func testPauseAndInterruptionDisableCaptureWithoutClosing() {
        socket.phrase(1)
        let old = sound.frame
        sound.interrupted?()
        XCTAssertNil(sound.finished)
        XCTAssertNil(sound.frame)
        XCTAssertNil(socket.closed)
        XCTAssertEqual(socket.sent.last?["type"] as? String, "pause")
        call.command("resume")
        old?(Data([1]))
        sound.frame?(Data([2]))
        XCTAssertEqual(socket.frames, [Data([2])])
        call.command("end")
        XCTAssertEqual(socket.closed, true)
        XCTAssertNil(sound.frame)
    }

    func testReconnectKeepsBindingAndPauseButNeverReplaysFrames() throws {
        let id = try XCTUnwrap(socket.sent[0]["call_id"] as? String)
        XCTAssertNotNil(UUID(uuidString: id))
        socket.receive?(.string(#"{"type":"bound","thread_id":"public"}"#))
        sound.frame?(Data([1]))
        socket.lost?(false)
        sound.frame?(Data([2]))
        call.command("pause")
        retries.removeFirst()()
        XCTAssertEqual(socket.sent[0]["model"] as? String, "selected")
        XCTAssertEqual(socket.sent[0]["thread_id"] as? String, "public")
        XCTAssertEqual(socket.sent[0]["call_id"] as? String, id)
        XCTAssertEqual(socket.sent[0]["paused"] as? Bool, true)
        socket.receive?(.string(#"{"type":"ready"}"#))
        XCTAssertNil(sound.frame)
        XCTAssertTrue(socket.frames.isEmpty)
        XCTAssertEqual(events.last?["state"] as? String, "paused")
    }

    func testServerHangupAndLateFailureNeverReconnect() {
        socket.phrase(1)
        socket.receive?(.string(#"{"type":"ended"}"#))
        socket.lost?(false)
        XCTAssertNil(sound.frame)
        XCTAssertNil(sound.finished)
        XCTAssertEqual(socket.closed, false)
        XCTAssertEqual(events.last?["type"] as? String, "ended")
        XCTAssertTrue(retries.isEmpty)
    }

    func testFatalErrorAndCloseCodes() {
        socket.receive?(.string(#"{"type":"error","text":"unavailable"}"#))
        socket.lost?(false)
        XCTAssertEqual(events.dropLast().last?["text"] as? String, "unavailable")
        XCTAssertTrue(retries.isEmpty)
        for code in [4401, 4403, 4400, 4404, 4409, 4429] { XCTAssertTrue(Socket.finalClose(code)) }
        for code in [1012, 1006, 1001, 1011] { XCTAssertFalse(Socket.finalClose(code)) }
    }

    func testBoundedRetries() {
        for _ in 0..<7 {
            socket.lost?(false)
            retries.removeFirst()()
        }
        socket.receive?(.string(#"{"type":"ready"}"#))
        stable?() // the connection held: every retry is available again
        for _ in 0..<8 {
            socket.lost?(false)
            XCTAssertEqual(retries.count, 1)
            retries.removeFirst()()
        }
        socket.lost?(false)
        XCTAssertTrue(retries.isEmpty)
        XCTAssertNil(sound.frame)
    }

    func testOriginAndCookieScope() throws {
        XCTAssertNil(Server("http://unit.test"))
        XCTAssertNil(Server("https://someone@unit.test"))
        let server = try XCTUnwrap(Server("https://UNIT.test:8443/"))
        XCTAssertFalse(server.contains(URL(string: "https://unit.test/chat")))
        XCTAssertFalse(server.contains(URL(string: "https://unit.test.example:8443/chat")))
        XCTAssertTrue(server.contains(URL(string: "https://unit.test:8443/chat?t=1")))
        let cookies = HTTPCookie.cookies(withResponseHeaderFields: ["Set-Cookie": "session=fake; Secure; HttpOnly; Path=/"],
                                         for: server.origin)
        XCTAssertNil(Server("https://other.test")?.request(cookies: cookies))
        let request = try XCTUnwrap(server.request(cookies: cookies))
        XCTAssertEqual(request.url?.absoluteString, "wss://unit.test:8443/chat/call")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Origin"), "https://unit.test:8443")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Cookie"), "session=fake")
    }

    func testPCMUsesWholeFortyMillisecondPackets() {
        var frames = PCMFrames()
        var packets: [Data] = []
        let data = Data((0..<2560).map { UInt8(truncatingIfNeeded: $0) })
        frames.append(data.prefix(100)) { packets.append($0) }
        XCTAssertTrue(packets.isEmpty)
        frames.append(data.dropFirst(100)) { packets.append($0) }
        XCTAssertEqual(packets.map { $0.count }, [1280, 1280])
        XCTAssertEqual(packets[0] + packets[1], data)
    }
}
