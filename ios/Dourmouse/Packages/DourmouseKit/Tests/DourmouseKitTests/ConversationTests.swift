import Foundation
import Testing
@testable import DourmouseKit

@Suite struct ConversationTests {
    let now = Date(timeIntervalSince1970: 1_800_000_000)

    func entry(_ id: String, _ role: String, _ text: String, rev: Int, at: Double? = nil, approval: String? = nil,
               live: Bool? = nil, risk: String? = nil) -> TranscriptEntry {
        let json: [String: Any?] = ["id": id, "at": at ?? now.timeIntervalSince1970 - 5, "role": role, "text": text,
                                    "rev": rev, "approval": approval, "live": live, "risk": risk]
        let data = try! JSONSerialization.data(withJSONObject: json.compactMapValues { $0 })
        return try! JSONDecoder().decode(TranscriptEntry.self, from: data)
    }

    func page(_ entries: [TranscriptEntry], rev: Int) -> TranscriptPage { TranscriptPage(entries: entries, rev: rev) }

    @Test func messagesAreKeptAndAGrowingReplyIsUpdatedInPlace() {
        var state = ConversationState()
        state.apply(page([entry("a", "me", "hi", rev: 1), entry("b", "ai", "Hel", rev: 2, live: true)], rev: 2), now: now)
        #expect(state.messages.count == 2)
        #expect(state.hasLiveReply)
        state.apply(page([entry("b", "ai", "Hello there", rev: 3, live: false)], rev: 3), now: now)
        #expect(state.messages.count == 2)
        #expect(state.messages[1].text == "Hello there")
        #expect(!state.hasLiveReply)
        #expect(state.rev == 3)
    }

    @Test func anApprovalWaitsUntilAnswered() {
        var state = ConversationState()
        state.apply(page([entry("x", "approval", "Send the email?", rev: 1, approval: "confirm-4", risk: "high")], rev: 1), now: now)
        #expect(state.pending.map(\.id) == ["confirm-4"])
        #expect(state.pending.first?.risk == "high")
        state.apply(page([entry("y", "answer", "Approved", rev: 2, approval: "confirm-4")], rev: 2), now: now)
        #expect(state.pending.isEmpty)
        #expect(state.messages.isEmpty)   // approvals and answers are not chat bubbles
    }

    @Test func anOldApprovalIsNotShown() {
        var state = ConversationState()
        let old = now.timeIntervalSince1970 - ConversationState.approvalLifetime - 1
        state.apply(page([entry("x", "approval", "old", rev: 1, at: old, approval: "c1")], rev: 1), now: now)
        #expect(state.pending.isEmpty)
    }

    @Test func aLiveApprovalIsNotDuplicatedWhenTheTranscriptCatchesUp() {
        var state = ConversationState()
        state.addLive(Approval(id: "c1", prompt: "Send?", at: now))
        state.apply(page([entry("x", "approval", "Send?", rev: 1, approval: "c1")], rev: 1), now: now)
        #expect(state.pending.count == 1)
        state.resolve("c1")
        #expect(state.pending.isEmpty)
    }

    @Test func aResetOnTheMacStartsOver() {
        var state = ConversationState()
        state.apply(page([entry("a", "me", "hi", rev: 9)], rev: 9), now: now)
        state.apply(page([entry("n", "me", "new", rev: 1)], rev: 1), now: now)
        #expect(state.messages.map(\.id) == ["n"])
        #expect(state.rev == 1)
    }

    @Test func todayBoardReadsWhatIsThereAndIgnoresTheRest() throws {
        let json = #"""
        {"ok":true,"greeting":{"part":"morning","date":"Thursday 17 December","name":"Adit"},
         "needs_you":[{"kind":"job","id":42,"title":"Review the draft","owner":"mail","note":"Waiting for you"},
                      {"kind":"attention","id":"a3","title":"Sign in","note":""}],
         "needs_total":2,
         "strip":[{"key":"mail","title":"Mail","state":"ok","number":3,"line":"3 unread"},
                  {"key":"usage","title":"Usage","state":"empty","number":null,"line":"Nothing yet"}],
         "office":{"agents":[{"id":"mail","name":"Mail","initials":"M","status":"working"}],"line":{"agent":"Mail","text":"is working on drafts"}},
         "calendar":{"state":"ok"},"projects":[],"continue":[]}
        """#
        let board = try JSONDecoder().decode(TodayBoard.self, from: Data(json.utf8))
        #expect(board.greeting?.part == "morning")
        #expect(board.needsYou.count == 2)
        #expect(board.needsYou[0].id == "job-42")
        #expect(board.strip.map(\.key) == ["mail", "usage"])
        #expect(board.strip[0].number == 3)
        #expect(board.strip[1].number == nil)
        #expect(board.office?.agents?.first?.status == "working")
    }

    @Test func todayBoardSurvivesMissingParts() throws {
        let board = try JSONDecoder().decode(TodayBoard.self, from: Data(#"{"ok":true}"#.utf8))
        #expect(board.needsYou.isEmpty)
        #expect(board.strip.isEmpty)
    }
}
