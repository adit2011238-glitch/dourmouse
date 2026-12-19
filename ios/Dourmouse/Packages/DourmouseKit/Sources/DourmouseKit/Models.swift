import Foundation

/// A string that the server may send as a number.
public struct FlexibleString: Decodable, Hashable, Sendable, CustomStringConvertible {
    public let value: String
    public var description: String { value }
    public init(_ value: String) { self.value = value }
    public init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let s = try? c.decode(String.self) { value = s }
        else if let i = try? c.decode(Int.self) { value = String(i) }
        else if let d = try? c.decode(Double.self) { value = String(d) }
        else { value = "" }
    }
}

public struct PairResponse: Decodable, Sendable {
    public let deviceId: String
    public let token: String
    public let name: String?
    enum CodingKeys: String, CodingKey { case deviceId = "device_id", token, name }
}

public struct DeviceInfo: Decodable, Equatable, Sendable {
    public let id: String
    public let name: String?
    public let passkey: Bool?
}

struct MeResponse: Decodable { let device: DeviceInfo? }

public struct TranscriptEntry: Decodable, Identifiable, Equatable, Sendable {
    public let id: String
    public let at: Double
    public let role: String      // me | ai | approval | answer
    public let text: String
    public let via: String?
    public let target: String?
    public let rev: Int?
    public let live: Bool?
    public let approval: String?
    public let risk: String?
}

public struct TranscriptPage: Decodable, Sendable {
    public let entries: [TranscriptEntry]
    public let rev: Int
    public init(entries: [TranscriptEntry], rev: Int) { self.entries = entries; self.rev = rev }
}

/// A thing Dourmouse wants to do and is waiting on you for.
public struct Approval: Identifiable, Equatable, Sendable {
    public let id: String
    public var prompt: String
    public var risk: String?
    public var tool: String?
    public var detailsId: String?
    public var at: Date

    public init(id: String, prompt: String, risk: String? = nil, tool: String? = nil, detailsId: String? = nil, at: Date = Date()) {
        self.id = id; self.prompt = prompt; self.risk = risk; self.tool = tool; self.detailsId = detailsId; self.at = at
    }
}

public struct ConfirmDetails: Decodable, Sendable {
    public let tool: String?
    public let arguments: String?
    public let text: String?

    public var readable: String { arguments ?? text ?? "" }
}

// MARK: Today board

public struct TodayBoard: Decodable, Sendable {
    public struct Greeting: Decodable, Sendable { public let part: String?; public let date: String?; public let name: String? }
    public struct Need: Decodable, Identifiable, Sendable {
        public let kind: String?
        public let key: FlexibleString?
        public let title: String
        public let owner: String?
        public let note: String?
        public var id: String { "\(kind ?? "")-\(key?.value ?? title)" }
        enum CodingKeys: String, CodingKey { case kind, key = "id", title, owner, note }
    }
    public struct Card: Decodable, Identifiable, Sendable {
        public let key: String
        public let title: String
        public let state: String?
        public let number: Double?
        public let line: String?
        public var id: String { key }
    }
    public struct Agent: Decodable, Identifiable, Sendable {
        public let id: String
        public let name: String
        public let initials: String?
        public let status: String?
    }
    public struct Office: Decodable, Sendable {
        public struct Line: Decodable, Sendable { public let agent: String?; public let text: String? }
        public let agents: [Agent]?
        public let line: Line?
    }

    public let greeting: Greeting?
    public let needsYou: [Need]
    public let needsTotal: Int?
    public let strip: [Card]
    public let office: Office?

    enum CodingKeys: String, CodingKey { case greeting, needsYou = "needs_you", needsTotal = "needs_total", strip, office }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        greeting = try? c.decode(Greeting.self, forKey: .greeting)
        needsYou = (try? c.decode([Need].self, forKey: .needsYou)) ?? []
        needsTotal = try? c.decode(Int.self, forKey: .needsTotal)
        strip = (try? c.decode([Card].self, forKey: .strip)) ?? []
        office = try? c.decode(Office.self, forKey: .office)
    }
}

// MARK: Device hint

/// Which device the owner wants a request aimed at. A hint only: it becomes a sentence in front of the request, the
/// same one the Home Screen page sent, and the Mac strips it again in the shared conversation.
public enum DeviceTarget: String, CaseIterable, Identifiable, Sendable {
    case both = "Both", mac = "Mac", oneplus = "OnePlus"
    public var id: String { rawValue }

    public func hinted(_ prompt: String) -> String {
        self == .both ? prompt : "(Use the \(rawValue) for this.) \(prompt)"
    }
}
