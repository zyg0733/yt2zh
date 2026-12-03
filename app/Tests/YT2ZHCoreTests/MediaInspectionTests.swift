import Foundation
import XCTest
@testable import YT2ZHCore

private func inspectionReport(duration: Double = 3.25, audio: Bool = true, video: Bool = false,
                              output: String = "m4a", disk: MediaDiskBudget? = nil) -> MediaInspectionReport {
    MediaInspectionReport(sourceKind:"local",durationSeconds:duration,hasAudio:audio,hasVideo:video,
        sizeBytes:1024,effectiveOutput:output,
        disk:disk ?? MediaDiskBudget(freeBytes:100,minimumBytes:20,recommendedBytes:80,status:.sufficient),
        warnings:[])
}

final class MediaInspectionTests: XCTestCase {
    private let connection = UUID()
    private func key(_ source: String = "synthetic.wav", output: String = "m4a",
                     connection: UUID? = nil) -> MediaInspectionRequestKey {
        MediaInspectionRequestKey(source:source,output:output,connectionIdentity:connection ?? self.connection)
    }

    func testDecodeAuthenticatedEndpointResponseFields() throws {
        let data = Data(#"{"schema_version":1,"scope":"metadata_not_full_decode_or_quality","source_kind":"local","duration_seconds":3.25,"has_audio":true,"has_video":false,"size_bytes":1024,"effective_output":"m4a","disk":{"free_bytes":100,"minimum_bytes":20,"recommended_bytes":80,"status":"sufficient"},"warnings":["synthetic warning"]}"#.utf8)
        let report = try JSONDecoder().decode(MediaInspectionReport.self,from:data)
        XCTAssertTrue(report.isSupported); XCTAssertTrue(report.canCreate)
        XCTAssertEqual(report.durationSeconds,3.25); XCTAssertEqual(report.sizeBytes,1024)
        XCTAssertEqual(report.disk.minimumBytes,20); XCTAssertEqual(report.disk.recommendedBytes,80)
        XCTAssertEqual(report.warnings,["synthetic warning"])
    }

    func testUnknownSchemaOrQualityClaimIsUnsupported() {
        let valid = inspectionReport()
        for (version, scope) in [(2,"metadata_not_full_decode_or_quality"),(1,"quality_pass")] {
            let report = MediaInspectionReport(schemaVersion:version,scope:scope,sourceKind:valid.sourceKind,
                durationSeconds:valid.durationSeconds,hasAudio:valid.hasAudio,hasVideo:valid.hasVideo,
                sizeBytes:valid.sizeBytes,effectiveOutput:valid.effectiveOutput,disk:valid.disk,warnings:valid.warnings)
            XCTAssertFalse(report.isSupported); XCTAssertFalse(report.canCreate)
        }
    }

    func testScopeAndSchemaAreRequiredInDecodedReport() throws {
        let encoded = try JSONEncoder().encode(inspectionReport())
        let original = try XCTUnwrap(JSONSerialization.jsonObject(with:encoded) as? [String:Any])
        for field in ["schema_version","scope"] {
            var object = original; object.removeValue(forKey:field)
            let missing = try JSONSerialization.data(withJSONObject:object)
            XCTAssertThrowsError(try JSONDecoder().decode(MediaInspectionReport.self,from:missing))
        }
    }

    func testUnknownFreeSpaceStaysUnknown() throws {
        let report = inspectionReport(disk:MediaDiskBudget(freeBytes:nil,minimumBytes:20,recommendedBytes:80,status:.unknown))
        let decoded = try JSONDecoder().decode(MediaInspectionReport.self,from:JSONEncoder().encode(report))
        XCTAssertTrue(decoded.isSupported); XCTAssertNil(decoded.disk.freeBytes)
        XCTAssertEqual(decoded.disk.status,.unknown)
    }

    func testUnrecognizedDiskStatusDoesNotDecodeAsSufficient() throws {
        let data = Data(#"{"free_bytes":100,"minimum_bytes":20,"recommended_bytes":80,"status":"future"}"#.utf8)
        XCTAssertThrowsError(try JSONDecoder().decode(MediaDiskBudget.self,from:data))
    }

    func testContradictoryOrNegativeDiskBudgetIsUnsupported() {
        XCTAssertFalse(MediaDiskBudget(freeBytes:10,minimumBytes:20,recommendedBytes:80,status:.sufficient).isSupported)
        XCTAssertFalse(MediaDiskBudget(freeBytes:nil,minimumBytes:20,recommendedBytes:80,status:.sufficient).isSupported)
        XCTAssertFalse(MediaDiskBudget(freeBytes:100,minimumBytes:80,recommendedBytes:20,status:.sufficient).isSupported)
        XCTAssertFalse(MediaDiskBudget(freeBytes:-1,minimumBytes:20,recommendedBytes:80,status:.unknown).isSupported)
    }

    func testNonfiniteOrMissingDurationCannotEnableCreation() {
        for duration in [0, -1, Double.infinity, Double.nan] {
            XCTAssertFalse(inspectionReport(duration:duration).isSupported)
            XCTAssertFalse(inspectionReport(duration:duration).canCreate)
        }
    }

    func testNoAudioAndInsufficientSpaceBlockCreation() {
        XCTAssertTrue(inspectionReport(audio:false).isSupported)
        XCTAssertFalse(inspectionReport(audio:false).canCreate)
        let disk = MediaDiskBudget(freeBytes:10,minimumBytes:20,recommendedBytes:80,status:.insufficient)
        XCTAssertTrue(inspectionReport(disk:disk).isSupported)
        XCTAssertFalse(inspectionReport(disk:disk).canCreate)
    }

    func testLowSpaceIsASeparateSupportedWarningState() {
        let disk = MediaDiskBudget(freeBytes:40,minimumBytes:20,recommendedBytes:80,status:.low)
        XCTAssertTrue(disk.isSupported); XCTAssertEqual(disk.status,.low)
        XCTAssertTrue(inspectionReport(disk:disk).canCreate)
    }

    func testRequestEncodesOnlySourceAndRequestedOutput() throws {
        let request = MediaInspectionRequest(source:"synthetic.wav",output:"mp4")
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with:JSONEncoder().encode(request)) as? [String:String])
        XCTAssertEqual(object,["source":"synthetic.wav","output":"mp4"])
    }

