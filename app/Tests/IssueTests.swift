import XCTest
@testable import ReviewBotApp

final class IssueTests: XCTestCase {
    private func issue(_ fields: [String: Any]) -> [String: Any] {
        ["repo": "org/repo", "number": 1, "title": "Issue", "url": "https://github.com/org/repo/issues/1",
         "author": "them", "account": "me", "createdAt": "2026-10-01T00:00:00Z", "updatedAt": "2026-10-02T00:00:00Z",
         "labels": ["project:CO"]].merging(fields) { _, new in new }
    }
    private func snapshot(_ issues: [[String: Any]]) throws -> StatusSnapshot {
        let data = try JSONSerialization.data(withJSONObject: ["at": "now", "accounts": [], "repos": [],
            "dryRun": true, "maxPerTick": 2, "pending": [], "issues": issues, "reviewed": [:], "errors": []])
        return try JSONDecoder().decode(StatusSnapshot.self, from: data)
    }

    func testHigherPriorityComesFirstAndTiesFallToDueDateThenRecency() throws {
        let rows: [[String: Any]] = [
            issue(["number": 1, "priority": "Urgent", "rank": ["score": 2.0, "source": "priority"]]),
            issue(["number": 2, "priority": "Urgent", "rank": ["score": 2.0, "source": "priority"], "targetDate": "2026-10-20"]),
            issue(["number": 3, "priority": "Medium", "rank": ["score": 1.0, "source": "priority"], "updatedAt": "2026-10-05T00:00:00Z"]),
            issue(["number": 4, "priority": "Medium", "rank": ["score": 1.0, "source": "priority"], "updatedAt": "2026-10-01T00:00:00Z"]),
        ]
        let sorted = try snapshot(rows).issues!.sorted(by: AssignedIssue.urgentFirst)
        // 2 와 1 은 같은 점수 — 목표일이 있는 2 가 먼저. 3 과 4 는 같은 점수·마감 없음 — 최근 갱신 3 이 먼저.
        XCTAssertEqual(sorted.map(\.number), [2, 1, 3, 4])
        XCTAssertEqual(sorted[0].urgencyLabel, "긴급")
        XCTAssertEqual(sorted[2].urgencyLabel, "보통")
    }

    func testMissingRankIsNormalAndOldJevFieldsAreIgnored() throws {
        let rows: [[String: Any]] = [
            issue(["number": 1]),
            // 이전 버전 봇이 보내던 jev·watched 가 남아 있어도 읽는 데 지장이 없다.
            issue(["number": 2, "jev": ["status": "ready", "urgency": 1.9], "watched": true,
                   "rank": ["score": 0.5, "source": "priority"], "priority": "Low"]),
        ]
        let issues = try snapshot(rows).issues!
        XCTAssertEqual(issues[0].score, 1.0)
        XCTAssertEqual(issues[0].priorityLabel, "우선순위 미지정")
        XCTAssertNil(issues[0].status)
        XCTAssertEqual(issues[1].urgencyLabel, "낮음")
    }

    func testIssuesGroupByBoardStatusInColumnOrderWithNoStatusLast() throws {
        let rows: [[String: Any]] = [
            issue(["number": 1, "status": "Resolved", "statusOrder": 2]),
            issue(["number": 2]),
            issue(["number": 3, "status": "In progress", "statusOrder": 1]),
            issue(["number": 4, "status": "Todo", "statusOrder": 0]),
            issue(["number": 5, "status": "In progress", "statusOrder": 1]),
            // 옵션 표를 못 받아 순서를 모르는 상태는 아는 상태들 뒤, 상태 없음 앞.
            issue(["number": 6, "status": "Backlog"]),
        ]
        let groups = AssignedIssue.byStatus(try snapshot(rows).issues!)
        XCTAssertEqual(groups.map(\.title), ["Todo", "In progress", "Resolved", "Backlog", "상태 없음"])
        // 묶음 안은 받은 순서(긴급도 정렬)를 그대로 지킨다.
        XCTAssertEqual(groups[1].issues.map(\.number), [3, 5])
        XCTAssertEqual(Set(groups.map(\.id)).count, groups.count)
        XCTAssertTrue(AssignedIssue.byStatus([]).isEmpty)
    }

    func testIssueClassificationIsNoLongerAHelperAction() async {
        let result = await JevAPI.run(input: JevAPI.Input(action: "classify-issue", model: "jev-latest", registration: "g", context: "x", choices: nil))
        XCTAssertEqual(result["error"] as? String, "invalid_request_or_response")
    }

    func testIssuesPaneIsRestoredLikeOtherFixedPanes() {
        XCTAssertEqual(Selection.issues.stored, "issues")
        XCTAssertEqual(Selection.restore("issues"), .issues)
    }
}
