import Foundation

/// What a pairing QR code or pasted text can carry: the Mac's address, the 9 digit code, or both.
public struct PairingInput: Equatable, Sendable {
    public var address: String?
    public var code: String?

    public init(address: String? = nil, code: String? = nil) { self.address = address; self.code = code }

    /// Accepts `dourmouse://pair?url=https://mac.ts.net&code=123456789`,
    /// `https://mac.ts.net/phone?code=123456789`, a bare 9 digit code (spaces and dashes allowed), or an address.
    public static func parse(_ raw: String) -> PairingInput {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if let parts = URLComponents(string: text), let scheme = parts.scheme?.lowercased() {
            let items = Dictionary(parts.queryItems?.compactMap { item in item.value.map { (item.name.lowercased(), $0) } } ?? [],
                                   uniquingKeysWith: { first, _ in first })
            let code = items["code"].flatMap(normalizedCode)
            if scheme == "dourmouse" {
                return PairingInput(address: items["url"] ?? items["host"], code: code)
            }
            if scheme == "http" || scheme == "https", let host = parts.host {
                var origin = "\(scheme)://\(host)"
                if let port = parts.port { origin += ":\(port)" }
                return PairingInput(address: origin, code: code)
            }
        }
        if let code = normalizedCode(text) { return PairingInput(code: code) }
        return PairingInput(address: text.isEmpty ? nil : text)
    }

    /// The code as 9 digits, or nil if it is not one.
    public static func normalizedCode(_ raw: String) -> String? {
        let digits = raw.filter(\.isNumber)
        return digits.count == 9 && digits.allSatisfy(\.isASCII) ? digits : nil
    }
}
