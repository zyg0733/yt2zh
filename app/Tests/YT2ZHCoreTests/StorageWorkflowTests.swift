import XCTest
@testable import YT2ZHCore

final class StorageWorkflowTests: XCTestCase {
    private func plan(files: Int = 2, policy: String = "rebuildable_v1", preserve: Bool = true) -> StoragePlan {
        StoragePlan(jobID: "job", planToken: "token", cacheFiles: files, cacheBytes: 128,
                    protectedFiles: 0, lastCleanup: nil, policy: policy,
                    originalMediaPreserved: preserve, outputsPreserved: preserve, sizeKind: "logical_bytes")
    }
    func testInitialStateCannotClean() {
        XCTAssertFalse(StorageWorkflow().canCleanup)
    }
    func testLoadedPlanAllowsCleanup() {
        var state = StorageWorkflow(); state.loaded(plan())
        XCTAssertTrue(state.canCleanup)
    }
    func testBeginInvalidatesOldPlan() {
        var state = StorageWorkflow(); state.loaded(plan()); XCTAssertTrue(state.begin())
        XCTAssertNil(state.plan); XCTAssertFalse(state.canCleanup)
    }
    func testDuplicateOperationRejected() {
        var state = StorageWorkflow(); XCTAssertTrue(state.begin()); XCTAssertFalse(state.begin())
    }
    func testFailureLeavesNoStalePlan() {
        var state = StorageWorkflow(); state.loaded(plan()); _ = state.begin()
        state.fail("disk error")
        XCTAssertFalse(state.canCleanup); XCTAssertFalse(state.isWorking)
        XCTAssertNil(state.plan); XCTAssertEqual(state.message, "disk error")
    }
    func testCompleteRequiresFreshPlan() {
        var state = StorageWorkflow(); state.loaded(plan()); _ = state.begin()
        state.finish(message: "done")
        XCTAssertFalse(state.canCleanup); XCTAssertNil(state.plan)
    }
    func testEmptyCacheDisabled() {
        XCTAssertFalse(plan(files: 0).supportsCleanup)
    }
    func testUnknownPolicyFailsClosed() {
        XCTAssertFalse(plan(policy: "delete_everything_v2").supportsCleanup)
    }
    func testUnpreservedSourceFailsClosed() {
        XCTAssertFalse(plan(preserve: false).supportsCleanup)
    }
    func testCleanupRequestContainsNoPath() throws {
        let data = try JSONEncoder().encode(StorageCleanupRequest(planToken: "snapshot"))
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: String])
        XCTAssertEqual(json, ["plan_token": "snapshot"])
    }
    func testPartialResponseNotMarkedComplete() throws {
        let data = Data(#"{"ok":false,"status":"partial","planned_files":2,"deleted_files":1,"deleted_bytes":12,"failed_files":1,"journal_persisted":true,"original_media_preserved":true,"outputs_preserved":true}"#.utf8)
        let result = try JSONDecoder().decode(StorageCleanupResult.self, from: data)
        XCTAssertFalse(result.isComplete); XCTAssertTrue(result.summary.contains("未完全完成"))
    }
    func testJournalFailureNotMarkedCompleteEvenWithOkayFlag() throws {
        let data = Data(#"{"ok":true,"status":"complete","planned_files":1,"deleted_files":1,"deleted_bytes":12,"failed_files":0,"journal_persisted":false,"original_media_preserved":true,"outputs_preserved":true}"#.utf8)
        let result = try JSONDecoder().decode(StorageCleanupResult.self, from: data)
        XCTAssertFalse(result.isComplete); XCTAssertTrue(result.summary.contains("写入失败"))
    }
    func testExplicitSuccessfulCompletion() throws {
        let data = Data(#"{"ok":true,"status":"complete","planned_files":1,"deleted_files":1,"deleted_bytes":12,"failed_files":0,"journal_persisted":true,"original_media_preserved":true,"outputs_preserved":true}"#.utf8)
        XCTAssertTrue(try JSONDecoder().decode(StorageCleanupResult.self, from: data).isComplete)
    }
    func testMissingSafetyFieldFailsDecoding() {
        let data = Data(#"{"ok":true,"record_deleted":true}"#.utf8)
        XCTAssertThrowsError(try JSONDecoder().decode(StorageDeleteResult.self, from: data))
    }
    func testDeleteResponseDecodes() throws {
        let data = Data(#"{"ok":true,"record_deleted":true,"files_retained":true,"disposition":"retained","recovery_path":null}"#.utf8)
        let result = try JSONDecoder().decode(StorageDeleteResult.self, from: data)
        XCTAssertTrue(result.isConfirmed && result.filesRetained)
    }
    func testDeletionRequestAlwaysExpressesFileIntentWithoutPaths() throws {
        for mode in [StorageDeletionMode.taskAndFiles, .recordOnly] {
            let data = try JSONEncoder().encode(StorageDeleteRequest(keepFiles: mode.keepFiles))
            let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Bool])
            XCTAssertEqual(object, ["keep_files": mode == .recordOnly])
        }
    }
    func testRecycledResultRequiresActualRecoveryLocation() {
        let valid = StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false,
            disposition: "recycled", recoveryPath: "/synthetic/recycle/job")
        XCTAssertTrue(valid.isConfirmed)
        XCTAssertEqual(valid.recoveryURL?.path, "/synthetic/recycle/job")
        for path in [nil, "relative/recycle", "/synthetic/\nunsafe"] as [String?] {
            XCTAssertFalse(StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false,
                disposition: "recycled", recoveryPath: path).isConfirmed)
        }
    }
    func testAlreadyMissingDirectoryConfirmsRecordRemovalWithoutPretendingToPreserveFiles() {
        let result = StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false,
            disposition: "already_missing", recoveryPath: nil)
        XCTAssertTrue(result.isConfirmed)
        XCTAssertTrue(result.summary.contains("已经不存在"))
        XCTAssertNil(result.recoveryURL)
    }
    func testIncoherentOrUnconfirmedDeletionCannotHideTask() {
        for result in [
            StorageDeleteResult(ok: false, recordDeleted: true, filesRetained: true, disposition: "retained", recoveryPath: nil),
            StorageDeleteResult(ok: true, recordDeleted: false, filesRetained: false, disposition: "already_missing", recoveryPath: nil),
            StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: true, disposition: "recycled", recoveryPath: "/recycle/job"),
            StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false, disposition: "retained", recoveryPath: nil),
            StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false, disposition: "future", recoveryPath: nil)
        ] { XCTAssertFalse(result.isConfirmed) }
    }
    func testOldDeleteResponseDoesNotManufactureRecoveryDisposition() {
        XCTAssertThrowsError(try JSONDecoder().decode(StorageDeleteResult.self,
            from: Data(#"{"ok":true,"record_deleted":true,"files_retained":true}"#.utf8)))
    }
    func testRecycleAndRecordOnlyMessagesExplainDiskSpaceAndActualResult() {
        XCTAssertTrue(StorageDeletionMode.taskAndFiles.explanation.contains("暂不释放磁盘空间"))
        XCTAssertTrue(StorageDeletionMode.recordOnly.explanation.contains("文件保留"))
        let result = StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: true,
            disposition: "retained", recoveryPath: nil)
        XCTAssertTrue(result.summary.contains("仅移除任务记录"))
    }
    func testLeaseDecodes() throws {
        let data = Data(#"{"lease_id":"abc"}"#.utf8)
        XCTAssertEqual(try JSONDecoder().decode(StorageReadLease.self, from: data).leaseID, "abc")
    }
    func testFailedStateCanRetryAfterReload() {
        var state = StorageWorkflow(); _ = state.begin(); state.fail("busy")
        XCTAssertTrue(state.begin()); state.loaded(plan()); XCTAssertTrue(state.canCleanup)
    }
}
