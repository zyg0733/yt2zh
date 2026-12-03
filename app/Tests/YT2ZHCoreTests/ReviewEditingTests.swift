import Foundation
import XCTest
@testable import YT2ZHCore

private func document(_ token: String = "a", texts: [String] = ["一","二"], state: String = "current") -> ReviewDocument {
    let revision=String(repeating:token,count:64)
    let segments=texts.enumerated().map { index,text in
        ReviewSegment(id:index+1,start:Double(index)*2,end:Double(index)*2+1,text:"source \(index+1)",textZH:text,speaker:nil,renderedTextZH:nil)
    }
    return ReviewDocument(schemaVersion:1,revision:revision,revisionNumber:1,segments:segments,sourceMedia:"01_source.wav",
        result:ReviewResult(state:state,latestExportable:true,revision:revision,revisionNumber:1,token:String(repeating:"f",count:64),previous:nil,outputs:nil))
}

final class ReviewEditingTests: XCTestCase {
    func testEmptyStateHasNoDirtyDraft() { XCTAssertFalse(ReviewEditorState().isDirty) }
    func testDocumentValidation() { XCTAssertTrue(document().isSupported);XCTAssertFalse(ReviewDocument.validToken("x")) }
    func testLatestRequiresKnownStateEvenWhenFlagIsTrue() {
        for value in ["stale","unverified","invalid","missing","incomplete","future"] {
            XCTAssertFalse(document(state:value).canExportLatest)
        }
        XCTAssertTrue(document().canExportLatest)
    }
    func testResultRevisionMismatchCannotExport() {
        let r=ReviewResult(state:"current",latestExportable:true,revision:String(repeating:"b",count:64),revisionNumber:1,token:String(repeating:"f",count:64),previous:nil,outputs:nil)
        XCTAssertFalse(r.canExport(currentRevision:String(repeating:"a",count:64)))
    }
    func testUnknownSchemaAndBadTimelineRejected() throws {
        let d=document()
        let wrong=ReviewDocument(schemaVersion:2,revision:d.revision,revisionNumber:1,segments:d.segments,sourceMedia:nil,result:d.result)
        var state=ReviewEditorState();XCTAssertThrowsError(try state.install(wrong))
        let bad=ReviewSegment(id:1,start:.nan,end:2,text:"x",textZH:"一",speaker:nil,renderedTextZH:nil)
        let invalid=ReviewDocument(schemaVersion:1,revision:d.revision,revisionNumber:1,segments:[bad],sourceMedia:nil,result:d.result)
        XCTAssertFalse(invalid.isSupported)
    }
    func testEditingGeneratesOnlyTextPatch() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"新译文")
        XCTAssertTrue(state.canSave)
        let request=try XCTUnwrap(state.beginSave())
        let value=try XCTUnwrap(JSONSerialization.jsonObject(with:JSONEncoder().encode(request)) as? [String:Any])
        XCTAssertEqual(Set(value.keys),["base_revision","edits"])
        let first=try XCTUnwrap((value["edits"] as? [[String:Any]])?.first)
        XCTAssertEqual(Set(first.keys),["id","text_zh"])
    }
    func testSaveBusyRejectsDuplicateAndEditing() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"new")
        XCTAssertNotNil(state.beginSave());XCTAssertNil(state.beginSave())
        state.update(id:1,text:"changed while saving");XCTAssertEqual(state.segments[0].textZH,"new")
    }
    func testFailedSavePreservesTextAndBase() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"草稿");_ = state.beginSave()
        state.failed("offline")
        XCTAssertTrue(state.isDirty);XCTAssertTrue(state.canSave)
        XCTAssertEqual(state.document?.revision,document().revision);XCTAssertEqual(state.segments[0].textZH,"草稿")
    }
    func testConflictRequiresReloadNotBlindRetry() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"草稿");_ = state.beginSave()
        state.failed("conflict",conflict:true);XCTAssertFalse(state.canSave);XCTAssertTrue(state.needsRefresh)
    }
    func testSavedResponseClearsDirty() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"草稿");_ = state.beginSave()
        try state.saved(document("b",texts:["草稿","二"],state:"stale"))
        XCTAssertFalse(state.isDirty);XCTAssertTrue(state.canRegenerate);XCTAssertNil(state.draft(identity:"job"))
    }
    func testMismatchedSaveResponseNeverDropsDraft() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"草稿");_ = state.beginSave()
        XCTAssertThrowsError(try state.saved(document("b")))
        XCTAssertTrue(state.isDirty);XCTAssertEqual(state.segments[0].textZH,"草稿");XCTAssertTrue(state.needsRefresh)
    }
    func testBlankNulAndLongTextCannotSave() throws {
        for value in [" \n", "a\0b", String(repeating:"字",count:20001)] {
            var state=ReviewEditorState();try state.install(document());state.update(id:1,text:value);XCTAssertFalse(state.canSave)
        }
    }
    func testSameVersionDraftRestores() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"草稿")
        var next=ReviewEditorState();try next.install(document(),recovering:state.draft(identity:"job"))
        XCTAssertTrue(next.isDirty);XCTAssertEqual(next.segments[0].textZH,"草稿");XCTAssertTrue(next.canSave)
    }
    func testDisjointRemoteLocalChangesMerge() throws {
        var old=ReviewEditorState();try old.install(document());old.update(id:1,text:"本地一")
        var next=ReviewEditorState();try next.install(document("b",texts:["一","远端二"]),recovering:old.draft(identity:"job"))
        XCTAssertEqual(next.segments.map(\.textZH),["本地一","远端二"])
        XCTAssertTrue(next.conflicts.isEmpty);XCTAssertTrue(next.canSave)
    }
    func testConflictingSameSegmentRequiresChoice() throws {
        var old=ReviewEditorState();try old.install(document());old.update(id:1,text:"本地")
        var next=ReviewEditorState();try next.install(document("b",texts:["远端","二"]),recovering:old.draft(identity:"job"))
        XCTAssertEqual(next.conflicts,[1]);XCTAssertFalse(next.canSave)
        next.resolve(id:1,useServer:false);XCTAssertTrue(next.canSave);XCTAssertEqual(next.segments[0].textZH,"本地")
    }
    func testChoosingServerRemovesLocalChange() throws {
        var old=ReviewEditorState();try old.install(document());old.update(id:1,text:"本地")
        var next=ReviewEditorState();try next.install(document("b",texts:["远端","二"]),recovering:old.draft(identity:"job"))
        next.resolve(id:1,useServer:true);XCTAssertFalse(next.isDirty);XCTAssertEqual(next.segments[0].textZH,"远端")
    }
    func testUnresolvedConflictSurvivesAnotherRestart() throws {
        var old=ReviewEditorState();try old.install(document());old.update(id:1,text:"本地")
        var merged=ReviewEditorState();let remote=document("b",texts:["远端","二"])
        try merged.install(remote,recovering:old.draft(identity:"job"))
        var again=ReviewEditorState();try again.install(remote,recovering:merged.draft(identity:"job"))
        XCTAssertEqual(again.conflicts,[1]);XCTAssertFalse(again.canSave)
    }
    func testLostResponseRecognizesAlreadySavedText() throws {
        var old=ReviewEditorState();try old.install(document());old.update(id:1,text:"草稿")
        var next=ReviewEditorState();try next.install(document("b",texts:["草稿","二"]),recovering:old.draft(identity:"job"))
        XCTAssertFalse(next.isDirty);XCTAssertNil(next.draft(identity:"job"))
    }
    func testChangedSegmentationKeepsIncompatibleDraft() throws {
        var old=ReviewEditorState();try old.install(document());old.update(id:1,text:"不能丢")
        var next=ReviewEditorState();try next.install(document("b",texts:["不同分段"]),recovering:old.draft(identity:"job"))
        XCTAssertNotNil(next.incompatibleDraft);XCTAssertFalse(next.canSave)
        XCTAssertTrue(next.textForExport(identity:"job").contains("不能丢"))
        next.discard();XCTAssertFalse(next.isDirty)
    }
    func testUnknownDraftVersionRejectedWithoutReplacingState() throws {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"keep")
        let draft=ReviewDraft(schemaVersion:99,identity:"j",baseRevision:document().revision,baseline:document().segments,edits:document().edits,unresolvedIDs:[],savedAt:Date())
        XCTAssertThrowsError(try state.install(document("b"),recovering:draft))
        XCTAssertEqual(state.segments[0].textZH,"keep")
    }
    func testMediaPathTraversalRejected() {
        for relative in ["../secret","/etc/passwd","a/../../secret"] { XCTAssertNil(ReviewMediaLocation.url(jobDirectory:"/tmp/job",relative:relative)) }
        XCTAssertEqual(ReviewMediaLocation.url(jobDirectory:"/tmp/job",relative:"01_source.wav")?.path,"/tmp/job/01_source.wav")
    }
    func testMediaSeekRejectsInvalidAndClamps() {
        XCTAssertNil(ReviewMediaLocation.seekTime(.nan,duration:10));XCTAssertNil(ReviewMediaLocation.seekTime(-1,duration:10))
        XCTAssertEqual(ReviewMediaLocation.seekTime(25,duration:10),10)
        XCTAssertEqual(ReviewMediaLocation.seekTime(5,duration:nil),5)
    }
    private func playable(_ state: String = "current", output: String = "07_output.m4a", revision: String? = nil) -> ReviewDocument {
        let d = document(state: state)
        let result = ReviewResult(state: state, latestExportable: true, revision: revision ?? d.revision,
            revisionNumber: 1, token: String(repeating: "f", count: 64), previous: nil, outputs: ["audio": output])
        return ReviewDocument(schemaVersion: 1, revision: d.revision, revisionNumber: 1,
            segments: d.segments, sourceMedia: d.sourceMedia, result: result)
    }
    func testCurrentSavedDubbingCanBeAuditioned() {
        XCTAssertEqual(ReviewMediaLocation.currentDubbingURL(jobDirectory: "/tmp/job", document: playable())?.path,
            "/tmp/job/07_output.m4a")
    }
    func testStaleOrMismatchedDubbingIsNotOfferedAsCurrent() {
        for state in ["stale", "unverified", "invalid", "incomplete"] {
            XCTAssertNil(ReviewMediaLocation.currentDubbingURL(jobDirectory: "/tmp/job", document: playable(state)))
        }
        XCTAssertNil(ReviewMediaLocation.currentDubbingURL(jobDirectory: "/tmp/job", document: playable(revision: String(repeating: "b", count: 64))))
    }
    func testDubbingRequiresKnownMediaPath() {
        for path in ["../outside.wav", "/tmp/other.wav", "03_transcript.json", "history/07_output.wav"] {
            XCTAssertNil(ReviewMediaLocation.currentDubbingURL(jobDirectory: "/tmp/job", document: playable(output: path)))
        }
    }
    func testDubbingWithoutResultOrDirectoryIsUnavailable() {
        XCTAssertNil(ReviewMediaLocation.currentDubbingURL(jobDirectory: "/tmp/job", document: document()))
        XCTAssertNil(ReviewMediaLocation.currentDubbingURL(jobDirectory: "", document: playable()))
        XCTAssertNil(ReviewMediaLocation.currentDubbingURL(jobDirectory: "/tmp/job", document: nil))
    }
    private func withEvidence(_ value: ReviewDocument, duration: Double = 1.4) -> ReviewDocument {
        let first = value.segments[0]
        let detailed = ReviewSegment(id: first.id, start: first.start, end: first.end, text: first.text,
            textZH: first.textZH, speaker: first.speaker, renderedTextZH: "实际配音",
            ttsDuration: duration, alignRatio: 1.4, qualityFlags: ["ALIGN_REWRITTEN"],
            renderedStart: 0, renderedEnd: 1.2)
        return ReviewDocument(schemaVersion: value.schemaVersion, revision: value.revision,
            revisionNumber: value.revisionNumber, segments: [detailed] + Array(value.segments.dropFirst()),
            sourceMedia: value.sourceMedia, result: value.result)
    }
    func testLegacyReviewWithoutOptionalMetricsStillDecodes() throws {
        let old = document()
        let decoded = try JSONDecoder().decode(ReviewDocument.self, from: JSONEncoder().encode(old))
        XCTAssertTrue(decoded.isSupported)
        XCTAssertNil(decoded.segments[0].ttsDuration)
        XCTAssertNil(decoded.currentEvidence(for: 1))
    }
    func testReadOnlyEvidenceRequiresCurrentRevisionAndValidNumbers() {
        let current = withEvidence(document())
        XCTAssertEqual(current.currentEvidence(for: 1)?.ttsDuration, 1.4)
        XCTAssertEqual(current.currentEvidence(for: 1)?.renderedEnd, 1.2)
        for state in ["stale", "unverified", "invalid", "incomplete", "future"] {
            XCTAssertNil(withEvidence(document(state: state)).currentEvidence(for: 1))
        }
        for value in [Double.nan, Double.infinity, -1, 0] {
            let malformed = withEvidence(document(), duration: value)
            XCTAssertTrue(malformed.isSupported) // Source text remains editable.
            XCTAssertNil(malformed.currentEvidence(for: 1))
        }
    }
    func testDerivedMetricsDoNotChangeSourceIdentityOrDraftRecovery() throws {
        let plain = document()
        let detailed = withEvidence(plain)
        XCTAssertTrue(plain.segments[0].hasSameSource(as: detailed.segments[0]))
        var editing = ReviewEditorState(); try editing.install(plain); editing.update(id: 1, text: "未提交草稿")
        var restored = ReviewEditorState(); try restored.install(detailed, recovering: editing.draft(identity: "synthetic/job"))
        XCTAssertNil(restored.incompatibleDraft)
        XCTAssertTrue(restored.conflicts.isEmpty)
        XCTAssertEqual(restored.segments[0].textZH, "未提交草稿")
        let patch = try XCTUnwrap(restored.beginSave())
        XCTAssertEqual(patch.baseRevision, plain.revision)
        let encoded = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(patch)) as? [String: Any])
        let first = try XCTUnwrap((encoded["edits"] as? [[String: Any]])?.first)
        XCTAssertEqual(Set(first.keys), ["id", "text_zh"])
    }
    func testBoundedPlaybackRejectsEmptyIntervalsAndClampsOnlyEnd() {
        XCTAssertEqual(ReviewMediaLocation.playbackRange(start: 5, end: 8, duration: 6), ReviewPlaybackRange(start: 5, end: 6))
        XCTAssertEqual(ReviewMediaLocation.playbackRange(start: 5, end: 8, duration: .nan), ReviewPlaybackRange(start: 5, end: 8))
        for interval in [(5.0, 5.0), (6, 8), (-1, 3), (Double.nan, 4), (0, Double.infinity)] {
            XCTAssertNil(ReviewMediaLocation.playbackRange(start: interval.0, end: interval.1, duration: 6))
        }
    }
    func testRapidClipSwitchRejectsOldSeekAndEndCallbacks() {
        var playback = ReviewPlaybackState()
        let first = playback.begin(range: ReviewPlaybackRange(start: 0, end: 1))
        let secondRange = ReviewPlaybackRange(start: 2, end: 3)
        let second = playback.begin(range: secondRange)
        XCTAssertFalse(playback.accepts(first))
        XCTAssertFalse(playback.finish(first))
        XCTAssertTrue(playback.accepts(second))
        XCTAssertEqual(playback.range, secondRange)
        XCTAssertTrue(playback.finish(second))
        XCTAssertFalse(playback.accepts(second))
        XCTAssertTrue(playback.isFinished)
        XCTAssertEqual(playback.range, secondRange) // Toggle may replay this clip.
        XCTAssertFalse(playback.finish(second))
    }
    func testSourceSwitchOrCloseInvalidatesQueuedPlaybackCallbacks() {
        var playback = ReviewPlaybackState()
        let request = playback.begin(range: ReviewPlaybackRange(start: 0, end: 1))
        playback.stop()
        XCTAssertFalse(playback.accepts(request))
        XCTAssertFalse(playback.finish(request))
        XCTAssertNil(playback.range)
        XCTAssertFalse(playback.isFinished)
        let new = playback.begin(range: nil)
        XCTAssertTrue(playback.accepts(new))
        XCTAssertFalse(playback.accepts(request))
    }
}

