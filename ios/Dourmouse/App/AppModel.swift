import Foundation
import Observation
import SwiftUI
import DourmouseKit

/// One line in the chat: a turn kept by the Mac, or a camera look answered on this phone.
struct ChatLine: Identifiable, Equatable {
    let id: String
    let mine: Bool
    var text: String
    var caption: String?
    var at: Double
    var live: Bool
}

@MainActor @Observable
final class AppModel {
    enum Phase { case starting, unpaired, locked, ready }

    // MARK: State the views read
    private(set) var phase: Phase = .starting
    private(set) var credentials: DeviceCredentials?
    private(set) var conversation = ConversationState()
    private(set) var today: TodayBoard?
    private(set) var draft = ""
    private(set) var sending = false
    private(set) var lookLines: [ChatLine] = []
    private(set) var stopSent = 0
    var lockMessage: String?
    var pairError: String?
    var pairing = false
    var notice: String?
    var pairAddress: String
    var pairCode = ""
    var deviceName = "iPhone"
    var target: DeviceTarget {
        didSet { defaults.set(target.rawValue, forKey: Keys.target) }
    }

    // MARK: Plumbing
    @ObservationIgnored private let service: PairingService
    @ObservationIgnored private let authenticator: Authenticating
    @ObservationIgnored private let defaults: UserDefaults
    @ObservationIgnored private var syncTask: Task<Void, Never>?
    @ObservationIgnored private var authenticating = false
    @ObservationIgnored private var fastUntil = Date.distantPast

    private enum Keys {
        static let target = "deviceTarget"
        static let address = "lastAddress"
    }

    init(store: CredentialStore = KeychainCredentialStore(), authenticator: Authenticating = BiometricAuthenticator(),
         defaults: UserDefaults = .standard) {
        self.service = PairingService(store: store)
        self.authenticator = authenticator
        self.defaults = defaults
        self.target = DeviceTarget(rawValue: defaults.string(forKey: Keys.target) ?? "") ?? .both
        self.pairAddress = defaults.string(forKey: Keys.address) ?? ""
    }

    var client: DourmouseClient? { credentials.map(service.client(for:)) }

    var chatLines: [ChatLine] {
        let kept = conversation.messages.map { entry in
            ChatLine(id: entry.id, mine: entry.role == "me",
                     text: entry.text, caption: Self.caption(for: entry), at: entry.at, live: entry.live == true)
        }
        return (kept + lookLines).sorted { $0.at < $1.at }
    }

    private static func caption(for entry: TranscriptEntry) -> String? {
        guard entry.role == "me" else { return nil }
        let bits = [entry.target.flatMap { $0 == "Both" ? nil : $0 }, entry.via == "Mac" ? "from Mac" : nil].compactMap { $0 }
        return bits.isEmpty ? nil : bits.joined(separator: " · ")
    }

    // MARK: Start, lock, unlock

    func start() async {
        guard phase == .starting else { return }
        do { credentials = try service.current() } catch { credentials = nil }
        if credentials == nil { phase = .unpaired } else { phase = .locked; await unlock() }
    }

    /// Face ID on every open, with the iPhone passcode as the fallback.
    func unlock() async {
        guard credentials != nil, phase == .locked, !authenticating else { return }
        authenticating = true
        defer { authenticating = false }
        switch await authenticator.authenticate(reason: "Open Dourmouse") {
        case .success:
            lockMessage = nil
            phase = .ready
            startSync()
        case .failure(let failure):
            lockMessage = failure.message
        }
    }

    func lock() {
        guard phase == .ready else { return }
        stopSync()
        phase = .locked
        lockMessage = nil
    }

    func sceneChanged(to scene: ScenePhase) {
        switch scene {
        case .background: lock()
        case .active: if phase == .locked { Task { await unlock() } }
        default: break
        }
    }

    // MARK: Pairing

    func handle(url: URL) {
        let input = PairingInput.parse(url.absoluteString)
        apply(input)
    }

    func apply(_ input: PairingInput) {
        if let address = input.address { pairAddress = address }
        if let code = input.code { pairCode = code }
    }

    func pair() async {
        pairError = nil
        pairing = true
        defer { pairing = false }
        do {
            let creds = try await service.pair(addressText: pairAddress, codeText: pairCode, deviceName: deviceName)
            defaults.set(pairAddress, forKey: Keys.address)
            pairCode = ""
            credentials = creds
            // Pairing just proved who is holding the phone; the next open asks for Face ID.
            phase = .ready
            startSync()
        } catch {
            pairError = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
        }
    }

