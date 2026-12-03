import Foundation
import XCTest
@testable import YT2ZHCore

final class ReviewDurationTests: XCTestCase {
    private func duration(_ risk: String, basis: String = "estimated", seconds: Double? = 1.5) -> ReviewDurationAssessment {
        .init(schema: 1, availableSeconds: 1, estimatedSeconds: seconds, basis: basis, risk: risk, suggestion: "核对句意。")
    }
    private func segment(_ risk: String) -> ReviewSegment {
        .init(id: 1, start: 0, end: 1, text: "source", textZH: "存稿", speaker: nil, renderedTextZH: nil,
              durationReview: duration(risk))
    }
    func testSavedRiskNavigableOnlyForMatchingCurrentText() {
        for risk in ["tight", "over", "low"] {
            let saved = segment(risk)
            func flagged(_ draft: ReviewSegment, conflict: Bool = false, sourceCurrent: Bool = true) -> Bool {
                ReviewProblemPolicy.problems(draft: draft, saved: saved, evidence: nil, hasConflict: conflict,
                    sourceIsCurrent: sourceCurrent).contains { $0.id == "duration-risk" }
            }
            XCTAssertEqual(flagged(saved), risk != "low")
            var draft = saved
            draft.textZH = "新草稿"
            XCTAssertFalse(flagged(draft))
            XCTAssertFalse(flagged(saved, conflict: true))
            XCTAssertFalse(flagged(saved, sourceCurrent: false))
        }
    }
    func testMeasuredAndEstimatedAreExplicitlyDistinguished() {
        XCTAssertTrue(duration("tight", basis: "measured").timingSummary.contains("实测完整语音"))
        XCTAssertTrue(duration("tight").timingSummary.contains("预计配音"))
        XCTAssertTrue(duration("tight").timingSummary.contains("可用 1.00 秒"))
        XCTAssertEqual(duration("over").riskLabel, "可能超时")
    }
    func testUnavailableAndInvalidEvidenceNeverSuggestKnownDuration() {
        XCTAssertTrue(duration("unavailable", seconds: nil).isSupported)
        XCTAssertFalse(duration("unavailable", basis: "measured", seconds: nil).isSupported)
        XCTAssertFalse(duration("low", seconds: nil).isSupported)
        XCTAssertFalse(duration("tight", seconds: .infinity).isSupported)
        XCTAssertFalse(duration("unknown").isSupported)
        XCTAssertFalse(duration("over", seconds: 0).isSupported)
    }
    func testCandidateResponseMustIdentifyEveryRequestedSegmentAndRevision() {
        let revision = String(repeating: "c", count: 64)
        let request = ReviewDurationRequest(baseRevision: revision, segmentIDs: [1, 2])
        func candidate(_ id: Int) -> ReviewDurationCandidate {
            .init(segmentID: id, originalText: "当前中文", textZH: "短译", assessment: duration("low"), issues: ["核对原意。"])
        }
        func matches(_ ids: [Int], token: String = "") -> Bool {
            ReviewDurationSuggestions(revision: token.isEmpty ? revision : token, candidates: ids.map(candidate)).matches(request)
        }
        XCTAssertTrue(matches([2, 1]))
        XCTAssertFalse(matches([1, 1]))
        XCTAssertFalse(matches([1]))
        XCTAssertFalse(matches([1, 3]))
        XCTAssertFalse(matches([1, 2], token: String(repeating: "d", count: 64)))
    }
    func testDurationReviewWireAndOptionalSubtitleOnlyProjection() throws {
        var row = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(segment("over"))) as? [String: Any])
        let value = try XCTUnwrap(row["duration_review"] as? [String: Any])
        XCTAssertEqual(value["estimated_seconds"] as? Double, 1.5)
        XCTAssertEqual(value["available_seconds"] as? Double, 1)
        XCTAssertEqual(value["schema"] as? Int, 1)
        for keyExists in [false, true] {
            row["duration_review"] = keyExists ? NSNull() : nil
            let decoded = try JSONDecoder().decode(ReviewSegment.self, from: JSONSerialization.data(withJSONObject: row))
            XCTAssertNil(decoded.durationReview)
        }
    }
}
