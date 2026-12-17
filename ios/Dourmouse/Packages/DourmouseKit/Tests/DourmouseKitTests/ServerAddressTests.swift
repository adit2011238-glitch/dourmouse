import Testing
@testable import DourmouseKit

@Suite struct ServerAddressTests {
    @Test func tailnetNameDefaultsToHTTPS() throws {
        #expect(try ServerAddress.parse("mac.tail1234.ts.net").url.absoluteString == "https://mac.tail1234.ts.net")
    }

    @Test func tailnetIPDefaultsToHTTPOnThePort() throws {
        #expect(try ServerAddress.parse("100.101.102.103").url.absoluteString == "http://100.101.102.103:8765")
        #expect(try ServerAddress.parse("100.101.102.103:9000").url.absoluteString == "http://100.101.102.103:9000")
    }

    @Test func pathAndQueryAreDropped() throws {
        #expect(try ServerAddress.parse("http://100.64.0.1:8765/login?x=1").url.absoluteString == "http://100.64.0.1:8765")
        #expect(try ServerAddress.parse("https://Mac.Tail.TS.net/phone").url.absoluteString == "https://mac.tail.ts.net")
    }

    @Test func plainHTTPOutsideTheTailnetIsRefused() {
        #expect(throws: ServerAddress.Failure.insecureHost("192.168.1.5")) { try ServerAddress.parse("192.168.1.5") }
        #expect(throws: ServerAddress.Failure.insecureHost("example.com")) { try ServerAddress.parse("http://example.com") }
        #expect(throws: ServerAddress.Failure.insecureHost("100.200.0.1")) { try ServerAddress.parse("100.200.0.1") }   // not CGNAT
        #expect(throws: ServerAddress.Failure.insecureHost("evil.ts.net.example.com")) { try ServerAddress.parse("http://evil.ts.net.example.com") }
    }

    @Test func httpsToAnyNameIsAllowed() throws {
        #expect(try ServerAddress.parse("https://dourmouse.example.com").display == "dourmouse.example.com")
    }

    @Test func junkIsRefused() {
        #expect(throws: ServerAddress.Failure.empty) { try ServerAddress.parse("  ") }
        #expect(throws: ServerAddress.Failure.notAnAddress) { try ServerAddress.parse("ftp://100.64.0.1") }
    }

    @Test func tailnetRange() {
        #expect(ServerAddress.isTailnetIPv4("100.64.0.0"))
        #expect(ServerAddress.isTailnetIPv4("100.127.255.255"))
        #expect(!ServerAddress.isTailnetIPv4("100.128.0.0"))
        #expect(!ServerAddress.isTailnetIPv4("100.63.0.0"))
        #expect(!ServerAddress.isTailnetIPv4("10.0.0.1"))
    }
}
