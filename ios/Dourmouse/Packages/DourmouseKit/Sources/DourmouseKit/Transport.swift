import Foundation

/// The one seam between the client and the network, so tests can answer without a server.
public protocol HTTPTransport: Sendable {
    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse)
    /// Response head first, then the body line by line (for the chat stream).
    func stream(_ request: URLRequest) async throws -> (HTTPURLResponse, AsyncThrowingStream<String, Error>)
}

public struct URLSessionTransport: HTTPTransport {
    private let session: URLSession

    public init(session: URLSession = URLSessionTransport.makeSession()) { self.session = session }

    /// No cookies, no cache: every call carries its own device token and nothing is kept on disk.
    public static func makeSession() -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.waitsForConnectivity = false
        config.timeoutIntervalForRequest = 30
        return URLSession(configuration: config)
    }

    public func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw APIError.badResponse }
        return (data, http)
    }

    public func stream(_ request: URLRequest) async throws -> (HTTPURLResponse, AsyncThrowingStream<String, Error>) {
        let (bytes, response) = try await session.bytes(for: request)
        guard let http = response as? HTTPURLResponse else { throw APIError.badResponse }
        let lines = AsyncThrowingStream<String, Error> { continuation in
            let task = Task {
                do {
                    for try await line in bytes.lines { continuation.yield(line) }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
        return (http, lines)
    }
}

public enum APIError: Error, Equatable, LocalizedError {
    /// 401: the Mac no longer knows this token (revoked or unpaired), or the Mac wants an unlock this app cannot give.
    case unauthorized
    case http(status: Int, message: String)
    case badResponse
    case unreachable(String)
    case invalidPairingCode

    public var errorDescription: String? {
        switch self {
        case .unauthorized: return "This iPhone is no longer paired. Pair it again."
        case .http(_, let message): return message
        case .badResponse: return "Dourmouse sent something unexpected."
        case .unreachable: return "Could not reach Dourmouse. Is Tailscale on?"
        case .invalidPairingCode: return "The code is 9 digits."
        }
    }
}
