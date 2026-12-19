import Foundation
import Speech
import AVFoundation
import Observation

/// Voice input with Apple's Speech framework. Recognition stays on the iPhone when the device supports it.
@MainActor @Observable
final class Dictation {
    var transcript = ""
    var isRecording = false
    var problem: String?

    @ObservationIgnored private let recognizer = SFSpeechRecognizer(locale: Locale.current) ?? SFSpeechRecognizer()
    @ObservationIgnored private let engine = AVAudioEngine()
    @ObservationIgnored private var request: SFSpeechAudioBufferRecognitionRequest?
    @ObservationIgnored private var task: SFSpeechRecognitionTask?

    /// Starts listening, or stops and returns what was heard.
    func toggle() async -> String? {
        if isRecording { return stop() }
        await start()
        return nil
    }

    private func start() async {
        problem = nil
        transcript = ""
        guard let recognizer, recognizer.isAvailable else { problem = "Speech recognition is not available."; return }
        guard await Self.speechAllowed() else { problem = "Allow Speech Recognition for Dourmouse in Settings."; return }
        guard await Self.microphoneAllowed() else { problem = "Allow the microphone for Dourmouse in Settings."; return }
        do {
            #if os(iOS)
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.record, mode: .measurement, options: .duckOthers)
            try session.setActive(true, options: .notifyOthersOnDeactivation)
            #endif
            let request = SFSpeechAudioBufferRecognitionRequest()
            request.shouldReportPartialResults = true
            request.requiresOnDeviceRecognition = recognizer.supportsOnDeviceRecognition
            self.request = request
            let input = engine.inputNode
            input.installTap(onBus: 0, bufferSize: 1024, format: input.outputFormat(forBus: 0)) { buffer, _ in
                request.append(buffer)
            }
            engine.prepare()
            try engine.start()
            task = recognizer.recognitionTask(with: request) { [weak self] result, error in
                Task { @MainActor in
                    guard let self else { return }
                    if let result { self.transcript = result.bestTranscription.formattedString }
                    if error != nil || result?.isFinal == true { self.finish() }
                }
            }
            isRecording = true
        } catch {
            problem = "Could not start listening: \(error.localizedDescription)"
            finish()
        }
    }

    private func stop() -> String? {
        let heard = transcript.trimmingCharacters(in: .whitespacesAndNewlines)
        request?.endAudio()
        finish()
        return heard.isEmpty ? nil : heard
    }

    private func finish() {
        if engine.isRunning { engine.stop() }
        engine.inputNode.removeTap(onBus: 0)
        task?.cancel()
        task = nil
        request = nil
        isRecording = false
        #if os(iOS)
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        #endif
    }

    private static func speechAllowed() async -> Bool {
        await withCheckedContinuation { cont in
            SFSpeechRecognizer.requestAuthorization { cont.resume(returning: $0 == .authorized) }
        }
    }

    private static func microphoneAllowed() async -> Bool {
        await withCheckedContinuation { cont in
            AVAudioApplication.requestRecordPermission { cont.resume(returning: $0) }
        }
    }
}
