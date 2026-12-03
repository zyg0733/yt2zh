import XCTest
@testable import YT2ZHCore

final class TaskPresentationPolicyTests: XCTestCase {
    func testAwaitingReviewCanEditOrDeleteWithoutBecomingTerminal() {
        var context = DesktopContext()
        context.serviceReady = true; context.hasSelection = true
        context.selectionAwaitingReview = true; context.reviewAvailable = true
        XCTAssertFalse(context.selectionTerminal)
        XCTAssertTrue(context.permits(.review)); XCTAssertTrue(context.permits(.storage)); XCTAssertTrue(context.permits(.cancel))
        context.selectionBusy = true
        XCTAssertFalse(context.permits(.review)); XCTAssertFalse(context.permits(.storage)); XCTAssertFalse(context.permits(.cancel))
    }
    func testFailedCounterAtOneHundredDoesNotDrawCompletedProgress() {
        XCTAssertFalse(TaskPresentationPolicy.showsProgressBar(stageStatus: "failed"))
        XCTAssertNil(TaskPresentationPolicy.progressValue(stageStatus: "failed", fraction: 1, indeterminate: false))
        XCTAssertFalse(TaskPresentationPolicy.showsProgressBar(stageStatus: "pending"))
    }

    func testRunningUnknownAndInvalidFractionRemainIndeterminate() {
        XCTAssertNil(TaskPresentationPolicy.progressValue(stageStatus: "running", fraction: 0.5, indeterminate: true))
        XCTAssertNil(TaskPresentationPolicy.progressValue(stageStatus: "running", fraction: .nan, indeterminate: false))
        XCTAssertEqual(TaskPresentationPolicy.progressValue(stageStatus: "running", fraction: 0.23, indeterminate: false), 0.23)
        XCTAssertEqual(TaskPresentationPolicy.progressValue(stageStatus: "done", fraction: 0.23, indeterminate: true), 1)
    }

