import AVFoundation
import CoreAudio
import CoreMedia
import Foundation

/// Direct physical-device microphone streamer outputting 24 kHz mono PCM16 chunks via AVCaptureSession.
///
/// Architectural invariants (why AVCaptureSession instead of AVAudioEngine):
/// 1. Binds directly to CoreAudio's default input device UID without synthesizing a cross-clock
///    `CADefaultDeviceAggregate` (which on macOS poisons 16 kHz Bluetooth HFP SCO microphones
///    into delivering 0.0000 digital silence across the entire OS upon engine teardown).
/// 2. Avoids `VoiceProcessingIO` forced pairing so Bluetooth A2DP headphones (AirPods) remain at
///    full 48 kHz stereo quality while MiniSkydive is actively listening.
/// 3. Eliminates uncatchable ObjC `NSException`s (`SIGABRT`) in `AVAudioNode.installTap` when
///    cached output bus formats diverge from 16 kHz Bluetooth hardware input formats.
public final class MicCaptureEngine {
    public var onPCMChunk: ((Data, Float) -> Void)?
    public var onError: ((String) -> Void)?

    public private(set) var isRunning: Bool = false
    public var isMuted: Bool = false
    public var echoCancellation: Bool = false
    public private(set) var voiceProcessingActive: Bool = false
    public private(set) var isDeliveringZeroSilence: Bool = false

    private static let targetSampleRate: Double = 24_000.0
    /// 40 ms @ 24 kHz mono Int16 = 960 samples = 1920 bytes (matches Silero VAD chunk cadence).
    private static let maxChunkBytes: Int = 1920

    private let defaultInputDeviceAvailable: () -> Bool
    private let lock = NSLock()
    private let sessionQueue = DispatchQueue(label: "ai.miniskydive.mic.session", qos: .userInitiated)
    private let sampleQueue = DispatchQueue(label: "ai.miniskydive.mic.samples", qos: .userInteractive)
    private let routeQueue = DispatchQueue(label: "ai.miniskydive.mic.route", qos: .utility)

    private var captureSession: AVCaptureSession?
    private var sampleDelegate: SampleBufferDelegateBridge?
    private var activeDeviceUID: String?
    private var disconnectObserver: NSObjectProtocol?
    private var runtimeErrorObserver: NSObjectProtocol?
    private var defaultInputListenerInstalled: Bool = false
    private var defaultInputListenerBlock: AudioObjectPropertyListenerBlock?

    private var isRequestingPermission: Bool = false
    private var consecutiveZeroBuffers: Int = 0
    private var restartGeneration: UInt64 = 0
    private var isRestartScheduled: Bool = false

    public var isRestarting: Bool {
        lock.lock()
        defer { lock.unlock() }
        return isRestartScheduled
    }

    /// Query CoreAudio for a valid system default audio input device with at least one input channel.
    public static func systemHasDefaultAudioInputDevice() -> Bool {
        guard let deviceID = systemDefaultInputDeviceID() else {
            return false
        }
        var streamAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var streamSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &streamAddr, 0, nil, &streamSize) == noErr,
              streamSize > 0 else {
            return false
        }
        let rawBuf = UnsafeMutableRawPointer.allocate(
            byteCount: Int(streamSize),
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { rawBuf.deallocate() }
        guard AudioObjectGetPropertyData(deviceID, &streamAddr, 0, nil, &streamSize, rawBuf) == noErr else {
            return false
        }
        let bufferList = UnsafeMutableAudioBufferListPointer(rawBuf.assumingMemoryBound(to: AudioBufferList.self))
        let totalInputChannels = bufferList.reduce(0) { $0 + Int($1.mNumberChannels) }
        return totalInputChannels > 0
    }

