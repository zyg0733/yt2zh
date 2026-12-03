import XCTest
@testable import YT2ZHCore

final class SourceStructureTests: XCTestCase {
    private func document(_ text: String = "Hello world") -> SourceReviewDocument {
        let window = SourceReviewWindow(index: 0, start: 0, end: 8, method: "pcm_energy_v1")
        let rows = [(1, 0.0, 4.0, text), (2, 4.0, 8.0, "Second line")].map { id, start, end, text in
            SourceReviewSegment(id: id, start: start, end: end, originalText: text, text: text, speaker: nil,
                changed: false, timingStatus: "asr_original", position: id, originIDs: [id], parentIDs: [],
                originalStart: start, originalEnd: end, structureKind: "original", timingKind: "original", layoutChanged: false, sourceWindow: window)
        }
        return SourceReviewDocument(schemaVersion: 1, revision: String(repeating: "a", count: 64), revisionNumber: 0,
            transcriptSHA256: String(repeating: "c", count: 64), sourceAudioSHA256: String(repeating: "d", count: 64), segments: rows,
            translationRevision: nil, translationState: "missing", canRetranslate: true, structureVersion: 1, maxSegmentID: 2,
            editStart: 0, editEnd: 8, editBoundKind: "pcm", canEditStructure: true,
            originalSegments: rows.map { .init(id: $0.id, start: $0.start, end: $0.end, text: $0.text, speaker: nil, sourceWindow: window) })
    }
    private func saved(_ base: SourceReviewDocument, layout: SourceStructureLayout) -> SourceReviewDocument {
        SourceReviewDocument(schemaVersion: 1, revision: String(repeating: "b", count: 64), revisionNumber: 1,
            transcriptSHA256: base.transcriptSHA256, sourceAudioSHA256: base.sourceAudioSHA256, segments: layout.segments,
            translationRevision: nil, translationState: "missing", canRetranslate: true, structureVersion: 1,
            maxSegmentID: layout.maxSegmentID, editStart: base.editStart, editEnd: base.editEnd, editBoundKind: base.editBoundKind,
            canEditStructure: true, originalSegments: base.originalSegments)
    }
    func testSplitPreservesOrderStableUntouchedIDAndSource() throws {
        let layout = try SourceStructurePolicy.applying([.split(id: 1, splitAt: 5, at: 2)], to: document())
        XCTAssertEqual(layout.segments.map(\.id), [3, 4, 2]); XCTAssertEqual(layout.maxSegmentID, 4)
        XCTAssertEqual(layout.segments.map(\.position), [1, 2, 3])
        XCTAssertEqual(layout.segments[0].text, "Hello"); XCTAssertEqual(layout.segments[1].text, "world")
        XCTAssertEqual(layout.segments[0].originIDs, [1]); XCTAssertEqual(layout.segments[0].parentIDs, [1])
        XCTAssertEqual(layout.segments[2].text, "Second line")
        XCTAssertTrue(saved(document(), layout: layout).isSupported)
    }
    func testSplitUsesUnicodeScalarOffsetWithoutDroppingBytes() throws {
        let layout = try SourceStructurePolicy.applying([.split(id: 1, splitAt: 2, at: 2)], to: document("A😀B"))
        XCTAssertEqual(layout.segments[0].text, "A😀"); XCTAssertEqual(layout.segments[1].text, "B")
    }
    func testInvalidSplitAndExhaustedIDsDoNotChangeBase() throws {
        let base = document()
        for op in [SourceStructureOperation.split(id: 1, splitAt: 0, at: 2), .split(id: 1, splitAt: 5, at: 4), .split(id: 1, splitAt: 99, at: 2)] {
            XCTAssertThrowsError(try SourceStructurePolicy.applying([op], to: base))
        }
        var exhausted = base; exhausted.maxSegmentID = 2_147_483_647
        XCTAssertThrowsError(try SourceStructurePolicy.applying([.split(id: 1, splitAt: 5, at: 2)], to: exhausted))
        XCTAssertEqual(base.segments.map(\.id), [1, 2])
    }
    func testMergeSplitChildrenDeduplicatesImmutableOriginalText() throws {
        let layout = try SourceStructurePolicy.applying([.split(id: 1, splitAt: 5, at: 2), .merge(ids: [3, 4])], to: document())
        XCTAssertEqual(layout.segments.map(\.id), [5, 2]); XCTAssertEqual(layout.segments[0].originalText, "Hello world")
        XCTAssertEqual(layout.segments[0].originIDs, [1]); XCTAssertEqual(layout.segments[0].parentIDs, [3, 4])
    }
    func testMergeAdjacentOriginalsPreservesSourceMapping() throws {
        let layout = try SourceStructurePolicy.applying([.merge(ids: [1, 2])], to: document())
        XCTAssertEqual(layout.segments[0].id, 3); XCTAssertEqual(layout.segments[0].originIDs, [1, 2])
        XCTAssertEqual(layout.segments[0].originalText, "Hello world Second line")
        XCTAssertThrowsError(try SourceStructurePolicy.applying([.merge(ids: [2, 1])], to: document()))
    }
    func testRetimeBoundsOverlapAndNonfiniteAreRejected() throws {
        for op in [SourceStructureOperation.retime(id: 1, start: -1, end: 2), .retime(id: 1, start: 0, end: 5), .retime(id: 2, start: 3, end: 7), .retime(id: 1, start: 0, end: .nan)] {
            XCTAssertThrowsError(try SourceStructurePolicy.applying([op], to: document()))
        }
        let layout = try SourceStructurePolicy.applying([.retime(id: 1, start: 0.5, end: 3.5)], to: document())
        XCTAssertEqual(layout.segments[0].id, 1); XCTAssertEqual(layout.segments[0].timingKind, "manual")
        XCTAssertEqual(layout.segments[0].originalStart, 0); XCTAssertEqual(layout.segments[0].layoutChanged, true)
    }
    func testUnavailableBoundsRemainReadableButNotEditable() throws {
        var value = document(); value.canEditStructure = false; value.editStart = nil; value.editEnd = nil; value.editBoundKind = "unavailable"
        XCTAssertTrue(value.isSupported)
        XCTAssertThrowsError(try SourceStructurePolicy.applying([.retime(id: 1, start: 1, end: 2)], to: value))
    }
    func testStructureRequestCarriesBothCASAndMaximumWithExplicitNull() throws {
        let request = SourceStructureSaveRequest(baseRevision: document().revision, baseTranslationRevision: nil,
            baseMaxSegmentID: 2, operations: [.split(id: 1, splitAt: 5, at: 2)])
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as? [String: Any])
        XCTAssertTrue(json["base_translation_revision"] is NSNull); XCTAssertEqual(json["base_max_segment_id"] as? Int, 2)
        XCTAssertEqual(try JSONDecoder().decode([SourceStructureOperation].self, from: JSONSerialization.data(withJSONObject: json["operations"]!)), request.operations)
    }
    func testTextEditsBeforeAndAfterSplitAreRecordedInOrder() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "Changed original")
        try state.applyStructure(.split(id: 1, splitAt: 7, at: 2))
        state.update(id: 4, text: "last change")
        let request = try XCTUnwrap(state.beginStructureSave())
        XCTAssertEqual(request.operations, [.text(id: 1, text: "Changed original"), .split(id: 1, splitAt: 7, at: 2), .text(id: 4, text: "last change")])
    }
    func testTimeOnlyDraftIsDirtyAndSurvivesRoundTrip() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        try state.applyStructure(.retime(id: 1, start: 0.5, end: 3.5))
        XCTAssertTrue(state.isDirty); XCTAssertTrue(state.hasPendingStructure); XCTAssertNil(state.beginSave())
        let draft = try XCTUnwrap(state.draft(identity: "source"))
        let decoded = try JSONDecoder().decode(SourceReviewDraft.self, from: JSONEncoder().encode(draft))
        var restored = SourceReviewEditorState(); try restored.install(document(), draft: decoded)
        XCTAssertTrue(restored.isDirty); XCTAssertEqual(restored.segments[0].start, 0.5)
        XCTAssertEqual(restored.beginStructureSave()?.operations, [.retime(id: 1, start: 0.5, end: 3.5)])
    }
    func testRemoteLayoutChangePreservesIncompatibleDraftForExport() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        try state.applyStructure(.retime(id: 1, start: 0.5, end: 3.5))
        let draft = state.draft(identity: "source")
        let other = try SourceStructurePolicy.applying([.split(id: 2, splitAt: 6, at: 6)], to: document())
        try state.install(saved(document(), layout: other), draft: draft)
        XCTAssertNotNil(state.incompatibleDraft); XCTAssertFalse(state.canSave); XCTAssertTrue(state.exportText.contains("0.5–3.5"))
    }
    func testLedgerAdvanceWithoutRevisionChangeBlocksStructuralDraft() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        try state.applyStructure(.split(id: 1, splitAt: 5, at: 2))
        let draft = state.draft(identity: "source")
        var fresh = document(); fresh.maxSegmentID = 5
        try state.install(fresh, draft: draft)
        XCTAssertNotNil(state.incompatibleDraft); XCTAssertFalse(state.canSave)
    }
    func testLostStructureSaveReconcilesExactLayoutWithoutReplay() throws {
        var state = SourceReviewEditorState(); let base = document(); try state.install(base)
        try state.applyStructure(.split(id: 1, splitAt: 5, at: 2))
        let request = try XCTUnwrap(state.beginStructureSave()); state.failed("lost", refresh: true)
        let draft = state.draft(identity: "source")
        let layout = try SourceStructurePolicy.applying(request.operations, to: base)
        try state.install(saved(base, layout: layout), draft: draft)
        XCTAssertFalse(state.isDirty); XCTAssertFalse(state.hasPendingStructure); XCTAssertFalse(state.needsRefresh)
    }
    func testMismatchedStructureSaveRetainsIntentAndRequiresRead() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        try state.applyStructure(.retime(id: 1, start: 0.5, end: 3.5)); _ = state.beginStructureSave()
        XCTAssertThrowsError(try state.saved(document()))
        XCTAssertTrue(state.needsRefresh); XCTAssertTrue(state.hasPendingStructure)
    }
    func testOperationLimitAndDuplicateMergeIDsAreRejected() throws {
        XCTAssertThrowsError(try SourceStructurePolicy.applying(Array(repeating: .text(id: 1, text: "same"), count: 1001), to: document()))
        XCTAssertThrowsError(try SourceStructurePolicy.applying([.merge(ids: [1, 1])], to: document()))
    }
    func testLayoutChangeAppearsInChangedFilterWithoutTextChange() throws {
        let row = try SourceStructurePolicy.applying([.retime(id: 1, start: 0.5, end: 3.5)], to: document()).segments[0]
        XCTAssertFalse(row.changed); XCTAssertTrue(SourceReviewRowFilter.changed.matches(row, hasConflict: false))
    }
    func testSplitKeepsSingleOriginWhitespaceExactly() throws {
        let layout = try SourceStructurePolicy.applying([.split(id: 1, splitAt: 6, at: 2)], to: document(" Hello world "))
        XCTAssertEqual(layout.segments[0].originalText, " Hello world ")
        XCTAssertEqual(layout.segments[1].originalText, " Hello world ")
    }
    func testIncompleteTextInStructureDraftIsPreservedButCannotSave() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        try state.applyStructure(.retime(id: 1, start: 0.5, end: 3.5)); state.update(id: 1, text: "")
        let draft = try XCTUnwrap(state.draft(identity: "source"))
        var restored = SourceReviewEditorState(); try restored.install(document(), draft: draft)
        XCTAssertEqual(restored.segments[0].text, ""); XCTAssertFalse(restored.canSave); XCTAssertTrue(restored.hasPendingStructure)
    }
    func testDifferentSpeakerAndSourceWindowCannotMerge() throws {
        for mode in ["speaker", "window"] {
            var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(document())) as? [String: Any])
            var rows = try XCTUnwrap(json["segments"] as? [[String: Any]])
            var originals = try XCTUnwrap(json["original_segments"] as? [[String: Any]])
            if mode == "speaker" { rows[1]["speaker"] = "other"; originals[1]["speaker"] = "other" }
            else {
                let window: [String: Any] = ["index": 1, "start": 4, "end": 8, "method": "pcm_energy_v1"]
                rows[1]["source_window"] = window; originals[1]["source_window"] = window
            }
            json["segments"] = rows; json["original_segments"] = originals
            let doc = try JSONDecoder().decode(SourceReviewDocument.self, from: JSONSerialization.data(withJSONObject: json))
            XCTAssertTrue(doc.isSupported)
            XCTAssertThrowsError(try SourceStructurePolicy.applying([.merge(ids: [1, 2])], to: doc))
        }
    }
    func testCanonicallyEquivalentEditRetainsExactUTF8Intent() throws {
        let base = document("é original")
        var state = SourceReviewEditorState(); try state.install(base)
        state.update(id: 1, text: "e\u{301} original")
        XCTAssertTrue(state.isDirty)
        try state.applyStructure(.retime(id: 1, start: 0.5, end: 3.5))
        let request = try XCTUnwrap(state.beginStructureSave())
        let layout = try SourceStructurePolicy.applying(request.operations, to: base)
        XCTAssertEqual(Array(layout.segments[0].text.utf8), Array("e\u{301} original".utf8))
        XCTAssertTrue(layout.segments[0].changed)
        XCTAssertFalse(SourceStructurePolicy.sameRows(layout.segments, base.segments))
    }
    func testProblemNavigationUsesLayoutOrderWithNonascendingStableIDs() {
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [3, 4, 2], after: 4), 2)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [7, 2], after: 4, order: [1, 7, 4, 2]), 2)
        XCTAssertEqual(ReviewProblemPolicy.nextProblem(ids: [7, 2], after: 4, backwards: true, order: [1, 7, 4, 2]), 7)
    }
    func testMergePreservesOuterWhitespaceAndRepairsOnlyJoin() throws {
        let layout = try SourceStructurePolicy.applying([.text(id: 2, text: "  B  "), .merge(ids: [1, 2])], to: document(" A  "))
        XCTAssertEqual(layout.segments[0].text, " A B  ")
        XCTAssertEqual(layout.segments[0].originalText, "A Second line")
        XCTAssertEqual(SourceStructurePolicy.trim("\u{1c} A \u{1f}"), "A")
    }
    func testOrderedOverlapCanMergeButParentSplitCannotOverlapNeighbor() throws {
        var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(document())) as? [String: Any])
        var rows = try XCTUnwrap(json["segments"] as? [[String: Any]])
        var original = try XCTUnwrap(json["original_segments"] as? [[String: Any]])
        rows[1]["start"] = 3; rows[1]["original_start"] = 3; original[1]["start"] = 3
        json["segments"] = rows; json["original_segments"] = original
        let doc = try JSONDecoder().decode(SourceReviewDocument.self, from: JSONSerialization.data(withJSONObject: json))
        let merged = try SourceStructurePolicy.applying([.merge(ids: [1, 2])], to: doc)
        XCTAssertEqual(merged.segments[0].start, 0); XCTAssertEqual(merged.segments[0].end, 8)
        XCTAssertThrowsError(try SourceStructurePolicy.applying([.split(id: 1, splitAt: 5, at: 2)], to: doc))
    }
}
