import Foundation
import Testing
@testable import DourmouseKit

@Suite struct ClientTests {
    func client(_ transport: StubTransport) -> DourmouseClient { DourmouseClient(credentials: sampleCredentials, transport: transport) }

    @Test func everyCallCarriesTheDeviceToken() async throws {
        let transport = StubTransport { _ in .json(#"{"ok":true,"entries":[],"rev":0}"#) }
        _ = try await client(transport).transcript(since: 7)
        let sent = try #require(transport.last)
        #expect(sent.value(forHTTPHeaderField: "Authorization") == "Device \(sampleCredentials.token)")
        #expect(sent.url?.absoluteString == "https://mac.tail1234.ts.net/api/phone/transcript?since=7")
        #expect(sent.value(forHTTPHeaderField: "X-Unlock") == nil)
    }

    @Test func a401MeansPairAgain() async {
        let transport = StubTransport { _ in .json(#"{"error":"nope"}"#, status: 401) }
        await #expect(throws: APIError.unauthorized) { try await client(transport).today() }
    }

    @Test func serverMessagesAreShownVerbatim() async {
        let transport = StubTransport { _ in .json(#"{"ok":false,"error":"one photo at a time, wait a moment"}"#, status: 429) }
        await #expect(throws: APIError.http(status: 429, message: "one photo at a time, wait a moment")) {
            try await client(transport).look(jpeg: Data([1, 2, 3]), question: "?")
        }
    }

    @Test func confirmSendsTheIdTheAnswerAndThisPhonesTab() async throws {
        let transport = StubTransport { _ in .json(#"{"ok":true}"#) }
        try await client(transport).confirm("confirm-3", approved: true)
        let body = bodyJSON(try #require(transport.last))
        #expect(body["id"] as? String == "confirm-3")
        #expect(body["approved"] as? Bool == true)
        #expect(body["tab_id"] as? String == "iphone-ab12cd34")
        #expect(transport.last?.url?.path == "/api/confirm")
    }

    @Test func lookSendsBase64AndTheQuestion() async throws {
        let transport = StubTransport { _ in .json(#"{"ok":true,"answer":"A cat."}"#) }
        let answer = try await client(transport).look(jpeg: Data([0xFF, 0xD8, 0xFF]), question: "What is this?")
        #expect(answer == "A cat.")
        let body = bodyJSON(try #require(transport.last))
        #expect(body["photo_b64"] as? String == Data([0xFF, 0xD8, 0xFF]).base64EncodedString())
        #expect(body["question"] as? String == "What is this?")
    }

    @Test func chatSendsTheHintedPromptOnThisPhonesTab() async throws {
        let transport = StubTransport { _ in
            StubTransport.Reply(lines: [
                #"data: {"type":"assistant_delta","text":"Hel"}"#, "",
                #"data: {"type":"assistant_delta","text":"lo"}"#,
                #"data: {"type":"done","final_text":"Hello"}"#])
        }
        var events: [ChatEvent] = []
        for try await e in client(transport).chat("open my mail", target: .mac, spoken: true) { events.append(e) }
        #expect(events == [.delta("Hel"), .delta("lo"), .done("Hello")])
        let body = bodyJSON(try #require(transport.last))
        #expect(body["prompt"] as? String == "(Use the Mac for this.) open my mail")
        #expect(body["tab_id"] as? String == "iphone-ab12cd34")
        #expect(body["voice"] as? Bool == true)
    }

    @Test func bothMeansNoHint() {
        #expect(DeviceTarget.both.hinted("hi") == "hi")
        #expect(DeviceTarget.oneplus.hinted("hi") == "(Use the OnePlus for this.) hi")
    }

    @Test func chatFailureCarriesTheMacsReason() async {
        let transport = StubTransport { _ in
            StubTransport.Reply(status: 403, lines: [#"{"error":"that conversation belongs to another phone"}"#])
        }
        await #expect(throws: APIError.http(status: 403, message: "that conversation belongs to another phone")) {
            for try await _ in client(transport).chat("x") {}
        }
    }

    @Test func stopEverythingSendsThePlainStopRequest() async throws {
        let transport = StubTransport { _ in StubTransport.Reply(lines: [#"data: {"type":"done","final_text":"Stopped."}"#]) }
        try await client(transport).stopEverything()
        #expect(bodyJSON(try #require(transport.last))["prompt"] as? String == DourmouseClient.stopPrompt)
    }

    @Test func confirmationEventBecomesAnApproval() throws {
        let line = #"data: {"type":"confirmation_requested","id":"confirm-1","prompt":"Send this email?","tool":"send_mail","risk":"high","details_id":"d1"}"#
        guard case .approval(let a)? = ChatEvent.parse(line: line) else { Issue.record("not an approval"); return }
        #expect(a.id == "confirm-1")
        #expect(a.prompt == "Send this email?")
        #expect(a.risk == "high")
        #expect(a.tool == "send_mail")
        #expect(a.detailsId == "d1")
    }

    @Test func nonDataLinesAreIgnored() {
        #expect(ChatEvent.parse(line: ": keepalive") == nil)
        #expect(ChatEvent.parse(line: "") == nil)
        #expect(ChatEvent.parse(line: "data: not json") == nil)
    }
}
