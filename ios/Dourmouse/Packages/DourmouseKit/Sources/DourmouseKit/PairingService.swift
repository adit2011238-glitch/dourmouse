import Foundation

/// Pair, remember, forget. Holds the rules that decide whether this phone has a usable token.
public struct PairingService: Sendable {
    public let store: CredentialStore
    public let transport: HTTPTransport

    public init(store: CredentialStore, transport: HTTPTransport = URLSessionTransport()) {
        self.store = store
        self.transport = transport
    }

    /// Validates the address and code, asks the Mac, and keeps the token only after the Mac accepts it.
    public func pair(addressText: String, codeText: String, deviceName: String) async throws -> DeviceCredentials {
        let address = try ServerAddress.parse(addressText)
        guard PairingInput.normalizedCode(codeText) != nil else { throw APIError.invalidPairingCode }
        let name = deviceName.trimmingCharacters(in: .whitespacesAndNewlines)
        let client = DourmouseClient(address: address, transport: transport)
        let credentials = try await client.pair(code: codeText, name: name.isEmpty ? "iPhone" : String(name.prefix(40)))
        try store.save(credentials)
        return credentials
    }

    public func current() throws -> DeviceCredentials? { try store.load() }

    public func client(for credentials: DeviceCredentials) -> DourmouseClient {
        DourmouseClient(credentials: credentials, transport: transport)
    }

    /// Ask the Mac to forget this phone, then forget the token here. The token is wiped even when the Mac cannot be
    /// reached, so a lost connection never leaves a working token behind; the Mac side can then be revoked from the
    /// Mac. Returns whether the Mac confirmed.
    @discardableResult
    public func revoke(_ credentials: DeviceCredentials) async throws -> Bool {
        var confirmed = true
        do { try await client(for: credentials).unpair() }
        catch APIError.unauthorized { confirmed = true }   // already unpaired on the Mac
        catch { confirmed = false }
        try store.clear()
        return confirmed
    }

    /// Checks that the Mac still knows this phone. When it does not, the stored token is dropped.
    public func stillPaired(_ credentials: DeviceCredentials) async throws -> Bool {
        do {
            let device = try await client(for: credentials).me()
            if device == nil { try store.clear() }
            return device != nil
        } catch APIError.unauthorized {
            try store.clear()
            return false
        }
    }
}