    public static func systemDefaultInputDeviceUID() -> String? {
        guard let deviceID = systemDefaultInputDeviceID() else {
            return nil
        }
        var uidAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceUID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfUID: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(deviceID, &uidAddr, 0, nil, &size, &cfUID) == noErr,
              let value = cfUID?.takeRetainedValue() else {
            return nil
        }
        let uid = value as String
        return uid.isEmpty ? nil : uid
    }

    private static func systemDefaultInputDeviceID() -> AudioDeviceID? {
        var deviceID = AudioDeviceID(kAudioObjectUnknown)
        var dataSize = UInt32(MemoryLayout<AudioDeviceID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            0,
            nil,
            &dataSize,
            &deviceID
        )
        guard status == noErr, deviceID != kAudioObjectUnknown else {
            return nil
        }
        return deviceID
    }

    public init(defaultInputDeviceAvailable: @escaping () -> Bool = MicCaptureEngine.systemHasDefaultAudioInputDevice) {
        let envAEC = ProcessInfo.processInfo.environment["SKYDIVE_ECHO_CANCELLATION"] == "1"
        let prefAEC = UserDefaults.standard.object(forKey: "ms.saved.echoCancellation") as? Bool
        self.echoCancellation = prefAEC ?? envAEC
        self.defaultInputDeviceAvailable = defaultInputDeviceAvailable
    }

    deinit {
        stop()
    }

