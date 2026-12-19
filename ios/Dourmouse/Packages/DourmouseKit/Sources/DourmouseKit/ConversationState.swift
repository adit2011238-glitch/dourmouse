import Foundation

/// The phone's side of the shared conversation: what the Mac has kept (typed here or on the laptop), plus the
/// approvals still waiting. Pure value logic, so it is tested without a network.
public struct ConversationState: Equatable, Sendable {
    /// Newest revision seen; sent back as `since` so only changes come down.
    public private(set) var rev = 0
    public private(set) var messages: [TranscriptEntry] = []
    public private(set) var pending: [Approval] = []

    /// An approval that nobody answered for this long is treated as gone (the Mac stops waiting too).
    public static let approvalLifetime: TimeInterval = 600

    public init() {}

    public var hasLiveReply: Bool { messages.contains { $0.live == true } }

    /// Fold in a page from `GET /api/phone/transcript`. Returns true if anything changed.
    @discardableResult
    public mutating func apply(_ page: TranscriptPage, now: Date = Date()) -> Bool {
        if page.rev < rev {                      // the history was reset on the Mac
            self = ConversationState()
        }
        var changed = false
        for entry in page.entries {
            switch entry.role {
            case "approval":
                guard let id = entry.approval, !id.isEmpty else { continue }
                let age = now.timeIntervalSince1970 - entry.at
                if age < Self.approvalLifetime, !pending.contains(where: { $0.id == id }) {
                    pending.append(Approval(id: id, prompt: entry.text, risk: entry.risk, at: Date(timeIntervalSince1970: entry.at)))
                    changed = true
                }
            case "answer":
                if let id = entry.approval, pending.contains(where: { $0.id == id }) {
                    pending.removeAll { $0.id == id }
                    changed = true
                }
            default:
                if let index = messages.firstIndex(where: { $0.id == entry.id }) {
                    if messages[index] != entry { messages[index] = entry; changed = true }
                } else {
                    messages.append(entry)
                    changed = true
                }
            }
        }
        if page.rev != rev { rev = page.rev; changed = true }
        expire(now: now)
        return changed
    }

    /// An approval that arrived on the live chat stream, ahead of the transcript.
    public mutating func addLive(_ approval: Approval) {
        if let index = pending.firstIndex(where: { $0.id == approval.id }) {
            var merged = approval
            merged.at = pending[index].at
            pending[index] = merged
        } else {
            pending.append(approval)
        }
    }

    public mutating func resolve(_ id: String) { pending.removeAll { $0.id == id } }

    mutating func expire(now: Date) {
        pending.removeAll { now.timeIntervalSince($0.at) >= Self.approvalLifetime }
    }
}
