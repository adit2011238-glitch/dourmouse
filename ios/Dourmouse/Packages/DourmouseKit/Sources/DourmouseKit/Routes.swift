import Foundation

/// A method and a path on the Mac server.
public struct Route: Hashable, Sendable {
    public let method: String
    public let path: String
    public init(_ method: String, _ path: String) { self.method = method; self.path = path }
}

/// Every route this app is able to call, in one place. The Mac only opens a fixed list to a paired phone
/// (`dourmouse/phone/access.py`); the tests check this list against it. There is deliberately no route here for
/// trading, orders or accounts: the phone can watch, never act on money.
public enum Routes {
    public static let pairFinish = Route("POST", "/api/phone/pair/finish")
    public static let me = Route("GET", "/api/phone/me")
    public static let unpair = Route("POST", "/api/phone/unpair")
    public static let transcript = Route("GET", "/api/phone/transcript")
    public static let look = Route("POST", "/api/phone/look")
    public static let chat = Route("POST", "/api/chat")
    public static let confirm = Route("POST", "/api/confirm")
    public static let confirmDetails = Route("GET", "/api/confirm/details")
    public static let today = Route("GET", "/api/os/today")

    public static let all: [Route] = [pairFinish, me, unpair, transcript, look, chat, confirm, confirmDetails, today]
}
