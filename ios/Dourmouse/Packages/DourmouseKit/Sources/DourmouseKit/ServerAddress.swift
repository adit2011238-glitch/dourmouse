import Foundation

/// Where the Dourmouse Mac server is. Plain http is accepted only for addresses on the owner's tailnet (or this
/// device, for the simulator), so a typo can never send the pairing token across an open network.
public struct ServerAddress: Equatable, Hashable, Codable, Sendable {
    public let url: URL

    public static let defaultPort = 8765

    public enum Failure: Error, Equatable, LocalizedError {
        case empty
        case notAnAddress
        case insecureHost(String)

        public var errorDescription: String? {
            switch self {
            case .empty: return "Enter the address of your Mac."
            case .notAnAddress: return "That is not an address."
            case .insecureHost(let host):
                return "\(host) is not a Tailscale address. Use the https .ts.net name or the 100.x address of your Mac."
            }
        }
    }

    public init(url: URL) { self.url = url }

    /// Accepts `https://mac.tailnet.ts.net`, `mac.tailnet.ts.net`, `100.101.102.103`, `100.101.102.103:8765`,
    /// `http://100.101.102.103:8765/login` (path and query are dropped).
    public static func parse(_ raw: String) throws -> ServerAddress {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { throw Failure.empty }
        if !text.contains("://") {
            let bare = text.split(separator: "/", maxSplits: 1).first.map(String.init) ?? text
            let host = bare.split(separator: ":", maxSplits: 1).first.map(String.init) ?? bare
            text = (isIPv4(host) ? "http://" : "https://") + text
        }
        guard var parts = URLComponents(string: text), let host = parts.host?.lowercased(), !host.isEmpty else {
            throw Failure.notAnAddress
        }
        guard let scheme = parts.scheme?.lowercased(), scheme == "https" || scheme == "http" else {
            throw Failure.notAnAddress
        }
        if scheme == "http" && !isTailnetOrLocal(host) { throw Failure.insecureHost(host) }
        if scheme == "http" && parts.port == nil { parts.port = defaultPort }
        parts.scheme = scheme
        parts.host = host
        parts.path = ""
        parts.query = nil
        parts.fragment = nil
        parts.user = nil
        parts.password = nil
        guard let url = parts.url else { throw Failure.notAnAddress }
        return ServerAddress(url: url)
    }

    /// 100.64.0.0/10, the range Tailscale hands out.
    public static func isTailnetIPv4(_ host: String) -> Bool {
        guard let octets = ipv4Octets(host) else { return false }
        return octets[0] == 100 && (64...127).contains(octets[1])
    }

    public static func isTailnetOrLocal(_ host: String) -> Bool {
        let h = host.lowercased()
        return isTailnetIPv4(h) || h == "ts.net" || h.hasSuffix(".ts.net") || h == "localhost" || h == "127.0.0.1" || h == "::1"
    }

    static func isIPv4(_ host: String) -> Bool { ipv4Octets(host) != nil }

    static func ipv4Octets(_ host: String) -> [Int]? {
        let pieces = host.split(separator: ".", omittingEmptySubsequences: false)
        guard pieces.count == 4 else { return nil }
        let nums = pieces.compactMap { Int($0) }
        guard nums.count == 4, nums.allSatisfy({ (0...255).contains($0) }) else { return nil }
        return nums
    }

    public func appending(path: String, query: [URLQueryItem] = []) -> URL {
        var parts = URLComponents(url: url, resolvingAgainstBaseURL: false)!
        parts.path = path
        parts.queryItems = query.isEmpty ? nil : query
        return parts.url!
    }

    public var display: String { url.host ?? url.absoluteString }
}
