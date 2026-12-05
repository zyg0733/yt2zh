import Foundation
import XCTest
@testable import YT2ZHCore

final class ReviewProblemPolicyTests: XCTestCase {
    private let revision = String(repeating: "a", count: 64)
    private let token = String(repeating: "b", count: 64)
    private func segment(text: String = "已保存译文", spoken: String? = nil, flags: [String] = [],
                         source: String = "source") -> ReviewSegment {
        ReviewSegment(id: 1, start: 10, end: 12, text: source, textZH: text, speaker: nil,
            renderedTextZH: spoken, ttsDuration: 2.6, qualityFlags: flags, renderedStart: 20, renderedEnd: 22.6)
    }
    private func document(state: String = "current", spoken: String? = nil,
                          source: String = "source", textZH: String = "已保存译文") -> ReviewDocument {
        ReviewDocument(schemaVersion: 1, revision: revision, revisionNumber: 2,
            segments: [segment(text: textZH, spoken: spoken, source: source)], sourceMedia: "01_source.mp4",
            result: ReviewResult(state: state, latestExportable: state == "current", revision: revision,
                revisionNumber: 2, token: token, previous: nil, outputs: ["video": "07_output.mp4"]))
    }
    private func manifest(revision: String? = nil, token: String? = nil, quality: String = "warning",
                          current: Bool = true, rendered: Bool = true, spoken: String = "已保存译文",
                          source: String = "source", subtitleRange: (Int, Int)? = nil,
                          subtitleText: String? = nil) throws -> MediaManifest {
        let file: [String: Any] = ["path": "/tmp/synthetic-review.wav", "relative_path": "06_dubbed.wav",
            "identity": ["size_bytes": 2000, "device": 1, "inode": 2, "modified_ns": 3, "changed_ns": 4],
            "current": true, "playable": true, "scope": "file_identity_not_decode_or_perceptual"]
        let sourceCue: [String: Any] = ["segment_id": 1, "start_ms": 10000, "end_ms": 12000,
            "original": source, "translated": "已保存译文"]
        let renderedCue: [String: Any] = ["segment_id": 1, "start_ms": 20000, "end_ms": 22600,
            "original": "source", "translated": spoken]
        var cues: [String: Any] = ["source": [sourceCue], "rendered": rendered ? [renderedCue] : []]
        if let subtitleRange {
            cues["subtitles"] = [["segment_id": 1, "start_ms": subtitleRange.0, "end_ms": subtitleRange.1,
                                   "original": "source", "translated": subtitleText ?? spoken]]
        }
        let value: [String: Any] = ["schema_version": 1, "revision": revision ?? self.revision, "revision_number": 2,
            "result_token": token ?? self.token, "result_state": current ? "current" : "stale", "result_current": current,
            "quality": ["status": quality, "report_token": self.token, "requires_acknowledgement": true,
                        "scope": "signal_checks_not_perceptual"],
            "source_audio": file, "dubbed_audio": file,
            "cues": cues,
            "manifest_token": self.token, "lease_id": "test-lease"]
        return try JSONDecoder().decode(MediaManifest.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testOriginalAuditionUsesOriginalCueRatherThanDubbedPosition() throws {
        let value = ReviewAuditionPolicy.availability(segmentID: 1, track: .original,
            document: document(), manifest: try manifest())
        XCTAssertEqual(value.plan?.range, ReviewPlaybackRange(start: 10, end: 12))
        XCTAssertEqual(value.plan?.spokenText, "source")
    }
    func testDubbedAuditionUsesCurrentFullPCMPlacement() throws {
        let value = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed,
            document: document(), manifest: try manifest())
        XCTAssertEqual(value.plan?.range, ReviewPlaybackRange(start: 20, end: 22.6))
        XCTAssertEqual(value.plan?.spokenText, "已保存译文")
    }
    func testMissingDubbedCueCannotFallBackToSourceOrSavedSubtitleTime() throws {
        let value = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed,
            document: document(), manifest: try manifest(rendered: false))
        XCTAssertNil(value.plan); XCTAssertNotNil(value.reason)
    }
    func testStaleResultAllowsSourceAuditionButBlocksDubbed() throws {
        let doc = document(state: "stale"), media = try manifest(current: false)
        XCTAssertNotNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .original, document: doc, manifest: media).plan)
        XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: doc, manifest: media).plan)
    }
    func testPreviousRevisionCannotBeUsedForEitherTrack() throws {
        let media = try manifest(revision: String(repeating: "c", count: 64))
        for track in PlaybackAudioTrack.allCases {
            XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: track, document: document(), manifest: media).plan)
        }
    }
    func testDifferentResultTokenCannotPlayDubbedEvenWhenRevisionMatches() throws {
        XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: document(),
            manifest: try manifest(token: String(repeating: "c", count: 64))).plan)
    }
    func testWorkspaceConflictOrPendingOperationBlocksBothAuditions() throws {
        for track in PlaybackAudioTrack.allCases {
            XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: track, document: document(),
                manifest: try manifest(), workspaceUnavailable: true).plan)
        }
    }
    func testUnknownQualityCannotAuthorizeDubbedPlayback() throws {
        XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: document(),
            manifest: try manifest(quality: "unknown")).plan)
    }
    func testWarningAuditionRetainsActualRewrittenText() throws {
        let value = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed,
            document: document(spoken: "实际发声文本"), manifest: try manifest(spoken: "实际发声文本"))
        XCTAssertEqual(value.plan?.spokenText, "实际发声文本")
    }
    func testAuditionWhileEditingUsesSavedRevisionWithoutSavingOrDiscardingDraft() throws {
        var editor = ReviewEditorState(); try editor.install(document())
        editor.update(id: 1, text: "尚未提交的新草稿")
        let value = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed,
            document: editor.document, manifest: try manifest())
        XCTAssertEqual(value.plan?.spokenText, "已保存译文")
        XCTAssertTrue(editor.isDirty); XCTAssertEqual(editor.segments.first?.textZH, "尚未提交的新草稿")
        XCTAssertFalse(editor.isSaving)
    }
    func testDifferentSpokenTextCannotBeSubstitutedFromAnotherResult() throws {
        XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: document(),
            manifest: try manifest(spoken: "另一份配音文字")).plan)
    }
    func testSubtitleWhitespaceNormalizationDoesNotRejectTheSameSavedSpeech() throws {
        let original = ReviewAuditionPolicy.availability(segmentID: 1, track: .original,
            document: document(source: "first\nsecond"), manifest: try manifest(source: "first second"))
        XCTAssertNotNil(original.plan)
        let dubbed = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed,
            document: document(textZH: "已保存\t译文"), manifest: try manifest(spoken: "已保存 译文"))
        XCTAssertNotNil(dubbed.plan)
    }
    func testWholePCMAuditionPreservesSubMillisecondFrameBounds() throws {
        let segment = ReviewSegment(id: 1, start: 10, end: 12, text: "source", textZH: "已保存译文", speaker: nil,
            renderedTextZH: "已保存译文", renderedStart: 20.0000625, renderedEnd: 22.6003125)
        let previous = document()
        let doc = ReviewDocument(schemaVersion: previous.schemaVersion, revision: previous.revision,
            revisionNumber: previous.revisionNumber, segments: [segment], sourceMedia: previous.sourceMedia, result: previous.result)
        let value = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: doc, manifest: try manifest())
        XCTAssertEqual(value.plan?.range, ReviewPlaybackRange(start: 20.0000625, end: 22.6003125))
    }
    func testMismatchedWholePCMPlacementCannotBeHiddenByValidSubtitleCue() throws {
        let segment = ReviewSegment(id: 1, start: 10, end: 12, text: "source", textZH: "已保存译文", speaker: nil,
            renderedTextZH: "已保存译文", renderedStart: 21, renderedEnd: 23)
        let previous = document()
        let doc = ReviewDocument(schemaVersion: previous.schemaVersion, revision: previous.revision,
            revisionNumber: previous.revisionNumber, segments: [segment], sourceMedia: previous.sourceMedia, result: previous.result)
        XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: doc, manifest: try manifest()).plan)
    }
    func testDifferentSourceCueTextCannotBeUsed() throws {
        XCTAssertNil(ReviewAuditionPolicy.availability(segmentID: 1, track: .original, document: document(),
            manifest: try manifest(source: "different source")).plan)
    }
    func testEditingDraftDoesNotFalselyMarkSavedAudioAsDurationRewritten() {
        let saved = segment(), draft = segment(text: "新的未提交草稿")
        let issues = ReviewProblemPolicy.problems(draft: draft, saved: saved,
            evidence: segment(spoken: "已保存译文", flags: ["ASR_TIMING_ESTIMATED", "ALIGN_WINDOW_REFLOW"]), hasConflict: false)
        XCTAssertTrue(issues.isEmpty)
    }
    func testActualRewriteProducesOneActionableIssueRatherThanDuplicateFlag() {
        let saved = segment()
        let issues = ReviewProblemPolicy.problems(draft: saved, saved: saved,
            evidence: segment(spoken: "实际缩短译文", flags: ["ALIGN_REWRITTEN", "ALIGN_WINDOW_REFLOW"]), hasConflict: false)
        XCTAssertEqual(issues.map(\.id), ["spoken-text"])
        XCTAssertTrue(issues[0].detail.contains("否定词"))
    }
    func testConflictAndEmptyDraftRemainIndependentActionsWithoutCurrentAudio() {
        let issues = ReviewProblemPolicy.problems(draft: segment(text: " \n"), saved: segment(), evidence: nil, hasConflict: true)
        XCTAssertEqual(issues.map(\.id), ["conflict", "empty"])
    }
    func testUnrecognizedQualityFlagRemainsActionable() {
        let saved = segment()
        let issues = ReviewProblemPolicy.problems(draft: saved, saved: saved,
            evidence: segment(flags: ["FUTURE_QUALITY_UNKNOWN"]), hasConflict: false)
        XCTAssertEqual(issues.count, 1); XCTAssertTrue(issues[0].title.contains("未识别"))
    }
    func testRecoveredSourceIsActionableBeforeTTSWithoutPromotingOutputEvidence() {
        let saved = ReviewSegment(id: 1, start: 10, end: 12, text: "source", textZH: "译文", speaker: nil,
            renderedTextZH: nil, sourceQualityFlags: ["ASR_LOCAL_RECOVERED", "ASR_TIMING_ESTIMATED"])
        let issues = ReviewProblemPolicy.problems(draft: saved, saved: saved, evidence: nil, hasConflict: false)
        XCTAssertEqual(issues.map(\.id), ["ASR_LOCAL_RECOVERED"])
        XCTAssertTrue(issues[0].action.contains("原声")); XCTAssertNil(saved.ttsDuration)
    }
    func testSourceFlagChannelCannotClaimTTSFailureOrAcceptUnknownSourceFlags() {
        let saved = ReviewSegment(id: 1, start: 10, end: 12, text: "source", textZH: "译文", speaker: nil,
            renderedTextZH: nil, sourceQualityFlags: ["TTS_SILENCE_FALLBACK", "ASR_FUTURE_UNKNOWN"])
        XCTAssertFalse(saved.hasSupportedSourceQualityFlags)
        let issues = ReviewProblemPolicy.problems(draft: saved, saved: saved, evidence: nil, hasConflict: false)
        XCTAssertEqual(issues.map(\.id), ["source-evidence"])
    }
    func testSourceDisagreementListsBothReadingsForReplay() {
        let segment = ReviewSegment(id: 1, start: 5, end: 8, text: "A local reading", textZH: "原文", speaker: nil,
            renderedTextZH: nil, sourceQualityFlags: ["ASR_CONTEXT_DISAGREEMENT"],
            asrReadings: [ASRReading(selected: "and direct", alternate: "indirect")])
        let problems = ReviewProblemPolicy.problems(draft: segment, saved: segment, evidence: nil, hasConflict: false)
        XCTAssertEqual(problems.map(\.id), ["ASR_CONTEXT_DISAGREEMENT"])
        XCTAssertTrue(problems[0].detail.contains("and direct"))
        XCTAssertTrue(problems[0].detail.contains("indirect"))
    }
    func testRecoveredASRQualityWarningHasSupportedReadableOutputContract() {
        let issue = OutputQualityIssue(code: "ASR_LOCAL_RECOVERED", severity: "warning", stage: "align",
            segmentID: 1, start: 10, end: 12)
        XCTAssertTrue(issue.isSupported); XCTAssertTrue(issue.title.contains("局部恢复"))
    }
    func testGroupedTimingRemainsReviewableWithoutBeingLabeledAsIncorrectSpeech() {
        let saved = segment()
        for flag in ["ALIGNMENT_GROUPED_TOKENS", "ALIGNMENT_PHRASE_TIMING"] {
            let issues = ReviewProblemPolicy.problems(draft: saved, saved: saved,
                evidence: segment(flags: [flag]), hasConflict: false)
            XCTAssertEqual(issues.map(\.id), [flag])
            XCTAssertEqual(issues.first?.action, "试听并核对句界")
            XCTAssertTrue(issues.first?.detail.contains("不提供独立词时间") == true)
            XCTAssertTrue(issues.first?.detail.contains("不代表识别或发声内容有误") == true)
        }
    }
    func testTimestampProjectionDoesNotClaimThatAudioWasTrimmedOrPassedListening() {
        let saved = segment()
        let issues = ReviewProblemPolicy.problems(draft: saved, saved: saved,
            evidence: segment(flags: ["ALIGNMENT_TIMESTAMP_PROJECTED"]), hasConflict: false)
        XCTAssertEqual(issues.first?.action, "试听句末")
        XCTAssertTrue(issues.first?.detail.contains("未裁剪音频") == true)
        XCTAssertTrue(issues.first?.detail.contains("请试听") == true)
    }
    func testProblemNavigationIsStableOrderedAndWrapsWithoutChangingText() {
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [9, 3, 9, 1], after: nil), 9)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [9, 3, 1], after: 3), 1)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [9, 3, 1], after: 9), 3)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [9, 3, 1], after: 3, backwards: true), 9)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [9, 3, 1], after: 1, backwards: true), 3)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [9, 3, 1], after: 5), 9)
        XCTAssertNil(ReviewProblemPolicy.nextProblem(ids: [], after: 1))
    }
    func testSentenceReplayPreservesStartAndEndUntilExplicitFullPlaybackOrStop() {
        var state = PlaybackSessionPolicy()
        state.updateSegmentRange(ReviewPlaybackRange(start: 21, end: 24))
        state.updateClock(24)
        XCTAssertTrue(state.reachedSegmentEnd); XCTAssertEqual(state.segmentStart, 21); XCTAssertEqual(state.segmentEnd, 24)
        state.updateSegmentRange(nil); XCTAssertNil(state.segmentStart); XCTAssertNil(state.segmentEnd)
        state.updateSegmentRange(ReviewPlaybackRange(start: 21, end: 24)); state.stop()
        XCTAssertNil(state.segmentStart); XCTAssertNil(state.segmentEnd)
    }
    func testInvalidSentenceRangeCannotCreatePlaybackBoundary() {
        var state = PlaybackSessionPolicy()
        state.updateSegmentRange(ReviewPlaybackRange(start: .nan, end: 3)); XCTAssertNil(state.segmentEnd)
        state.updateSegmentRange(ReviewPlaybackRange(start: 3, end: 3)); XCTAssertNil(state.segmentEnd)
    }
    func testChangingAudioTrackClearsTheOldSentenceBoundaryWithoutMovingClock() throws {
        var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner)
        XCTAssertTrue(state.install(try manifest(), owner: owner, generation: generation))
        state.updateClock(10.4); state.updateSegmentRange(ReviewPlaybackRange(start: 10, end: 12))
        XCTAssertTrue(state.selectAudioTrack(.dubbed))
        XCTAssertEqual(state.currentSeconds, 10.4); XCTAssertNil(state.segmentStart); XCTAssertNil(state.segmentEnd)
    }
    func testDubbedHighlightUsesAcousticSubtitleBoundsWhileAuditionUsesWholePCM() throws {
        let media = try manifest(subtitleRange: (20400, 22100))
        XCTAssertTrue(media.isSupported)
        var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner)
        XCTAssertTrue(state.install(media, owner: owner, generation: generation)); XCTAssertTrue(state.selectAudioTrack(.dubbed))
        state.updateClock(20.1); XCTAssertNil(state.activeID)
        state.updateClock(20.5); XCTAssertEqual(state.activeID, 1)
        state.updateClock(22.1); XCTAssertNil(state.activeID)
        let audition = ReviewAuditionPolicy.availability(segmentID: 1, track: .dubbed, document: document(), manifest: media)
        XCTAssertEqual(audition.plan?.range, ReviewPlaybackRange(start: 20, end: 22.6))
    }
    func testSubtitleCueOutsideWholePCMOrWithDifferentTextIsRejected() throws {
        XCTAssertFalse(try manifest(subtitleRange: (19000, 22100)).isSupported)
        XCTAssertFalse(try manifest(subtitleRange: (20400, 23000)).isSupported)
        XCTAssertFalse(try manifest(subtitleRange: (20400, 22100), subtitleText: "识别出的另一份文字").isSupported)
    }
}
