import XCTest
@testable import ReviewBotApp

final class UsageTests: XCTestCase {
    let now = ISO8601DateFormatter().date(from: "2026-12-04T12:00:00Z")!

    func entries(_ rows: [[String: Any]]) throws -> [UsageEntry] {
        try rows.map { try JSONDecoder().decode(UsageEntry.self, from: JSONSerialization.data(withJSONObject: $0)) }
    }
    func review(_ by: String, _ at: String, cost: Double = 1) -> [String: Any] {
        ["kind": "review", "at": at, "repo": "o/r", "number": 1, "by": by, "author": "writer",
         "input": 1, "output": 2, "cost_usd": cost, "calls": 2]
    }
    func request(_ by: String, _ at: String) -> [String: Any] {
        ["kind": "request", "at": at, "repo": "o/r", "number": 1, "by": by, "author": "writer"]
    }

    func testWindowsKeepOnlyWhatFallsInside() throws {
        let rows = try entries([
            request("alice", "2026-12-04T06:00:00Z"),      // 6시간 전
            request("alice", "2026-12-01T12:00:00Z"),      // 3일 전
            request("alice", "2026-11-10T12:00:00Z"),      // 24일 전
            request("alice", "2026-10-01T12:00:00Z"),      // 한 달 넘음
            request("alice", "2026-12-05T00:00:00Z")])     // 미래 — 시계가 어긋난 줄
        XCTAssertEqual(UsageReport(rows, window: .day, now: now).total.requests, 1)
        XCTAssertEqual(UsageReport(rows, window: .week, now: now).total.requests, 2)
        XCTAssertEqual(UsageReport(rows, window: .month, now: now).total.requests, 3)
    }

    func testRequestsAndCostAreFoldedPerRequester() throws {
        let report = UsageReport(try entries([
            request("alice", "2026-12-04T01:00:00Z"), request("Alice", "2026-12-04T02:00:00Z"),
            review("alice", "2026-12-04T03:00:00Z", cost: 0.5),
            review("alice", "2026-12-04T04:00:00Z", cost: 0.25),
            request("bob", "2026-12-04T05:00:00Z"), review("bob", "2026-12-04T06:00:00Z", cost: 4)]),
            window: .day, now: now)
        XCTAssertEqual(report.rows.map(\.user), ["alice", "bob"])      // 요청이 많은 쪽이 위
        let alice = report.rows[0]
        XCTAssertEqual([alice.requests, alice.reviews], [2, 2])
        XCTAssertEqual(alice.cost, 0.75)
        XCTAssertEqual([report.total.requests, report.total.reviews], [3, 3])
        XCTAssertEqual(report.total.cost, 4.75)
    }

    func testMissingRequesterFallsBackToAuthorAndUnreadableRowsAreSkipped() throws {
        var orphan = review("", "2026-12-04T03:00:00Z")
        var nameless = request("", "2026-12-04T03:00:00Z")
        nameless["author"] = ""
        orphan["by"] = NSNull()
        let report = UsageReport(try entries([orphan, nameless, request("x", "어제"),
                                              ["kind": "other", "at": "2026-12-04T03:00:00Z"]]),
                                 window: .day, now: now)
        XCTAssertEqual(Set(report.rows.map(\.user)), ["writer", UsageReport.unknown])
        XCTAssertEqual(report.total.requests + report.total.reviews, 2)
    }

    func testVerdictsAreSplitPerRequester() throws {
        func verdict(_ by: String, _ event: String) -> [String: Any] {
            ["kind": "verdict", "at": "2026-12-04T03:00:00Z", "repo": "o/r", "number": 1, "by": by, "author": "writer", "event": event]
        }
        let report = UsageReport(try entries([
            verdict("alice", "REQUEST_CHANGES"), verdict("alice", "REQUEST_CHANGES"), verdict("alice", "APPROVE"),
            verdict("alice", "COMMENT"), verdict("alice", "PENDING"), request("bob", "2026-12-04T05:00:00Z")]),
            window: .day, now: now)
        let alice = report.rows.first { $0.user == "alice" }!
        XCTAssertEqual([alice.changes, alice.comments, alice.approvals, alice.verdicts], [2, 1, 1, 4])
        XCTAssertEqual([alice.percent(alice.changes), alice.percent(alice.approvals)], [50, 25])
        XCTAssertEqual(alice.changeShare, 0.5)
        let bob = report.rows.first { $0.user == "bob" }!
        XCTAssertEqual([bob.verdicts, bob.percent(0)], [0, 0])
        XCTAssertEqual(bob.changeShare, -1)
        XCTAssertEqual(report.total.verdicts, 4)
    }
}
