import Foundation
import XCTest
@testable import YT2ZHCore

final class ReviewTextAssessmentTests: XCTestCase {
    private func issue(_ code: String = "NUMBER_DIFFERENCE") -> [String: Any] {
        ["code": code, "title": "请核对数字", "detail": "数字表达不同，请结合上下文核对。",
         "source_evidence": ["100 percent"], "target_evidence": ["百分之十"]]
    }
    private func assessment(_ issues: [[String: Any]]? = nil) -> [String: Any] {
        ["schema_version": 1, "policy_version": 1, "scope": "saved_translation", "issues": issues ?? [issue()]]
    }
    private func decode(_ review: Any?) throws -> ReviewSegment {
        var value: [String: Any] = ["id": 1, "start": 1, "end": 3, "text": "100 percent", "text_zh": "百分之十"]
        if let review { value["text_review"] = review }
        return try JSONDecoder().decode(ReviewSegment.self, from: JSONSerialization.data(withJSONObject: value))
    }
    private func problems(_ saved: ReviewSegment, draft: ReviewSegment? = nil) -> [ReviewProblem] {
        ReviewProblemPolicy.problems(draft: draft ?? saved, saved: saved, evidence: nil, hasConflict: false)
    }

    func testSavedAssessmentFeedsExistingProblemNavigationWithReadableEvidence() throws {
        let saved = try decode(assessment([issue(), issue("NEGATION_CHECK"), issue("FIXED_TERM_MISSING")]))
        XCTAssertTrue(saved.textReview?.isSupported == true)
        let values = problems(saved)
        XCTAssertEqual(values.count, 3)
        XCTAssertEqual(Set(values.map(\.id)).count, 3)
        XCTAssertEqual(values.first?.sourceEvidence, ["100 percent"])
        XCTAssertEqual(values.first?.targetEvidence, ["百分之十"])
        XCTAssertTrue(values.first?.action.contains("不会自动改稿") == true)
        XCTAssertEqual(saved.textZH, "百分之十")
    }

    func testChangedDraftNeverReceivesRiskFromSavedTextAndRestoringItReenablesRisk() throws {
        let saved = try decode(assessment())
        var draft = saved; draft.textZH = "百分之百"
        XCTAssertTrue(problems(saved, draft: draft).isEmpty)
        XCTAssertTrue(ReviewProblemPolicy.textReviewNotice(draft: draft, saved: saved)?.contains("草稿尚未分析") == true)
        draft.textZH = saved.textZH
        XCTAssertEqual(problems(saved, draft: draft).count, 1)
        XCTAssertNil(ReviewProblemPolicy.textReviewNotice(draft: draft, saved: saved))
    }

    func testAbsentAssessmentIsUnavailableNotAClaimThatTranslationPassed() throws {
        let saved = try decode(nil)
        XCTAssertNil(saved.textReview)
        XCTAssertTrue(problems(saved).isEmpty)
        XCTAssertTrue(ReviewProblemPolicy.textReviewNotice(draft: saved, saved: saved)?.contains("暂无") == true)
        let empty = try decode(assessment([]))
        XCTAssertTrue(empty.textReview?.isSupported == true)
        XCTAssertTrue(problems(empty).isEmpty)
    }

    func testUnknownVersionScopeOrCodeAppearsAsUnsupportedRatherThanNoProblems() throws {
        var inputs: [[String: Any]] = []
        for (key, value) in [("schema_version", 2 as Any), ("policy_version", 3 as Any), ("scope", "draft" as Any)] {
            var raw = assessment(); raw[key] = value; inputs.append(raw)
        }
        inputs.append(assessment([issue("UNRECOGNIZED")]))
        for raw in inputs {
            let saved = try decode(raw)
            XCTAssertFalse(saved.textReview?.isSupported ?? true)
            XCTAssertEqual(problems(saved).map(\.id), ["text-review-unavailable"])
            XCTAssertTrue(problems(saved)[0].sourceEvidence.isEmpty)
        }
    }

    func testLogicalHintsPolicyTwoAppearsInSavedProblemNavigationOnly() throws {
        var raw = assessment([issue("LOGIC_CHECK")]); raw["policy_version"] = 2
        let saved = try decode(raw)
        XCTAssertTrue(saved.textReview?.isSupported == true)
        XCTAssertEqual(problems(saved).count, 1)
        XCTAssertEqual(problems(saved).first?.sourceEvidence, ["100 percent"])
        var draft = saved; draft.textZH = "已修改"
        XCTAssertTrue(problems(saved, draft: draft).isEmpty)
        XCTAssertFalse(saved.hasSupportedEvidence)
    }

