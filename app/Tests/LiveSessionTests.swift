import XCTest
@testable import ReviewBotApp

final class LiveSessionTests: XCTestCase {
    func testRunningSessionsPointAtTheirOwnTranscripts() throws {
        let json = #"{"repo":"skcc-ai/c2","number":10124,"sessions":[{"id":"abc","task":"batch-002-code-reviewer"}]}"#
        let run = try JSONDecoder().decode(CurrentRun.self, from: Data(json.utf8))
        let session = try XCTUnwrap(run.sessions?.first)
        let url = run.transcript(of: session)
        XCTAssertEqual(url.lastPathComponent, "abc.jsonl")
        XCTAssertTrue(url.deletingLastPathComponent().lastPathComponent.hasSuffix("-state-wt-skcc-ai--c2-10124"))
    }

    func testARunRecordedByAnOlderBotStillDecodes() throws {
        let run = try JSONDecoder().decode(CurrentRun.self, from: Data(#"{"repo":"o/r","number":1}"#.utf8))
        XCTAssertNil(run.sessions)
    }
}
