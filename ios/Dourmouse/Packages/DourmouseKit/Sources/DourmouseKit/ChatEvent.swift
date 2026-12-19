import Foundation

/// One line of the `/api/chat` stream, which is server-sent events: `data: {json}`.
public enum ChatEvent: Equatable, Sendable {
    case delta(String)
    case fullText(String)
    case approval(Approval)
    case approvalResolved(id: String)
    case done(String)
    case failed(String)
    case other(String)

    /// nil for anything that is not a `data:` line (blank lines, comments, `event:` names).
    public static func parse(line: String) -> ChatEvent? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        guard trimmed.hasPrefix("data:") else { return nil }
        let payload = trimmed.dropFirst(5).trimmingCharacters(in: .whitespaces)
        guard let data = payload.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = object["type"] as? String else { return nil }
        func s(_ key: String) -> String? { object[key] as? String }
        switch type {
        case "assistant_delta":
            return s("text").map(ChatEvent.delta) ?? .other(type)
        case "assistant_text":
            return s("text").map(ChatEvent.fullText) ?? .other(type)
        case "confirmation_requested":
            guard let id = s("id") else { return .other(type) }
            return .approval(Approval(id: id, prompt: s("prompt") ?? "Dourmouse wants to do something.",
                                      risk: s("risk"), tool: s("tool"), detailsId: s("details_id")))
        case "confirmation_resolved":
            return .approvalResolved(id: s("id") ?? "")
        case "done":
            return .done(s("final_text") ?? "")
        case "error":
            return .failed(s("message") ?? "Something went wrong.")
        default:
            return .other(type)
        }
    }
}
