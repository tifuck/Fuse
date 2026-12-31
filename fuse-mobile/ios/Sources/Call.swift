import Foundation

typealias Message = [String: Any]

protocol CallAudio: AnyObject {
    var interrupted: (() -> Void)? { get set }
    func record(_ frame: @escaping (Data) -> Void) throws
    func play(_ data: Data, finished: @escaping (Bool) -> Void) throws
    func flush()
    func stop()
}

/// Loudness (RMS, 0 to 1) of signed little-endian Int16 samples.
func loudness(_ pcm: Data) -> Double {
    guard pcm.count > 1 else { return 0 }
    let sum = pcm.withUnsafeBytes { raw in
        stride(from: 0, to: raw.count - 1, by: 2).reduce(0.0) { sum, i in
            let sample = Double(raw.loadUnaligned(fromByteOffset: i, as: Int16.self))
            return sum + sample * sample
        }
    }
    return (sum / Double(pcm.count / 2)).squareRoot() / 32768
}

// All events, including audio completions and socket failures, serialize on the main queue.
final class Call {
    private let audio: CallAudio
    private let connect: () -> Channel
    private let emit: (Message) -> Void
    private let later: (Int, @escaping () -> Void) -> Void
    private var start: Message
    private var socket: Channel?
    private var ready = false
    private var resuming = false
    private var ended = false
    private var attempts = 0
    private var audioID: Int?
    private var phrases: [(Int, Data)] = []
    private var generation = 0
    private var capture = 0
    private var recording = false
    private var paused: Bool { start["paused"] as? Bool == true }
    var thread: String? { start["thread_id"] as? String }

    init(start: Message, audio: CallAudio, connect: @escaping () -> Channel,
         later: @escaping (Int, @escaping () -> Void) -> Void = { delay, work in
             DispatchQueue.main.asyncAfter(deadline: .now() + .seconds(delay), execute: work)
         }, emit: @escaping (Message) -> Void) {
        let keys = ["thread_id", "model", "tools", "context", "reasoning_effort", "kind",
                    "host_id", "project_id", "memory_off"]
        self.start = start.filter { keys.contains($0.key) }
        self.start["type"] = "start"
        self.start["call_id"] = UUID().uuidString
        self.start["paused"] = start["paused"] as? Bool ?? false
        self.audio = audio
        self.connect = connect
        self.later = later
        self.emit = emit
        audio.interrupted = { [weak self] in self?.command("pause") }
    }

    func begin() {
        guard !ended, socket == nil, JSONSerialization.isValidJSONObject(start) else {
            fail("Invalid call settings."); return
        }
        if !recording && !paused { record() }
        guard !ended else { return }
        let link = connect()
        socket = link
        link.open(receive: { [weak self, weak link] packet in
            guard let self, let link, socket === link else { return }
            receive(packet)
        }, lost: { [weak self, weak link] fatal in
            guard let self, let link, socket === link else { return }
            disconnect(fatal: fatal)
        })
        send(start)
    }

    private func disconnect(fatal: Bool) {
        ready = false
        resuming = false
        socket?.close(ending: false)
        socket = nil
        flush()
        guard !fatal, attempts < 8 else { fail("Call disconnected."); return }
        attempts += 1
        state("reconnecting")
        later(min(8, 1 << (attempts - 1))) { [weak self] in
            guard let self, !ended else { return }
            begin()
        }
    }

    private func send(_ message: Message) {
        guard let data = try? JSONSerialization.data(withJSONObject: message) else { return }
        socket?.send(.string(String(decoding: data, as: UTF8.self)))
    }

    private func state(_ value: String) { emit(["type": "state", "state": value]) }

    private func record() {
        capture += 1
        recording = true
        do {
            try audio.record { [weak self, capture] data in
                guard let self, self.capture == capture, ready, !paused else { return }
                socket?.send(.data(data))
                if phrases.isEmpty { emit(["type": "level", "value": loudness(data)]) }
            }
        } catch { fail("Could not start microphone. Check the audio route and microphone permission.") }
    }

    private func pause() {
        start["paused"] = true
        resuming = false
        capture += 1
        recording = false
        flush()
        audio.stop()
        state("paused")
    }

    func command(_ type: String) {
        guard !ended else { return }
        switch type {
        case "pause" where !paused:
            pause()
            send(["type": type])
        case "resume" where paused:
            resuming = socket != nil
            start["paused"] = false
            send(["type": type])
            record()
            if !ended { state(ready ? "listening" : "reconnecting") }
        case "interrupt":
            flush()
            send(["type": type])
            if ready && !paused { state("listening") }
        case "end": finish(local: true)
        default: break
        }
    }

    /// The page made this chat from the blank one the call began in.
    func bind(_ id: String) {
        guard !ended, thread == nil else { return }
        start["thread_id"] = id
        send(["type": "bind", "thread_id": id])
    }

    private func finish(local: Bool) {
        ended = true
        ready = false
        flush()
        audio.stop()
        socket?.close(ending: local)
        socket = nil
        emit(["type": "ended"])
    }

    private func fail(_ text: String) {
        emit(["type": "error", "text": text])
        command("end")
    }

    private func receive(_ packet: Packet) {
        switch packet {
        case .data(let bytes):
            guard ready, !paused, let id = audioID else { return }
            audioID = nil
            guard phrases.count < 64 else { fail("Too much pending call audio."); return }
            phrases.append((id, bytes))
            if phrases.count == 1 { playNext() }
        case .string(let text):
            guard let message = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? Message,
                  let type = message["type"] as? String else { fail("Invalid call response."); return }
            audioID = nil
            switch type {
            case "ready":
                guard !ready else { return }
                ready = true
                // Held for a while: a later drop gets every retry again.
                later(15) { [weak self, weak link = self.socket] in
                    guard let self, let link, socket === link, ready else { return }
                    attempts = 0
                }
                emit(message)
                state(paused ? "paused" : "listening")
            case "audio": if !paused { audioID = message["id"] as? Int }
            case "interrupt":
                flush()
                if !paused { state("listening") }
            case "bound":
                if let id = message["thread_id"] as? String { start["thread_id"] = id }
                emit(message)
            case "state":
                if message["state"] as? String == "paused" {
                    if !paused && !resuming { pause() }
                } else {
                    resuming = false
                    if !paused && phrases.isEmpty { emit(message) }
                }
            case "caption", "notice": emit(message)
            case "ended": finish(local: false)
            case "error": emit(message); finish(local: false)
            default: break
            }
        @unknown default: break
        }
    }

    private func flush() {
        generation += 1
        audioID = nil
        phrases.removeAll()
        audio.flush()
    }

    private func playNext() {
        guard let (id, bytes) = phrases.first else { state("listening"); return }
        do {
            try audio.play(bytes) { [weak self, generation] success in
                guard let self, self.generation == generation else { return }
                guard success else { fail("Could not play call audio."); return }
                send(["type": "heard", "id": id])
                phrases.removeFirst()
                playNext()
            }
            state("speaking")
        } catch { fail("Could not play call audio.") }
    }
}
