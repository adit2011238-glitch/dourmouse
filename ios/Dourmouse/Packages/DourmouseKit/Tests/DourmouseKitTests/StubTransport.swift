import Foundation
@testable import DourmouseKit

/// A transport that answers from a closure and remembers what it was asked.
final class StubTransport: HTTPTransport, @unchecked Sendable {
    struct Reply {
        var status = 200
        var body = Data()
        var lines: [String] = []
        static func json(_ text: String, status: Int = 200) -> Reply { Reply(status: status, body: Data(text.utf8)) }
    }

    private let lock = NSLock()
    private(set) var requests: [URLRequest] = []
    var handler: @Sendable (URLRequest) throws -> Reply

    init(_ handler: @escaping @Sendable (URLRequest) throws -> Reply) { self.handler = handler }

    private func record(_ request: URLRequest) { lock.withLock { requests.append(request) } }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        record(request)
        let reply = try handler(request)
        return (reply.body, HTTPURLResponse(url: request.url!, statusCode: reply.status, httpVersion: nil, headerFields: nil)!)
    }

    func stream(_ request: URLRequest) async throws -> (HTTPURLResponse, AsyncThrowingStream<String, Error>) {
        record(request)
        let reply = try handler(request)
        let head = HTTPURLResponse(url: request.url!, statusCode: reply.status, httpVersion: nil, headerFields: nil)!
        let lines = reply.lines.isEmpty ? [String(decoding: reply.body, as: UTF8.self)] : reply.lines
        return (head, AsyncThrowingStream { c in lines.forEach { c.yield($0) }; c.finish() })
    }

    var last: URLRequest? { lock.withLock { requests.last } }
}

func bodyJSON(_ request: URLRequest) -> [String: Any] {
    (request.httpBody.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]) ?? [:]
}

let sampleCredentials = DeviceCredentials(address: try! ServerAddress.parse("https://mac.tail1234.ts.net"),
                                          deviceId: "ab12cd34", token: String(repeating: "t", count: 43), name: "iPhone 16")