    func testStagePercentUsesObservedBoundedValuesAndConfirmedCompletion() {
        XCTAssertEqual(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: 12.0 / 87.0, indeterminate: false), 13)
        XCTAssertEqual(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: 0, indeterminate: false), 0)
        XCTAssertEqual(TaskPresentationPolicy.progressPercent(stageStatus: "done", fraction: 0.2, indeterminate: true), 100)
        XCTAssertEqual(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: -1, indeterminate: false), 0)
        XCTAssertEqual(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: 2, indeterminate: false), 100)
    }

    func testStagePercentCannotInventUnknownOrPromoteFailedWork() {
        XCTAssertNil(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: 0.8, indeterminate: true))
        XCTAssertNil(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: .infinity, indeterminate: false))
        XCTAssertNil(TaskPresentationPolicy.progressPercent(stageStatus: "running", fraction: .nan, indeterminate: false))
        for state in ["failed", "pending", "skipped"] {
            XCTAssertNil(TaskPresentationPolicy.progressPercent(stageStatus: state, fraction: 1, indeterminate: false))
        }
    }

    func testNoOutputCheckForEarlyFailureButMissingDoneReportRemainsVisible() {
        XCTAssertFalse(TaskPresentationPolicy.showsOutputCheck(jobState: "failed", hasReport: false, hasOutput: false, muxCompleted: false))
        XCTAssertFalse(TaskPresentationPolicy.showsOutputCheck(jobState: "awaiting_review", hasReport: false, hasOutput: false, muxCompleted: false))
        XCTAssertTrue(TaskPresentationPolicy.showsOutputCheck(jobState: "done", hasReport: false, hasOutput: false, muxCompleted: true))
        XCTAssertTrue(TaskPresentationPolicy.showsOutputCheck(jobState: "failed", hasReport: true, hasOutput: false, muxCompleted: false))
        XCTAssertTrue(TaskPresentationPolicy.showsOutputCheck(jobState: "failed", hasReport: false, hasOutput: true, muxCompleted: false))
    }

    func testFailureGuidancePreservesDistinctDecisions() {
        XCTAssertTrue(TaskPresentationPolicy.failureSummary(code: "ASR_TIMING_EVIDENCE_INSUFFICIENT", stageName: "转写", authenticationFailure: false).contains("检查异常片段"))
        XCTAssertTrue(TaskPresentationPolicy.failureSummary(code: "REQUEST_STATE_INVALID", stageName: nil, authenticationFailure: false).contains("导出日志"))
        XCTAssertTrue(TaskPresentationPolicy.failureSummary(code: nil, stageName: nil, authenticationFailure: true).contains("拒绝访问"))
    }

    func testTimingNoticesAreNotPerSentenceSynthesisFailures() {
        XCTAssertFalse(ReviewRowPresentation.needsAttention(text: "译文", hasConflict: false,
            qualityFlags: ["ASR_TIMING_ESTIMATED", "ALIGN_WINDOW_REFLOW"], renderedTextDiffers: false))
        XCTAssertTrue(ReviewRowPresentation.needsAttention(text: "译文", hasConflict: false,
            qualityFlags: ["SYNTH_SILENCE_FALLBACK"], renderedTextDiffers: false))
        XCTAssertTrue(ReviewRowPresentation.needsAttention(text: "译文", hasConflict: false,
            qualityFlags: [], renderedTextDiffers: true))
    }

    func testEmptyTextAndCASConflictRemainActionable() {
        XCTAssertTrue(ReviewRowPresentation.needsAttention(text: " \n", hasConflict: false, qualityFlags: [], renderedTextDiffers: false))
        XCTAssertTrue(ReviewRowPresentation.needsAttention(text: "译文", hasConflict: true, qualityFlags: [], renderedTextDiffers: false))
        XCTAssertFalse(ReviewRowPresentation.matches(filter: .attention, isEdited: true, needsAttention: false))
        XCTAssertTrue(ReviewRowPresentation.matches(filter: .edited, isEdited: true, needsAttention: false))
    }

    func testExplicitSentenceSearchDoesNotMatchAnUnrelatedTextNumber() {
        XCTAssertTrue(ReviewRowPresentation.matchesSearch(" #93 ", id: 93, source: "source", translated: "译文"))
        XCTAssertFalse(ReviewRowPresentation.matchesSearch("#93", id: 2, source: "93 percent", translated: "译文"))
        XCTAssertTrue(ReviewRowPresentation.matchesSearch("source", id: 2, source: "SOURCE text", translated: "译文"))
    }

    func testSearchFindsSavedTranslationWhileDraftHasChanged() {
        XCTAssertTrue(ReviewRowPresentation.matchesSearch("已保存的说法", id: 1, source: "source",
            translated: "尚未提交的新草稿", savedTranslated: "这是已保存的说法"))
        XCTAssertTrue(ReviewRowPresentation.matchesSearch("新草稿", id: 1, source: "source",
            translated: "尚未提交的新草稿", savedTranslated: "这是已保存的说法"))
    }

    func testSearchFindsCurrentSpokenTextAbsentFromSourceAndDraft() {
        XCTAssertTrue(ReviewRowPresentation.matchesSearch("继续用", id: 1, source: "keep using it",
            translated: "继续使用它", savedTranslated: "继续使用它", spokenTranslated: "继续用它"))
    }

    func testSearchWithoutCurrentSpokenEvidenceDoesNotMatchOldWording() {
        XCTAssertFalse(ReviewRowPresentation.matchesSearch("旧成片专有说法", id: 1, source: "source",
            translated: "新译文", savedTranslated: "新译文", spokenTranslated: nil))
    }

    func testSearchTrimsWhitespaceAndMatchesSpokenTextIgnoringCase() {
        XCTAssertTrue(ReviewRowPresentation.matchesSearch("  claude code\n", id: 1, source: "source",
            translated: "产品名称", spokenTranslated: "不是Claude Code时代。"))
    }

    func testExplicitSentenceSearchRemainsExactAcrossSavedAndSpokenText() {
        XCTAssertFalse(ReviewRowPresentation.matchesSearch("#93", id: 2, source: "source", translated: "草稿",
            savedTranslated: "#93", spokenTranslated: "#93"))
        XCTAssertTrue(ReviewRowPresentation.matchesSearch(" #93 ", id: 93, source: "source", translated: "草稿",
            savedTranslated: "已保存", spokenTranslated: "实际发声"))
    }

    func testEmptySearchKeepsRowsWithNoSpokenText() {
        XCTAssertTrue(ReviewRowPresentation.matchesSearch(" \n", id: 1, source: "source", translated: "草稿",
            savedTranslated: "已保存", spokenTranslated: nil))
    }
}
