import XCTest
@testable import ReviewBotApp

final class SessionLabelTests: XCTestCase {
    func testTaskIdentityIncludesStageAndBatch() {
        let cases = [
            "batch-002-silent-failure-hunter": "silent-failure-hunter · 묶음 2",
            "integration-code-reviewer": "code-reviewer · 통합 검토",
            "verify-0": "반증 검토 1",
            "verdict": "최종 판정",
            "polish": "문장 다듬기",
            "runtime-plan": "runtime-plan",
        ]
        for (task, expected) in cases {
            XCTAssertEqual(SessionLabel.task(task), expected)
        }
    }

    func testMalformedNamesAreRejected() {
        XCTAssertNil(SessionLabel.task("완료된 검토"))
        XCTAssertNil(SessionLabel.task(""))
    }
}