    public func start() {
        lock.lock()
        if isRunning {
            lock.unlock()
            return
        }

        guard defaultInputDeviceAvailable() else {
            isRunning = false
            lock.unlock()
            NSLog("MiniSkydive: No default audio input device available; skipping microphone capture")
            onError?("No default microphone input device found — voice input disabled (check System Settings → Sound → Input)")
            return
        }

        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .denied, .restricted:
            lock.unlock()
            onError?("Microphone permission denied — enable MiniSkydive in System Settings → Privacy & Security → Microphone")
            return
        case .notDetermined:
            if isRequestingPermission {
                lock.unlock()
                return
            }
            isRequestingPermission = true
            lock.unlock()
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                guard let self else { return }
                self.lock.lock()
                self.isRequestingPermission = false
                self.lock.unlock()
                if granted {
                    DispatchQueue.main.async { self.start() }
                } else {
                    self.onError?("Microphone permission denied — enable MiniSkydive in System Settings → Privacy & Security → Microphone")
                }
            }
            return
        case .authorized:
            break
        @unknown default:
            break
        }

        let ok = startSessionLocked()
        lock.unlock()
        if !ok {
            onError?("Microphone engine failed to start — check System Settings → Sound → Input")
        }
    }

    public func stop() {
        lock.lock()
        restartGeneration &+= 1
        isRestartScheduled = false
        let oldSession = teardownObserversAndTakeSessionLocked()
        isRunning = false
        lock.unlock()

        if let oldSession {
            sessionQueue.async {
                if oldSession.isRunning {
                    oldSession.stopRunning()
                }
            }
        }
    }

    private static func resolveCaptureDevice() -> AVCaptureDevice? {
        if let uid = systemDefaultInputDeviceUID(),
           let exact = AVCaptureDevice(uniqueID: uid) {
            return exact
        }
        return AVCaptureDevice.default(for: .audio)
    }

    private func startSessionLocked() -> Bool {
        if let staleSession = teardownObserversAndTakeSessionLocked() {
            sessionQueue.async {
                if staleSession.isRunning {
                    staleSession.stopRunning()
                }
            }
        }
        isRestartScheduled = false
        voiceProcessingActive = false
        consecutiveZeroBuffers = 0
        isDeliveringZeroSilence = false

        guard defaultInputDeviceAvailable(),
              let device = Self.resolveCaptureDevice() else {
            isRunning = false
            return false
        }

        let session = AVCaptureSession()
        let bridge = SampleBufferDelegateBridge { [weak self] sampleBuffer in
            self?.processSampleBuffer(sampleBuffer)
        }
        let output = AVCaptureAudioDataOutput()
        output.audioSettings = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: Self.targetSampleRate,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false
        ]
        output.setSampleBufferDelegate(bridge, queue: sampleQueue)

        do {
            let input = try AVCaptureDeviceInput(device: device)
            session.beginConfiguration()
            guard session.canAddInput(input), session.canAddOutput(output) else {
                session.commitConfiguration()
                isRunning = false
                return false
            }
            session.addInput(input)
            session.addOutput(output)
            session.commitConfiguration()
        } catch {
            NSLog("MiniSkydive: Failed creating AVCaptureDeviceInput for %@ (%@)", device.localizedName, error.localizedDescription)
            isRunning = false
            return false
        }

        captureSession = session
        sampleDelegate = bridge
        activeDeviceUID = device.uniqueID
        isRunning = true

        installRouteObserversLocked(session: session, device: device)
        NSLog("MiniSkydive: Direct AVCaptureSession bound to '%@' [%@]", device.localizedName, device.uniqueID)

        sessionQueue.async {
            if !session.isRunning {
                session.startRunning()
            }
        }
        return true
    }

    private func installRouteObserversLocked(session: AVCaptureSession, device: AVCaptureDevice) {
        disconnectObserver = NotificationCenter.default.addObserver(
            forName: .AVCaptureDeviceWasDisconnected,
            object: device,
            queue: nil
        ) { [weak self] _ in
            self?.scheduleRouteRestart(reason: "input device disconnected")
        }

        runtimeErrorObserver = NotificationCenter.default.addObserver(
            forName: .AVCaptureSessionRuntimeError,
            object: session,
            queue: nil
        ) { [weak self] _ in
            self?.scheduleRouteRestart(reason: "AVCaptureSession runtime error")
        }

        if !defaultInputListenerInstalled {
            var addr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.handleDefaultInputChanged()
            }
            if AudioObjectAddPropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject),
                &addr,
                routeQueue,
                block
            ) == noErr {
                defaultInputListenerBlock = block
                defaultInputListenerInstalled = true
            }
        }
    }

    private func teardownObserversAndTakeSessionLocked() -> AVCaptureSession? {
        if let obs = disconnectObserver {
            NotificationCenter.default.removeObserver(obs)
            disconnectObserver = nil
        }
        if let obs = runtimeErrorObserver {
            NotificationCenter.default.removeObserver(obs)
            runtimeErrorObserver = nil
        }
        if defaultInputListenerInstalled, let block = defaultInputListenerBlock {
            var addr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject),
                &addr,
                routeQueue,
                block
            )
            defaultInputListenerBlock = nil
            defaultInputListenerInstalled = false
        }
        if let session = captureSession {
            for out in session.outputs {
                (out as? AVCaptureAudioDataOutput)?.setSampleBufferDelegate(nil, queue: nil)
            }
        }
        sampleDelegate = nil
        activeDeviceUID = nil
        let old = captureSession
        captureSession = nil
        return old
    }

    private func handleDefaultInputChanged() {
        let newUID = Self.systemDefaultInputDeviceUID()
        lock.lock()
        let running = isRunning
        let curUID = activeDeviceUID
        lock.unlock()
        guard running, newUID != curUID else { return }
        scheduleRouteRestart(reason: "system default input changed to \(newUID ?? "none")")
    }

    private func scheduleRouteRestart(reason: String) {
        lock.lock()
        guard isRunning else {
            lock.unlock()
            return
        }
        restartGeneration &+= 1
        let gen = restartGeneration
        isRestartScheduled = true
        let oldSession = teardownObserversAndTakeSessionLocked()
        isRunning = false
        lock.unlock()

        if let oldSession {
            sessionQueue.async {
                if oldSession.isRunning {
                    oldSession.stopRunning()
                }
            }
        }

        NSLog("MiniSkydive: Microphone route updating (%@); rebinding in 0.35s", reason)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { [weak self] in
            guard let self else { return }
            self.lock.lock()
            let shouldProceed = self.isRestartScheduled && (self.restartGeneration == gen)
            self.isRestartScheduled = false
            self.lock.unlock()
            if shouldProceed {
                self.start()
            }
        }
    }

    private func processSampleBuffer(_ sampleBuffer: CMSampleBuffer) {
        if isMuted {
            onPCMChunk?(Data(), 0)
            return
        }
        guard CMSampleBufferDataIsReady(sampleBuffer),
              let formatDesc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(formatDesc),
              let blockBuffer = CMSampleBufferGetDataBuffer(sampleBuffer) else {
            return
        }

        let byteLength = CMBlockBufferGetDataLength(blockBuffer)
        guard byteLength >= 2 else { return }

        var rawData = Data(count: byteLength)
        let copyStatus = rawData.withUnsafeMutableBytes { dst -> OSStatus in
            guard let base = dst.baseAddress else { return -1 }
            return CMBlockBufferCopyDataBytes(blockBuffer, atOffset: 0, dataLength: byteLength, destination: base)
        }
        guard copyStatus == kCMBlockBufferNoErr else { return }

        let asbd = asbdPtr.pointee
        let pcm16Data: Data
        if (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0 && asbd.mBitsPerChannel == 32 {
            let floatCount = byteLength / MemoryLayout<Float>.size
            guard floatCount > 0 else { return }
            var converted = Data(count: floatCount * MemoryLayout<Int16>.size)
            rawData.withUnsafeBytes { srcRaw in
                converted.withUnsafeMutableBytes { dstRaw in
                    guard let src = srcRaw.bindMemory(to: Float.self).baseAddress,
                          let dst = dstRaw.bindMemory(to: Int16.self).baseAddress else { return }
                    for i in 0..<floatCount {
                        let clamped = max(-1.0 as Float, min(1.0 as Float, src[i]))
                        dst[i] = Int16(clamped * 32767.0)
                    }
                }
            }
            pcm16Data = converted
        } else {
            let evenLen = byteLength & ~1
            guard evenLen > 0 else { return }
            pcm16Data = (evenLen == byteLength) ? rawData : rawData.prefix(evenLen)
        }

        var offset = 0
        while offset < pcm16Data.count {
            let end = min(offset + Self.maxChunkBytes, pcm16Data.count)
            let chunk = Data(pcm16Data[offset..<end])
            emitPCM16Chunk(chunk)
            offset = end
        }
    }

    private func emitPCM16Chunk(_ pcmData: Data) {
        let sampleCount = pcmData.count / MemoryLayout<Int16>.size
        guard sampleCount > 0 else { return }

        var sumSq: Double = 0
        var hasNonZero = false
        pcmData.withUnsafeBytes { raw in
            guard let ptr = raw.bindMemory(to: Int16.self).baseAddress else { return }
            for i in 0..<sampleCount {
                let sample = ptr[i]
                if sample != 0 {
                    hasNonZero = true
                }
                let norm = Double(sample) / 32768.0
                sumSq += norm * norm
            }
        }

        if !hasNonZero {
            consecutiveZeroBuffers += 1
            if consecutiveZeroBuffers == 75 {
                isDeliveringZeroSilence = true
                NSLog("MiniSkydive: Microphone input delivered 75 consecutive silent buffers (check DJI/input stream health)")
            }
        } else {
            consecutiveZeroBuffers = 0
            if isDeliveringZeroSilence {
                isDeliveringZeroSilence = false
            }
        }

        let rms = sqrt(sumSq / Double(sampleCount))
        let visualLevel = Float(min(1.0, rms * 6.5))
        onPCMChunk?(pcmData, visualLevel)
    }
}

private final class SampleBufferDelegateBridge: NSObject, AVCaptureAudioDataOutputSampleBufferDelegate {
    private let handler: (CMSampleBuffer) -> Void

    init(handler: @escaping (CMSampleBuffer) -> Void) {
        self.handler = handler
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        handler(sampleBuffer)
    }
}
