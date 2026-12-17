import Foundation
import Testing
@testable import DourmouseKit

@Suite struct PairingTests {
    let okReply = #"{"ok":true,"device_id":"ab12cd34","token":"TOKENTOKENTOKENTOKENTOKENTOKENTOKEN123","name":"My iPhone"}"#

    @Test func codeIsNormalizedToNineDigits() {
        #expect(PairingInput.normalizedCode("123 456 789") == "123456789")
        #expect(PairingInput.normalizedCode("123-456-789") == "123456789")
        #expect(PairingInput.normalizedCode("12345678") == nil)
        #expect(PairingInput.normalizedCode("1234567890") == nil)
        #expect(PairingInput.normalizedCode("abc") == nil)
    }

    @Test func qrAndPastedFormsAreRecognised() {
        #expect(PairingInput.parse("dourmouse://pair?url=https://mac.ts.net&code=123456789")
                == PairingInput(address: "https://mac.ts.net", code: "123456789"))
        #expect(PairingInput.parse("https://mac.ts.net:8443/phone?code=123-456-789")
                == PairingInput(address: "https://mac.ts.net:8443", code: "123456789"))
        #expect(PairingInput.parse("123456789") == PairingInput(code: "123456789"))
        #expect(PairingInput.parse("100.64.1.2:8765") == PairingInput(address: "100.64.1.2:8765"))
    }

    @Test func pairingStoresTheTokenOnlyAfterTheMacAccepts() async throws {
        let store = InMemoryCredentialStore()
        let transport = StubTransport { _ in .json(okReply) }
        let creds = try await PairingService(store: store, transport: transport)
            .pair(addressText: "mac.tail1234.ts.net", codeText: "123 456 789", deviceName: "My iPhone")
        #expect(creds.deviceId == "ab12cd34")
        #expect(creds.tabId == "iphone-ab12cd34")
        #expect(try store.load() == creds)
        let sent = try #require(transport.last)
        #expect(sent.url?.absoluteString == "https://mac.tail1234.ts.net/api/phone/pair/finish")
        #expect(sent.httpMethod == "POST")
        #expect(sent.value(forHTTPHeaderField: "Authorization") == nil)   // the code is the credential, nothing else
        #expect(bodyJSON(sent)["code"] as? String == "123456789")
        #expect(bodyJSON(sent)["name"] as? String == "My iPhone")
    }

    @Test func aWrongCodeKeepsNothingAndShowsTheMacsWords() async throws {
        let store = InMemoryCredentialStore()
        let transport = StubTransport { _ in .json(#"{"ok":false,"error":"that code is wrong or has expired"}"#, status: 403) }
        await #expect(throws: APIError.http(status: 403, message: "that code is wrong or has expired")) {
            try await PairingService(store: store, transport: transport)
                .pair(addressText: "100.64.0.9", codeText: "000000000", deviceName: "x")
        }
        #expect(try store.load() == nil)
    }

    @Test func aBadCodeNeverLeavesThePhone() async throws {
        let transport = StubTransport { _ in .json(okReply) }
        await #expect(throws: APIError.invalidPairingCode) {
            try await PairingService(store: InMemoryCredentialStore(), transport: transport)
                .pair(addressText: "mac.ts.net", codeText: "123", deviceName: "x")
        }
        #expect(transport.last == nil)
    }

    @Test func aResponseWithoutATokenIsRefused() async {
        let transport = StubTransport { _ in .json(#"{"ok":true,"device_id":"a","token":""}"#) }
        let store = InMemoryCredentialStore()
        await #expect(throws: APIError.badResponse) {
            try await PairingService(store: store, transport: transport)
                .pair(addressText: "mac.ts.net", codeText: "123456789", deviceName: "x")
        }
        #expect((try? store.load()) == nil)
    }

    @Test func revokeWipesTheTokenEvenWhenTheMacIsUnreachable() async throws {
        let store = InMemoryCredentialStore(sampleCredentials)
        struct Down: Error {}
        let transport = StubTransport { _ in throw Down() }
        let confirmed = try await PairingService(store: store, transport: transport).revoke(sampleCredentials)
        #expect(!confirmed)
        #expect(try store.load() == nil)
    }

    @Test func revokeCallsUnpairWithTheDeviceToken() async throws {
        let store = InMemoryCredentialStore(sampleCredentials)
        let transport = StubTransport { _ in .json(#"{"ok":true}"#) }
        let confirmed = try await PairingService(store: store, transport: transport).revoke(sampleCredentials)
        #expect(confirmed)
        #expect(transport.last?.url?.path == "/api/phone/unpair")
        #expect(transport.last?.value(forHTTPHeaderField: "Authorization") == "Device \(sampleCredentials.token)")
        #expect(try store.load() == nil)
    }

    @Test func aTokenTheMacForgotIsDroppedHere() async throws {
        let store = InMemoryCredentialStore(sampleCredentials)
        let transport = StubTransport { _ in .json("{}", status: 401) }
        let still = try await PairingService(store: store, transport: transport).stillPaired(sampleCredentials)
        #expect(!still)
        #expect(try store.load() == nil)
    }

    @Test func aPairedPhoneIsKept() async throws {
        let store = InMemoryCredentialStore(sampleCredentials)
        let transport = StubTransport { _ in .json(#"{"ok":true,"device":{"id":"ab12cd34","name":"iPhone 16","passkey":false}}"#) }
        #expect(try await PairingService(store: store, transport: transport).stillPaired(sampleCredentials))
        #expect(try store.load() == sampleCredentials)
    }

    @Test func credentialsRoundTripThroughJSON() throws {
        let data = try JSONEncoder().encode(sampleCredentials)
        #expect(try JSONDecoder().decode(DeviceCredentials.self, from: data) == sampleCredentials)
    }
}