    /// Ask the Mac to forget this phone, then forget the token here.
    func revoke() async {
        guard let credentials else { return }
        stopSync()
        let confirmed = (try? await service.revoke(credentials)) ?? false
        reset()
        if !confirmed { pairError = "The Mac could not be reached. Revoke this phone on the Mac to be sure." }
    }

    private func reset() {
        credentials = nil
        conversation = ConversationState()
        today = nil
        draft = ""
        lookLines = []
        sending = false
        phase = .unpaired
    }

    private func tokenRejected() {
        stopSync()
        try? service.store.clear()
        reset()
        pairError = "This iPhone is no longer paired. Pair it again."
    }

    // MARK: Sync

    func startSync() {
        stopSync()
        syncTask = Task { [weak self] in
            var tick = 0
            while !Task.isCancelled {
                guard let self else { return }
                await self.syncChat()
                if tick % 8 == 0 { await self.refreshToday() }
                tick += 1
                let fast = self.sending || Date() < self.fastUntil
                try? await Task.sleep(for: .milliseconds(fast ? 700 : 2000))
            }
        }
    }

    func stopSync() { syncTask?.cancel(); syncTask = nil }

    func syncChat() async {
        guard let client else { return }
        do {
            let page = try await client.transcript(since: conversation.rev)
            var next = conversation
            if next.apply(page) { conversation = next }
            if next.hasLiveReply { fastUntil = Date().addingTimeInterval(30) }
            if !draft.isEmpty && conversation.hasLiveReply { draft = "" }
        } catch APIError.unauthorized {
            tokenRejected()
        } catch {
            // A short outage is normal on a phone; the next tick tries again.
        }
    }

    func refreshToday() async {
        guard let client else { return }
        do { today = try await client.today() }
        catch APIError.unauthorized { tokenRejected() }
        catch { /* keep the last board */ }
    }

    // MARK: Chat

    func send(_ text: String, spoken: Bool = false) async {
        let prompt = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty, !sending, let client else { return }
        sending = true
        draft = ""
        notice = nil
        defer { sending = false }
        do {
            for try await event in client.chat(prompt, target: target, spoken: spoken) {
                switch event {
                case .delta(let piece): if !conversation.hasLiveReply { draft += piece }
                case .fullText(let full): if !conversation.hasLiveReply { draft = full }
                case .approval(let approval):
                    var next = conversation
                    next.addLive(approval)
                    conversation = next
                case .approvalResolved(let id):
                    var next = conversation
                    next.resolve(id)
                    conversation = next
                case .failed(let message): notice = message
                case .done, .other: break
                }
            }
        } catch APIError.unauthorized {
            tokenRejected()
            return
        } catch {
            notice = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
        }
        await syncChat()
        draft = ""
    }

    func look(jpeg: Data, question: String) async {
        guard let client, !sending else { return }
        let asked = question.trimmingCharacters(in: .whitespacesAndNewlines)
        let q = asked.isEmpty ? "What is this?" : asked
        let now = Date().timeIntervalSince1970
        let askId = "look-\(UUID().uuidString)"
        lookLines.append(ChatLine(id: askId, mine: true, text: q, caption: "photo", at: now, live: false))
        sending = true
        defer { sending = false }
        let answer: String
        do { answer = try await client.look(jpeg: jpeg, question: q) }
        catch APIError.unauthorized { tokenRejected(); return }
        catch { answer = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription }
        lookLines.append(ChatLine(id: askId + "-a", mine: false, text: answer, caption: nil, at: Date().timeIntervalSince1970, live: false))
    }

    /// The big red button.
    func stopEverything() async {
        stopSent += 1
        guard let client else { return }
        do { try await client.stopEverything(); notice = nil }
        catch APIError.unauthorized { tokenRejected() }
        catch { notice = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription }
        await syncChat()
    }

    // MARK: Approvals

    func answer(_ approval: Approval, approved: Bool) async {
        guard let client else { return }
        do {
            try await client.confirm(approval.id, approved: approved)
            var next = conversation
            next.resolve(approval.id)
            conversation = next
            notice = nil
        } catch APIError.unauthorized {
            tokenRejected()
        } catch {
            notice = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
        }
    }

    func details(for approval: Approval) async -> String? {
        guard let client, let id = approval.detailsId else { return nil }
        return try? await client.confirmDetails(id).readable
    }
}