    func testOversizedOrInvalidEvidenceFailsClosedWithoutRenderingUntrustedDetails() throws {
        var inputs = [assessment(Array(repeating: issue(), count: 9))]
        for (key, value) in [("title", String(repeating: "字", count: 81) as Any),
                             ("detail", String(repeating: "字", count: 601) as Any),
                             ("source_evidence", [String(repeating: "字", count: 129)] as Any),
                             ("target_evidence", Array(repeating: "片段", count: 9) as Any),
                             ("source_evidence", ["bad\0text"] as Any)] {
            var entry = issue(); entry[key] = value; inputs.append(assessment([entry]))
        }
        for raw in inputs {
            let saved = try decode(raw)
            XCTAssertEqual(problems(saved).map(\.id), ["text-review-unavailable"])
        }
    }

    func testMalformedTypedRiskCannotSilentlyDecodeAsAbsent() throws {
        var badIssue = issue(); badIssue["target_evidence"] = "not an array"
        var badAssessment = assessment(); badAssessment["issues"] = "not an array"
        for raw: Any in ["not an object", badAssessment, assessment([badIssue])] {
            XCTAssertThrowsError(try decode(raw))
        }
    }

    func testRiskEvidenceDoesNotChangeSourceIdentityOrAuthorizeAudio() throws {
        let unassessed = try decode(nil), assessed = try decode(assessment())
        XCTAssertTrue(unassessed.hasSameSource(as: assessed))
        XCTAssertFalse(assessed.hasSupportedEvidence)
        let roundtrip = try JSONDecoder().decode(ReviewSegment.self, from: JSONEncoder().encode(assessed))
        XCTAssertEqual(roundtrip, assessed)
    }

    func testResultAudioEvidenceCannotInjectTextChecksIntoSavedRevision() throws {
        let saved = try decode(nil), audioEvidence = try decode(assessment())
        XCTAssertTrue(ReviewProblemPolicy.problems(draft: saved, saved: saved,
            evidence: audioEvidence, hasConflict: false).isEmpty)
        let otherSource = ReviewSegment(id: saved.id, start: 2, end: 4, text: "other",
            textZH: saved.textZH, speaker: nil, renderedTextZH: nil)
        XCTAssertTrue(problems(audioEvidence, draft: otherSource).isEmpty)
        XCTAssertNotNil(ReviewProblemPolicy.textReviewNotice(draft: otherSource, saved: audioEvidence))
    }

    func testUnavailableReasonKeepsSavedTextReadableAndShowsNotRunProblem() throws {
        var raw = assessment([]); raw["unavailable_reason"] = "本句超出分析范围，文字核对未分析。"
        let saved = try decode(raw)
        XCTAssertTrue(saved.textReview?.isSupported == true)
        XCTAssertEqual(problems(saved).map(\.id), ["text-review-not-run"])
        XCTAssertEqual(problems(saved).first?.title, "文字核对未运行")
        XCTAssertEqual(problems(saved).first?.detail, raw["unavailable_reason"] as? String)
        XCTAssertEqual(saved.textZH, "百分之十")
    }

    func testMalformedOrContradictoryUnavailableReasonCannotLookLikeCompletedAnalysis() throws {
        for reason in ["", "  \n", String(repeating: "字", count: 601), "bad\0reason"] {
            var raw = assessment([]); raw["unavailable_reason"] = reason
            XCTAssertEqual(problems(try decode(raw)).map(\.id), ["text-review-unavailable"])
        }
        var contradictory = assessment(); contradictory["unavailable_reason"] = "未分析"
        XCTAssertEqual(problems(try decode(contradictory)).map(\.id), ["text-review-unavailable"])
        var wrongType = assessment([]); wrongType["unavailable_reason"] = ["not a string"]
        XCTAssertThrowsError(try decode(wrongType))
    }

    func testUnavailableReasonDoesNotApplyToAnEditedDraft() throws {
        var raw = assessment([]); raw["unavailable_reason"] = "已保存文本超出范围，未分析。"
        let saved = try decode(raw)
        var draft = saved; draft.textZH = "已修改草稿"
        XCTAssertTrue(problems(saved, draft: draft).isEmpty)
        XCTAssertTrue(ReviewProblemPolicy.textReviewNotice(draft: draft, saved: saved)?.contains("草稿尚未分析") == true)
    }
}
