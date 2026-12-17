import Foundation
import Security

/// What the phone keeps after pairing. The token is shown by the Mac once and is stored only here.
public struct DeviceCredentials: Codable, Equatable, Sendable {
    public var address: ServerAddress
    public var deviceId: String
    public var token: String
    public var name: String

    public init(address: ServerAddress, deviceId: String, token: String, name: String) {
        self.address = address
        self.deviceId = deviceId
        self.token = token
        self.name = name
    }

    /// The chat tab the Mac keeps this phone's conversation under.
    public var tabId: String { "iphone-\(deviceId)" }
}

public protocol CredentialStore: Sendable {
    func load() throws -> DeviceCredentials?
    func save(_ credentials: DeviceCredentials) throws
    func clear() throws
}

/// Keychain storage, this device only, readable only while the phone is unlocked. Never synced to iCloud.
public struct KeychainCredentialStore: CredentialStore {
    public let service: String
    public let account: String

    public init(service: String = "dev.dourmouse.phone", account: String = "device") {
        self.service = service
        self.account = account
    }

    public struct KeychainError: Error, Equatable, LocalizedError {
        public let status: OSStatus
        public var errorDescription: String? { "Keychain error \(status)." }
    }

    func baseQuery() -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account,
         kSecAttrSynchronizable as String: false]
    }

    public func load() throws -> DeviceCredentials? {
        var query = baseQuery()
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &out)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = out as? Data else { throw KeychainError(status: status) }
        return try JSONDecoder().decode(DeviceCredentials.self, from: data)
    }

    public func save(_ credentials: DeviceCredentials) throws {
        let data = try JSONEncoder().encode(credentials)
        var attributes = baseQuery()
        attributes[kSecValueData as String] = data
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        var status = SecItemAdd(attributes as CFDictionary, nil)
        if status == errSecDuplicateItem {
            status = SecItemUpdate(baseQuery() as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        }
        guard status == errSecSuccess else { throw KeychainError(status: status) }
    }

    public func clear() throws {
        let status = SecItemDelete(baseQuery() as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw KeychainError(status: status) }
    }
}

/// For tests and previews.
public final class InMemoryCredentialStore: CredentialStore, @unchecked Sendable {
    private let lock = NSLock()
    private var value: DeviceCredentials?

    public init(_ value: DeviceCredentials? = nil) { self.value = value }

    public func load() throws -> DeviceCredentials? { lock.withLock { value } }
    public func save(_ credentials: DeviceCredentials) throws { lock.withLock { value = credentials } }
    public func clear() throws { lock.withLock { value = nil } }
}
