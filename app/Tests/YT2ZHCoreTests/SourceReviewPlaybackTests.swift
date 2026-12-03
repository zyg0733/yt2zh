import XCTest
@testable import YT2ZHCore

final class SourceReviewPlaybackTests: XCTestCase {
    private func document(revision: String = "a", audio: String = "d", text: String = "Original",
                          translation: String? = nil) -> SourceReviewDocument {
        SourceReviewDocument(schemaVersion: 1, revision: String(repeating: revision, count: 64), revisionNumber: 0,
            transcriptSHA256: String(repeating: "c", count: 64), sourceAudioSHA256: String(repeating: audio, count: 64),
            segments: [SourceReviewSegment(id: 1, start: 1, end: 3, originalText: "Original", text: text,
                speaker: nil, changed: text != "Original", timingStatus: text == "Original" ? "asr_original" : "revised_segment_only")],
            translationRevision: translation.map { String(repeating: $0, count: 64) },
            translationState: translation == nil ? "missing" : "stale", canRetranslate: true)
    }
    private func manifest(token: String = "a", lease: String? = "source-lease", inode: Int64 = 2,
                          withTranslation: Bool = false) -> MediaManifest {
        let file = ManifestMediaFile(path: "/tmp/source-review-synthetic.wav", relativePath: "01_source.wav",
            identity: MediaFileIdentity(sizeBytes: 1000, device: 1, inode: inode, modifiedNS: 3, changedNS: 4),
            current: true, playable: true, scope: "file_identity_not_decode_or_perceptual")
        let revision = withTranslation ? String(repeating: "b", count: 64) : nil
        return MediaManifest(schemaVersion: 1, revision: revision, revisionNumber: withTranslation ? 1 : nil,
            resultToken: revision, resultState: withTranslation ? "current" : "missing", resultCurrent: withTranslation,
            quality: ManifestQuality(status: "pass", reportToken: revision, requiresAcknowledgement: false, scope: "synthetic"),
            sourceVideo: nil, sourceAudio: file, dubbedAudio: withTranslation ? file : nil, referenceAudio: nil,
            cues: ManifestCues(source: [], rendered: []), manifestToken: String(repeating: token, count: 64), leaseID: lease)
    }
    private func availability(_ document: SourceReviewDocument, _ binding: SourceReviewPlaybackBinding?,
                              _ manifest: MediaManifest, id: Int = 1, duration: Double = 4,
                              audio: Bool = true, busy: Bool = false) -> SourceReviewAuditionAvailability {
        SourceReviewPlaybackPolicy.availability(segmentID: id, document: document, binding: binding,
            manifest: manifest, duration: duration, hasOriginalAudio: audio, workspaceUnavailable: busy)
    }
    func testSourceAuditionWorksBeforeTranslationWithoutInventingRevisionOrCues() throws {
        let doc = document(), media = manifest()
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        XCTAssertNil(media.revision); XCTAssertTrue(media.cues.source.isEmpty)
        XCTAssertEqual(availability(doc, binding, media).plan?.range, ReviewPlaybackRange(start: 1, end: 3))
    }
    func testOldTranslationDoesNotPreventOriginalAudition() throws {
        let doc = document(translation: "b"), media = manifest(withTranslation: true)
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        XCTAssertEqual(availability(doc, binding, media).plan?.segmentID, 1)
    }
    func testDifferentRevalidatedSourceRevisionCannotBind() {
        XCTAssertNil(SourceReviewPlaybackPolicy.bind(document: document(),
            revalidated: document(revision: "e", text: "Corrected"), manifest: manifest()))
    }
    func testChangedSourceAudioBasisCannotBind() {
        XCTAssertNil(SourceReviewPlaybackPolicy.bind(document: document(), revalidated: document(audio: "e"), manifest: manifest()))
    }
    func testSavedSourceChangeInvalidatesExistingBinding() throws {
        let doc = document(), media = manifest()
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        XCTAssertNil(availability(document(revision: "e", text: "Corrected"), binding, media).plan)
    }
    func testDifferentLeaseManifestOrMediaFileCannotReuseBinding() throws {
        let doc = document(), media = manifest()
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        for changed in [manifest(lease: "another-lease"), manifest(token: "e"), manifest(inode: 9)] {
            XCTAssertNil(availability(doc, binding, changed).plan)
        }
    }
    func testMissingOrMalformedLeaseCannotBind() {
        let doc = document()
        for lease in [nil, "", "../outside"] as [String?] {
            XCTAssertNil(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: manifest(lease: lease)))
        }
        XCTAssertNil(SourceReviewPlaybackPolicy.bind(document: document(revision: "z"), revalidated: document(revision: "z"), manifest: manifest()))
    }
    func testMissingSegmentOrOutOfMediaRangeIsUnavailable() throws {
        let doc = document(), media = manifest()
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        XCTAssertNil(availability(doc, binding, media, id: 99).plan)
        for duration in [0, 2.99, Double.nan, Double.infinity] {
            XCTAssertNil(availability(doc, binding, media, duration: duration).plan)
        }
        XCTAssertNotNil(availability(doc, binding, media, duration: 3).plan)
    }
    func testNoAudioOrUnavailableWorkspaceDoesNotYieldPlaybackPlan() throws {
        let doc = document(), media = manifest()
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        XCTAssertNil(availability(doc, binding, media, audio: false).plan)
        XCTAssertNil(availability(doc, binding, media, busy: true).plan)
    }
    func testAuditionKeepsUnsavedSourceDraftSeparate() throws {
        var editor = SourceReviewEditorState(); let doc = document(), media = manifest()
        try editor.install(doc); editor.update(id: 1, text: "Unsubmitted correction")
        let binding = try XCTUnwrap(SourceReviewPlaybackPolicy.bind(document: doc, revalidated: doc, manifest: media))
        XCTAssertNotNil(availability(try XCTUnwrap(editor.document), binding, media).plan)
        XCTAssertTrue(editor.isDirty); XCTAssertEqual(editor.segments[0].text, "Unsubmitted correction")
        XCTAssertEqual(editor.document?.segments[0].text, "Original")
    }
    func testSourceOnlySessionCannotSwitchToDubbedAndNextNormalSessionCan() {
        var policy = PlaybackSessionPolicy(); let owner = UUID(), media = manifest(withTranslation: true)
        var generation = policy.begin(owner: owner, sourceOnly: true)
        XCTAssertTrue(policy.install(media, owner: owner, generation: generation)); XCTAssertTrue(media.canPlayDubbed)
        XCTAssertFalse(policy.selectAudioTrack(.dubbed)); XCTAssertEqual(policy.audioTrack, .original)
        generation = policy.begin(owner: owner)
        XCTAssertTrue(policy.install(media, owner: owner, generation: generation))
        XCTAssertTrue(policy.selectAudioTrack(.dubbed))
    }
    func testSourceChangedAndConflictFiltersKeepTheirSeparateMeaning() {
        let original = document().segments[0], changed = document(text: "Corrected").segments[0]
        XCTAssertFalse(SourceReviewRowFilter.changed.matches(original, hasConflict: true))
        XCTAssertTrue(SourceReviewRowFilter.changed.matches(changed, hasConflict: false))
        XCTAssertFalse(SourceReviewRowFilter.conflicts.matches(changed, hasConflict: false))
        XCTAssertTrue(SourceReviewRowFilter.conflicts.matches(original, hasConflict: true))
        XCTAssertTrue(SourceReviewRowFilter.all.matches(original, hasConflict: false))
    }
}
