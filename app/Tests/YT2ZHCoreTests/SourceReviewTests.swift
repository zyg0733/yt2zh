import XCTest
@testable import YT2ZHCore

final class SourceReviewTests: XCTestCase, @unchecked Sendable {
    private func document(_ text: String = "Original", revision: String = "a", translation: String? = "b", original: String = "Original") -> SourceReviewDocument {
        SourceReviewDocument(schemaVersion: 1, revision: String(repeating: revision, count: 64), revisionNumber: revision == "a" ? 0 : 1,
            transcriptSHA256: String(repeating: "c", count: 64), sourceAudioSHA256: String(repeating: "d", count: 64),
            segments: [SourceReviewSegment(id: 1, start: 1, end: 3, originalText: original, text: text, speaker: nil,
                changed: text != original, timingStatus: text == original ? "asr_original" : "revised_segment_only")],
            translationRevision: translation.map { String(repeating: $0, count: 64) }, translationState: translation == nil ? "missing" : "stale", canRetranslate: true)
    }
    func testSourceContractRejectsMalformedEvidence() throws {
        let valid = document(); XCTAssertTrue(valid.isSupported)
        var value = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(valid)) as? [String: Any])
        var rows = try XCTUnwrap(value["segments"] as? [[String: Any]])
        rows[0]["changed"] = true; value["segments"] = rows
        XCTAssertFalse(try JSONDecoder().decode(SourceReviewDocument.self, from: JSONSerialization.data(withJSONObject: value)).isSupported)
        rows[0]["changed"] = false; rows[0]["text"] = "\0bad"; value["segments"] = rows
        XCTAssertFalse(try JSONDecoder().decode(SourceReviewDocument.self, from: JSONSerialization.data(withJSONObject: value)).isSupported)
        XCTAssertFalse(document("", translation: nil).isSupported)
    }
    func testImportedSubtitlesCanBeReviewedWithoutAnAudioHash() throws {
        var value = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(document())) as? [String: Any])
        var rows = try XCTUnwrap(value["segments"] as? [[String: Any]])
        rows[0]["timing_status"] = "imported_subtitle"
        value["segments"] = rows
        value.removeValue(forKey: "source_audio_sha256")
        XCTAssertFalse(try JSONDecoder().decode(SourceReviewDocument.self, from: JSONSerialization.data(withJSONObject: value)).isSupported)
        value["source_subtitle_sha256"] = String(repeating: "d", count: 64)
        let imported = try JSONDecoder().decode(SourceReviewDocument.self, from: JSONSerialization.data(withJSONObject: value))
        XCTAssertTrue(imported.isSupported)
        XCTAssertFalse(imported.sameOriginal(as: document()))
    }
    func testExplicitNullTranslationCASIsEncodedForBothMutations() throws {
        let request = SourceReviewBase(baseRevision: document().revision, baseTranslationRevision: nil)
        let saved = SourceReviewSaveRequest(baseRevision: request.baseRevision, baseTranslationRevision: nil, edits: document().edits)
        for data in [try JSONEncoder().encode(request), try JSONEncoder().encode(saved)] {
            let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
            XCTAssertTrue(object["base_translation_revision"] is NSNull)
            XCTAssertEqual(object["base_revision"] as? String, document().revision)
        }
    }
    func testSaveUsesBothCurrentTokensAndDoesNotChangeOriginal() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "Corrected")
        XCTAssertFalse(state.canRetranslate)
        let request = try XCTUnwrap(state.beginSave())
        XCTAssertEqual(request.baseRevision, document().revision)
        XCTAssertEqual(request.baseTranslationRevision, document().translationRevision)
        XCTAssertEqual(request.edits, [SourceReviewEdit(id: 1, text: "Corrected")])
        XCTAssertEqual(state.segments[0].originalText, "Original")
        try state.saved(document("Corrected", revision: "e"))
        XCTAssertFalse(state.isDirty); XCTAssertTrue(state.canRetranslate)
    }
    func testLostSaveResponseRequiresRefreshAndReconcilesExactPersistedDraft() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "Corrected"); _ = state.beginSave()
        state.failed("lost response", refresh: true)
        XCTAssertFalse(state.canSave); XCTAssertFalse(state.canRetranslate)
        let draft = try XCTUnwrap(state.draft(identity: "source"))
        try state.install(document("Corrected", revision: "e"), draft: draft)
        XCTAssertFalse(state.isDirty); XCTAssertFalse(state.needsRefresh); XCTAssertNil(state.draft(identity: "source"))
    }
    func testConcurrentSourceConflictCannotSaveUntilResolved() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "My fix")
        let draft = try XCTUnwrap(state.draft(identity: "source"))
        try state.install(document("Their fix", revision: "e", translation: "f"), draft: draft)
        XCTAssertEqual(state.conflicts, [1]); XCTAssertFalse(state.canSave)
        state.resolve(id: 1, useServer: false)
        let request = try XCTUnwrap(state.beginSave())
        XCTAssertEqual(request.baseTranslationRevision, String(repeating: "f", count: 64))
        XCTAssertEqual(request.edits[0].text, "My fix")
    }
    func testOriginalASRChangePreservesIncompatibleDraftForExport() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "My fix")
        let draft = try XCTUnwrap(state.draft(identity: "source"))
        try state.install(document("New ASR", original: "New ASR"), draft: draft)
        XCTAssertNotNil(state.incompatibleDraft); XCTAssertFalse(state.canSave); XCTAssertFalse(state.canRetranslate)
        XCTAssertTrue(state.exportText.contains("My fix")); XCTAssertEqual(state.draft(identity: "source"), draft)
    }
    func testMismatchedSaveResponseRetainsDraftAndRequiresRead() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "My fix"); _ = state.beginSave()
        XCTAssertThrowsError(try state.saved(document("Another text", revision: "e")))
        XCTAssertTrue(state.needsRefresh); XCTAssertEqual(state.edits[0].text, "My fix"); XCTAssertTrue(state.isDirty)
    }
    func testTranslationTokenChangeWithoutSourceChangeRebasesSafely() throws {
        var state = SourceReviewEditorState(); try state.install(document())
        state.update(id: 1, text: "My fix")
        let draft = state.draft(identity: "source")
        try state.install(document(translation: "f"), draft: draft)
        XCTAssertTrue(state.conflicts.isEmpty)
        XCTAssertEqual(state.beginSave()?.baseTranslationRevision, String(repeating: "f", count: 64))
    }
    func testSourceDraftStorePreservesMalformedFileAndRestrictsPermissions() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let store = SourceReviewDraftStore(directory: root)
        var state = SourceReviewEditorState(); try state.install(document()); state.update(id: 1, text: "My fix")
        let draft = try XCTUnwrap(state.draft(identity: "source")); try await store.save(draft)
        let restored = try await store.load(identity: "source"); XCTAssertEqual(restored, draft)
        let file = try XCTUnwrap(FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil).first)
        XCTAssertEqual(try FileManager.default.attributesOfItem(atPath: file.path)[.posixPermissions] as? Int, 0o600)
        try Data("broken draft".utf8).write(to: file)
        do { try await store.save(draft); XCTFail("must preserve unreadable recovery draft") } catch {}
        XCTAssertEqual(try String(contentsOf: file, encoding: .utf8), "broken draft")
    }
    func testOldTranslationBlockedAfterSourceRevisionButLocalDraftPreserved() throws {
        let row = ReviewSegment(id: 1, start: 1, end: 3, text: "Original", textZH: "原文", speaker: nil, renderedTextZH: nil)
        var doc = ReviewDocument(schemaVersion: 1, revision: String(repeating: "a", count: 64), revisionNumber: 1,
            segments: [row], sourceMedia: nil, result: ReviewResult(state: "stale", latestExportable: false, revision: nil, revisionNumber: nil, token: nil, previous: nil, outputs: nil))
        var state = ReviewEditorState(); try state.install(doc)
        state.update(id: 1, text: "我的译文")
        let draft = state.draft(identity: "translation")
        doc.sourceCurrent = false; doc.sourceRevision = String(repeating: "c", count: 64)
        try state.install(doc, recovering: draft)
        XCTAssertEqual(state.segments[0].textZH, "我的译文"); XCTAssertTrue(state.isDirty)
        XCTAssertFalse(state.canSave); XCTAssertFalse(state.canRegenerate); XCTAssertFalse(doc.canExportLatest)
        doc.sourceCurrent = true
        XCTAssertFalse(doc.sourceIsCurrent, "mismatched source tokens cannot become current from a flag alone")
    }
    func testSourceEditorAvailableBeforeTranslationAndBlockedWhileRunningOrModal() {
        var context = DesktopContext(serviceReady: true, hasSelection: true, selectionTerminal: true, sourceReviewAvailable: true)
        XCTAssertTrue(context.permits(.sourceReview)); XCTAssertFalse(context.permits(.review))
        context.selectionTerminal = false; XCTAssertFalse(context.permits(.sourceReview))
        context.selectionAwaitingReview = true; XCTAssertTrue(context.permits(.sourceReview))
        context.modalPresented = true; XCTAssertFalse(context.permits(.sourceReview))
    }
}