    func testCurrentCompletionInstallsReadyReport() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key())
        XCTAssertEqual(state.state,.inspecting)
        XCTAssertTrue(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
        XCTAssertEqual(state.report(for:key()),inspectionReport())
    }

    func testMetadataWithoutAudioCannotInstallReadyReport() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key())
        XCTAssertFalse(state.complete(inspectionReport(audio:false),operation:request,connectionIdentity:connection))
        XCTAssertNil(state.report(for:key()))
        guard case .failure = state.state else { return XCTFail("audio-less metadata became ready") }
    }

    func testAudioOnlyMP4RequestCanInstallServerM4AFallback() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key(output:"mp4"))
        XCTAssertTrue(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
        XCTAssertEqual(state.report(for:key(output:"mp4"))?.effectiveOutput,"m4a")
    }

    func testSubtitleInspectionWithoutMediaStreamsRequiresMatchingLocalSRT() {
        let subtitleReport = MediaInspectionReport(sourceKind: "subtitle", durationSeconds: 15,
            hasAudio: false, hasVideo: false, sizeBytes: 240, effectiveOutput: "srt", disk: inspectionReport().disk, warnings: [])
        XCTAssertTrue(subtitleReport.canCreate)
        var state = MediaInspectionRequestState()
        let matching = state.begin(key: key("/tmp/source.SRT", output: "srt"))
        XCTAssertTrue(state.complete(subtitleReport, operation: matching, connectionIdentity: connection))
        let wrong = state.begin(key: key("/tmp/source.mp4", output: "srt"))
        XCTAssertFalse(state.complete(subtitleReport, operation: wrong, connectionIdentity: connection))
    }

    func testUnexpectedEffectiveOutputBecomesFailure() {
        XCTAssertFalse(inspectionReport(output:"mp4").isSupported)
        let zeroSize = MediaInspectionReport(sourceKind:"local",durationSeconds:1,hasAudio:true,hasVideo:false,
            sizeBytes:0,effectiveOutput:"m4a",disk:inspectionReport().disk,warnings:[])
        XCTAssertFalse(zeroSize.isSupported)
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key(output:"wav"))
        XCTAssertFalse(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
        XCTAssertNil(state.report(for:key(output:"wav")))
        guard case .failure = state.state else { return XCTFail("contradictory output was accepted") }
    }

    func testChangedSourceCannotReadOldReadyBeforeNewTaskBegins() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key("first.wav"))
        XCTAssertTrue(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
        XCTAssertNil(state.report(for:key("second.wav")))
        XCTAssertEqual(state.state(for:key("second.wav")),.idle)
    }

    func testChangedOutputOrConnectionCannotReadOldReady() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key())
        XCTAssertTrue(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
        XCTAssertNil(state.report(for:key(output:"wav")))
        XCTAssertNil(state.report(for:key(connection:UUID())))
    }

    func testLateSourceCompletionDoesNotReplaceNewInspection() {
        var state = MediaInspectionRequestState()
        let old = state.begin(key:key("first.wav"))
        _ = state.begin(key:key("second.wav"))
        XCTAssertFalse(state.complete(inspectionReport(),operation:old,connectionIdentity:connection))
        XCTAssertEqual(state.state,.inspecting)
    }

    func testLateErrorFromPreviousRetryDoesNotReplaceNewReady() {
        var state = MediaInspectionRequestState()
        let old = state.begin(key:key())
        let current = state.begin(key:key())
        XCTAssertTrue(state.complete(inspectionReport(),operation:current,connectionIdentity:connection))
        XCTAssertFalse(state.fail("old failure",operation:old,connectionIdentity:connection))
        XCTAssertEqual(state.report(for:key()),inspectionReport())
    }

    func testReconnectRejectsBothOldSuccessAndOldError() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key())
        let replacement = UUID()
        XCTAssertFalse(state.complete(inspectionReport(),operation:request,connectionIdentity:replacement))
        XCTAssertFalse(state.fail("old transport",operation:request,connectionIdentity:replacement))
        XCTAssertNil(state.report(for:key(connection:replacement)))
    }

    func testCloseCancellationPreventsLateCompletion() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key())
        state.cancel()
        XCTAssertFalse(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
        XCTAssertFalse(state.fail("old error",operation:request,connectionIdentity:connection))
        XCTAssertEqual(state.state,.idle)
    }

    func testOldTaskCancellationCannotCancelReplacementInspection() {
        var state = MediaInspectionRequestState()
        let old = state.begin(key:key("first.wav"))
        let current = state.begin(key:key("second.wav"))
        XCTAssertFalse(state.cancel(operation:old)); XCTAssertEqual(state.state,.inspecting)
        XCTAssertTrue(state.complete(inspectionReport(),operation:current,connectionIdentity:connection))
    }

    func testCurrentFailureIsKeyedAndCannotBeReplacedByLateSuccess() {
        var state = MediaInspectionRequestState()
        let request = state.begin(key:key())
        XCTAssertTrue(state.fail("media unreadable",operation:request,connectionIdentity:connection))
        XCTAssertEqual(state.state(for:key()),.failure("media unreadable"))
        XCTAssertEqual(state.state(for:key("different.wav")),.idle)
        XCTAssertFalse(state.complete(inspectionReport(),operation:request,connectionIdentity:connection))
    }
}
