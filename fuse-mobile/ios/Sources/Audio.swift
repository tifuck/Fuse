import AVFoundation

struct PCMFrames {
    private var pending = Data()
    private let size = 1280 // 40 ms at 16 kHz, signed little-endian Int16 on iOS.

    mutating func append(_ bytes: Data, emit: (Data) -> Void) {
        pending.append(bytes)
        while pending.count >= size {
            emit(pending.prefix(size))
            pending.removeFirst(size)
        }
    }
}

private enum AudioFailure: Error { case unavailable }

final class Audio: NSObject, CallAudio, AVAudioPlayerDelegate {
    var interrupted: (() -> Void)?
    private let session = AVAudioSession.sharedInstance()
    private var engine: AVAudioEngine?
    private var player: AVAudioPlayer?
    private var completion: ((Bool) -> Void)?
    private var observers: [NSObjectProtocol] = []

    func record(_ frame: @escaping (Data) -> Void) throws {
        try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetooth, .defaultToSpeaker])
        try session.setActive(true)
        let engine = AVAudioEngine()
        let input = engine.inputNode
        try input.setVoiceProcessingEnabled(true)
        let source = input.outputFormat(forBus: 0)
        guard source.channelCount > 0, source.sampleRate > 0,
              let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000,
                                         channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: source, to: target) else { throw AudioFailure.unavailable }
        self.engine = engine
        var frames = PCMFrames()
        input.installTap(onBus: 0, bufferSize: 1024, format: nil) { [weak self] buffer, _ in
            let capacity = AVAudioFrameCount(ceil(Double(buffer.frameLength) * 16000 / source.sampleRate)) + 64
            guard let pcm = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return }
            var supplied = false
            let result = converter.convert(to: pcm, error: nil) { _, status in
                if supplied { status.pointee = .noDataNow; return nil }
                supplied = true
                status.pointee = .haveData
                return buffer
            }
            guard result != .error, let samples = pcm.int16ChannelData?[0] else {
                DispatchQueue.main.async { self?.interrupted?() }
                return
            }
            frames.append(Data(bytes: samples, count: Int(pcm.frameLength) * 2)) { packet in
                DispatchQueue.main.async { frame(packet) }
            }
        }
        try engine.start()
        let center = NotificationCenter.default
        for name in [AVAudioSession.interruptionNotification, AVAudioSession.routeChangeNotification,
                     AVAudioSession.mediaServicesWereResetNotification, .AVAudioEngineConfigurationChange] {
            observers.append(center.addObserver(forName: name, object: nil, queue: .main) { [weak self] note in
                guard let self, let engine = self.engine else { return }
                if name == AVAudioSession.interruptionNotification {
                    guard note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt ==
                        AVAudioSession.InterruptionType.began.rawValue else { return }
                } else if name == AVAudioSession.routeChangeNotification {
                    guard let reason = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                          reason == AVAudioSession.RouteChangeReason.oldDeviceUnavailable.rawValue ||
                          reason == AVAudioSession.RouteChangeReason.newDeviceAvailable.rawValue else { return }
                } else if name == .AVAudioEngineConfigurationChange && engine.isRunning { return }
                // Do not silently switch a private conversation to the phone speaker.
                interrupted?()
            })
        }
    }

    func play(_ data: Data, finished: @escaping (Bool) -> Void) throws {
        let player = try AVAudioPlayer(data: data, fileTypeHint: AVFileType.mp3.rawValue)
        player.delegate = self
        self.player = player
        completion = finished
        if !player.play() { throw AudioFailure.unavailable }
    }

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        guard player === self.player else { return }
        let finished = completion
        flush()
        finished?(flag)
    }

    func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        audioPlayerDidFinishPlaying(player, successfully: false)
    }

    func flush() {
        player?.delegate = nil
        player?.stop()
        player = nil
        completion = nil
    }

    func stop() {
        for observer in observers { NotificationCenter.default.removeObserver(observer) }
        observers.removeAll()
        engine?.stop()
        engine?.inputNode.removeTap(onBus: 0)
        engine = nil
        try? session.setActive(false, options: .notifyOthersOnDeactivation)
    }
}
