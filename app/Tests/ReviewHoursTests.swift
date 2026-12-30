import XCTest
@testable import ReviewBotApp

final class ReviewHoursTests: XCTestCase {
    func testOvernightStartsOnSelectedWeekday() throws {
        let window = try XCTUnwrap(ReviewHours.read(["start": "22:00", "end": "07:00", "days": [7, 5]]))
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = try XCTUnwrap(TimeZone(secondsFromGMT: 9 * 3600))
        func allowed(_ day: Int, _ hour: Int) -> Bool {
            window.allows(calendar.date(from: DateComponents(year: 2024, month: 1, day: day, hour: hour))!, calendar: calendar)
        }
        XCTAssertFalse(allowed(5, 6))
        XCTAssertTrue(allowed(5, 22))
        XCTAssertTrue(allowed(6, 0))
        XCTAssertFalse(allowed(6, 7))
        XCTAssertTrue(allowed(8, 6))
        XCTAssertEqual(window.arguments, ["hours", "22:00-07:00", "--days", "5,7"])
    }

    func testDaytimeAndInvalidInput() throws {
        XCTAssertNil(ReviewHours.read(nil))
        XCTAssertNil(ReviewHours.read(NSNull()))
        let window = try XCTUnwrap(ReviewHours.read(["start": "09:00", "end": "18:00"]))
        XCTAssertEqual(window.days.count, 7)
        XCTAssertTrue(window.valid)
        XCTAssertFalse(ReviewHours(start: "24:00").valid)
        XCTAssertFalse(ReviewHours(start: "07:00", end: "07:00").valid)
        XCTAssertFalse(ReviewHours(days: []).valid)
    }
}
