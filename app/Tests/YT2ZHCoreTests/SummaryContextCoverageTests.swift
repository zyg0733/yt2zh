import XCTest
@testable import YT2ZHCore

final class SummaryContextCoverageTests: XCTestCase {
    private func coverage(_ changes: [String: Any] = [:]) throws -> SummaryContextCoverage {
        var value: [String: Any] = [
            "schema_version": 1, "total_characters": 15000, "supplied_characters": 12000,
            "character_limit": 12000, "total_segments": 147, "complete_segments": 110,
            "partial_segment_id": 111, "source_sha256": String(repeating: "a", count: 64),
            "input_sha256": String(repeating: "b", count: 64)
        ]
        value.merge(changes) { _, new in new }
        return try JSONDecoder().decode(SummaryContextCoverage.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testPrefixNoticeDoesNotClaimFullSummaryOrPartialTranslation() throws {
        let value = try coverage()
        XCTAssertTrue(value.isSupported)
        XCTAssertTrue(value.notice.contains("12000/15000"))
        XCTAssertTrue(value.notice.contains("不代表全文"))
        XCTAssertTrue(value.notice.contains("逐批翻译仍处理全部句段"))
    }

    func testCompleteInputStillDoesNotCertifyCorrectness() throws {
        let value = try coverage(["total_characters": 500, "supplied_characters": 500,
                                  "complete_segments": 147, "partial_segment_id": NSNull()])
        XCTAssertTrue(value.isSupported)
        XCTAssertTrue(value.notice.contains("覆盖全部500"))
        XCTAssertTrue(value.notice.contains("不代表摘要或译文准确性"))
    }

    func testMalformedCoverageCannotBecomeFullCoverage() throws {
        for changes: [String: Any] in [["supplied_characters": 15000], ["complete_segments": 148],
                                      ["partial_segment_id": 0], ["input_sha256": "bad"],
                                      ["schema_version": 2], ["character_limit": 0]] {
            let value = try coverage(changes)
            XCTAssertFalse(value.isSupported)
            XCTAssertTrue(value.notice.contains("记录无效"))
        }
    }

    func testLayeredCoverageCoversEverySegmentAndBindsFullInput() throws {
        let full: [String: Any] = ["schema_version": 2, "character_limit": 6000, "chunk_count": 3, "merge_count": 1,
            "supplied_characters": 15000, "complete_segments": 147, "partial_segment_id": NSNull(),
            "input_sha256": String(repeating: "a", count: 64)]
        let value = try coverage(full)
        XCTAssertTrue(value.isSupported)
        XCTAssertTrue(value.notice.contains("分3块"))
        for invalid: [String: Any] in [["complete_segments": 146], ["supplied_characters": 14000],
                                       ["chunk_count": 1], ["merge_count": 3], ["input_sha256": String(repeating: "b", count: 64)]] {
            let changed = full.merging(invalid) { _, new in new }
            XCTAssertFalse(try coverage(changed).isSupported)
        }
    }

    func testUnknownOrMissingCoverageIsNotSynthesized() throws {
        let json = #"{"schema_version":1,"revision":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","revision_number":1,"segments":[],"result":{"state":"missing","latest_exportable":false}}"#
        let document = try JSONDecoder().decode(ReviewDocument.self, from: Data(json.utf8))
        XCTAssertNil(document.contextCoverage)
        XCTAssertTrue(document.isSupported)
    }
}
