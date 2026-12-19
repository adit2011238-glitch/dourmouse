import Foundation

/// Talks to the Dourmouse Mac server as one paired phone. Every call carries `Authorization: Device <token>`.
public struct DourmouseClient: Sendable {
    public static let stopPrompt = "Stop everything you are doing right now."

    public let address: ServerAddress
    public let credentials: DeviceCredentials?
    private let transport: HTTPTransport

    public init(address: ServerAddress, credentials: DeviceCredentials? = nil, transport: HTTPTransport = URLSessionTransport()) {
        self.address = address
        self.credentials = credentials
        self.transport = transport
    }

    public init(credentials: DeviceCredentials, transport: HTTPTransport = URLSessionTransport()) {
        self.init(address: credentials.address, credentials: credentials, transport: transport)
    }

    // MARK: Requests

    func request(_ route: Route, query: [URLQueryItem] = [], body: Data? = nil, contentType: String? = "application/json",
                 timeout: TimeInterval = 20, authorized: Bool = true) -> URLRequest {
        var req = URLRequest(url: address.appending(path: route.path, query: query))
        req.httpMethod = route.method
        req.timeoutInterval = timeout
        req.cachePolicy = .reloadIgnoringLocalCacheData
        if authorized, let token = credentials?.token { req.setValue("Device \(token)", forHTTPHeaderField: "Authorization") }
        if let body {
            req.httpBody = body
            if let contentType { req.setValue(contentType, forHTTPHeaderField: "Content-Type") }
        }
        return req
    }

    static func json(_ object: [String: Any]) -> Data { (try? JSONSerialization.data(withJSONObject: object)) ?? Data() }

    private func perform(_ req: URLRequest) async throws -> Data {
        let data: Data, http: HTTPURLResponse
        do { (data, http) = try await transport.send(req) }
        catch let error as APIError { throw error }
        catch { throw APIError.unreachable(error.localizedDescription) }
        try Self.check(http, body: data)
        return data
    }

    static func check(_ http: HTTPURLResponse, body: Data) throws {
        guard !(200..<300).contains(http.statusCode) else { return }
        if http.statusCode == 401 { throw APIError.unauthorized }
        let message = (try? JSONSerialization.jsonObject(with: body) as? [String: Any])?["error"] as? String
        throw APIError.http(status: http.statusCode, message: message ?? "Dourmouse answered \(http.statusCode).")
    }

    private func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        do { return try JSONDecoder().decode(type, from: data) } catch { throw APIError.badResponse }
    }

    // MARK: Pairing (no token yet: the one-time code is the credential)

    /// Trades the 9 digit code shown on the Mac for this phone's token.
    public func pair(code: String, name: String) async throws -> DeviceCredentials {
        guard let digits = PairingInput.normalizedCode(code) else { throw APIError.invalidPairingCode }
        let body = Self.json(["code": digits, "name": name])
        let data = try await perform(request(Routes.pairFinish, body: body, authorized: false))
        let done = try decode(PairResponse.self, from: data)
        guard !done.token.isEmpty, !done.deviceId.isEmpty else { throw APIError.badResponse }
        return DeviceCredentials(address: address, deviceId: done.deviceId, token: done.token, name: done.name ?? name)
    }

    // MARK: Phone

    /// nil when the Mac no longer lists this phone as paired.
    public func me() async throws -> DeviceInfo? {
        try decode(MeResponse.self, from: try await perform(request(Routes.me))).device
    }

    /// This phone leaves. The token stops working at once.
    public func unpair() async throws {
        _ = try await perform(request(Routes.unpair, body: Self.json([:])))
    }

    public func transcript(since rev: Int) async throws -> TranscriptPage {
        let data = try await perform(request(Routes.transcript, query: [URLQueryItem(name: "since", value: String(rev))]))
        return try decode(TranscriptPage.self, from: data)
    }

    public func today() async throws -> TodayBoard {
        try decode(TodayBoard.self, from: try await perform(request(Routes.today, timeout: 30)))
    }

    // MARK: Approvals

    public func confirm(_ approvalId: String, approved: Bool) async throws {
        guard let tab = credentials?.tabId else { throw APIError.unauthorized }
        let body = Self.json(["id": approvalId, "approved": approved, "tab_id": tab])
        _ = try await perform(request(Routes.confirm, body: body))
    }

    public func confirmDetails(_ detailsId: String) async throws -> ConfirmDetails {
        let data = try await perform(request(Routes.confirmDetails, query: [URLQueryItem(name: "details_id", value: detailsId)]))
        return try decode(ConfirmDetails.self, from: data)
    }

    // MARK: Chat

    /// Sends one request and streams what comes back. The Mac keeps the turn in this phone's shared conversation, so
    /// the stream is for live feel; the transcript is the record.
    public func chat(_ prompt: String, target: DeviceTarget = .both, spoken: Bool = false) -> AsyncThrowingStream<ChatEvent, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    guard let tab = credentials?.tabId else { throw APIError.unauthorized }
                    let body = Self.json(["prompt": target.hinted(prompt), "voice": spoken, "tab_id": tab, "screen": "HOME"])
                    let req = request(Routes.chat, body: body, timeout: 900)
                    let head: HTTPURLResponse, lines: AsyncThrowingStream<String, Error>
                    do { (head, lines) = try await transport.stream(req) }
                    catch let error as APIError { throw error }
                    catch { throw APIError.unreachable(error.localizedDescription) }
                    guard (200..<300).contains(head.statusCode) else {
                        var text = ""
                        for try await line in lines where text.count < 2000 { text += line }
                        try Self.check(head, body: Data(text.utf8))
                        return
                    }
                    for try await line in lines {
                        if let event = ChatEvent.parse(line: line) { continuation.yield(event) }
                    }
                    continuation.finish()
                } catch is CancellationError {
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    /// The big red button: the same plain request the Home Screen page sent. There is no separate stop route on the
    /// Mac for a phone, so this asks Dourmouse to stop, and approvals can still be denied one by one.
    public func stopEverything() async throws {
        for try await _ in chat(Self.stopPrompt) {}
    }

    // MARK: Camera

    /// A photo and a question; Dourmouse answers in plain words.
    public func look(jpeg: Data, question: String) async throws -> String {
        let body = Self.json(["photo_b64": jpeg.base64EncodedString(), "question": question])
        let data = try await perform(request(Routes.look, body: body, timeout: 120))
        let answer = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["answer"] as? String
        guard let answer else { throw APIError.badResponse }
        return answer
    }
}