final class ReviewDraftStoreTests: XCTestCase, @unchecked Sendable {
    private func directory() throws -> URL {
        let path=FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at:path,withIntermediateDirectories:true)
        addTeardownBlock { try? FileManager.default.removeItem(at:path) };return path
    }
    private func draft(_ identity: String = "job/root/甲") throws -> ReviewDraft {
        var state=ReviewEditorState();try state.install(document());state.update(id:1,text:"私密草稿\n你好👩🏽‍💻")
        return try XCTUnwrap(state.draft(identity:identity))
    }
    func testRoundTripAndExplicitRemove() async throws {
        let store=ReviewDraftStore(directory:try directory());let value=try draft()
        try await store.save(value);let loaded=try await store.load(identity:value.identity);XCTAssertEqual(loaded,value)
        try await store.remove(identity:value.identity);let empty=try await store.load(identity:value.identity);XCTAssertNil(empty)
    }
    func testDifferentJobRootsDoNotShareDraft() async throws {
        let store=ReviewDraftStore(directory:try directory());try await store.save(draft("root1/job"))
        let other=try await store.load(identity:"root2/job");XCTAssertNil(other)
    }
    func testCorruptDraftIsNotOverwritten() async throws {
        let dir=try directory();let store=ReviewDraftStore(directory:dir);let value=try draft()
        try await store.save(value)
        let file=try XCTUnwrap(FileManager.default.contentsOfDirectory(at:dir,includingPropertiesForKeys:nil).first)
        try Data("broken".utf8).write(to:file)
        do { try await store.save(value);XCTFail("must reject") } catch {}
        XCTAssertEqual(try String(contentsOf:file,encoding:.utf8),"broken")
    }
    func testMismatchedIdentityIsNotOverwritten() async throws {
        let dir=try directory();let store=ReviewDraftStore(directory:dir);let value=try draft()
        try await store.save(value)
        let file=try XCTUnwrap(FileManager.default.contentsOfDirectory(at:dir,includingPropertiesForKeys:nil).first)
        var raw=try XCTUnwrap(JSONSerialization.jsonObject(with:Data(contentsOf:file)) as? [String:Any]);raw["identity"]="another"
        try JSONSerialization.data(withJSONObject:raw).write(to:file)
        do { _ = try await store.load(identity:value.identity);XCTFail("must reject") } catch {}
    }
    func testSymlinkTargetCannotBeOverwritten() async throws {
        let dir=try directory();let store=ReviewDraftStore(directory:dir);let value=try draft()
        try await store.save(value)
        let file=try XCTUnwrap(FileManager.default.contentsOfDirectory(at:dir,includingPropertiesForKeys:nil).first)
        let original=dir.appendingPathComponent("private.txt");try Data("PRIVATE".utf8).write(to:original)
        try FileManager.default.removeItem(at:file);try FileManager.default.createSymbolicLink(at:file,withDestinationURL:original)
        do { try await store.save(value);XCTFail("must reject") } catch {}
        XCTAssertEqual(try String(contentsOf:original,encoding:.utf8),"PRIVATE")
    }
    func testAtomicWritesLeaveOnlyOnePrivateJSON() async throws {
        let dir=try directory();let store=ReviewDraftStore(directory:dir);let value=try draft()
        for _ in 0..<3 { try await store.save(value) }
        let files=try FileManager.default.contentsOfDirectory(at:dir,includingPropertiesForKeys:nil)
        XCTAssertEqual(files.count,1)
        let attributes=try FileManager.default.attributesOfItem(atPath:files[0].path)
        XCTAssertEqual((attributes[.posixPermissions] as? NSNumber)?.intValue,0o600)
    }
}
