import Foundation
import Testing
@testable import DourmouseKit

@Suite struct RoutesTests {
    /// Copy of `ALLOWED` in dourmouse/phone/access.py, plus the one route a phone may call with no token.
    static let macAllows: Set<Route> = [
        Route("POST", "/api/chat"), Route("POST", "/api/confirm"), Route("GET", "/api/speech"), Route("POST", "/api/speech"),
        Route("GET", "/api/os/today"), Route("GET", "/api/phone/me"), Route("GET", "/api/phone/transcript"),
        Route("POST", "/api/phone/look"), Route("POST", "/api/phone/unpair"), Route("GET", "/api/attention"),
        Route("GET", "/api/confirm/details"), Route("POST", "/api/attention/dismiss"),
        Route("POST", "/api/phone/passkey/begin"), Route("POST", "/api/phone/passkey/register"),
        Route("POST", "/api/phone/passkey/login"), Route("POST", "/api/phone/lock"),
        Route("POST", "/api/phone/pair/finish"),
    ]

    @Test func theAppOnlyCallsRoutesTheMacOpensToAPhone() {
        for route in Routes.all { #expect(Self.macAllows.contains(route), "\(route.method) \(route.path)") }
    }

    @Test func thereIsNoWayToTradeOrOrder() {
        let banned = ["trade", "order", "trading", "t212", "broker", "buy", "sell", "position", "invest", "pay", "transfer"]
        for route in Routes.all {
            for word in banned { #expect(!route.path.lowercased().contains(word), "\(route.path) contains \(word)") }
        }
    }

    @Test func everyRouteIsBuiltOnTheServerAddressOnly() {
        let client = DourmouseClient(credentials: sampleCredentials, transport: StubTransport { _ in .json("{}") })
        for route in Routes.all {
            let req = client.request(route)
            #expect(req.url?.host == "mac.tail1234.ts.net")
            #expect(req.httpMethod == route.method)
        }
    }
}
