import Foundation
import XCTest
@testable import YT2ZHCore

final class StorageLibraryTests: XCTestCase {
    private let recoveryID = String(repeating: "a", count: 64)
    private let token = String(repeating: "b", count: 64)
    private func asset(hash: String = String(repeating: "c", count: 64), size: Int64 = 128,
                       pinned: Bool = true, refs: Int = 1, leases: Int = 1,
                       complete: Bool = true, reasons: [String] = ["pinned", "referenced", "leased"],
                       reclaimable: Int64 = 0, integrity: String = "not_verified") -> SourceLibraryAsset {
        SourceLibraryAsset(contentHash: hash, title: "缓存原片", sourceURL: "https://www.youtube.com/watch?v=fixture",
            sizeBytes: size, pinned: pinned, referenceCount: refs, leaseCount: leases, complete: complete,
            protectionReasons: reasons, reclaimableBytes: reclaimable, integrity: integrity)
    }
    private func overview(assets: [SourceLibraryAsset], total: Int64 = 128, reclaimable: Int64 = 0,
                          physical: Int64? = nil, available: Bool = true, generation: Int? = 1) -> SourceLibraryOverview {
        SourceLibraryOverview(schemaVersion: 1, root: "/synthetic/sources", available: available, generation: generation,
            sizeKind: "logical_bytes", totalBytes: total, reclaimableBytes: reclaimable,
            physicalReclaimableBytes: physical, assets: assets)
    }
    private func receipt(id: String? = nil, job: String = "fixture", expected: String? = nil,
                         dir: String = "/synthetic/jobs/fixture", restored: Bool = true) -> StorageRestoreReceipt {
        StorageRestoreReceipt(schemaVersion: 1, recoveryID: id ?? recoveryID, jobID: job,
            requestToken: expected ?? token, restored: restored, jobDir: dir)
    }
    private func record(state: String = "available", canRestore: Bool = true, disposition: String = "recycled",
                        reason: String? = nil, restoration: StorageRestoreReceipt? = nil) -> StorageRecoveryRecord {
        StorageRecoveryRecord(recoveryID: recoveryID, jobID: "fixture", title: "原任务", disposition: disposition,
            state: state, token: token, canRestore: canRestore, reason: reason,
            recoveryPath: "/synthetic/recycle/fixture", logicalBytes: 128, restoration: restoration)
    }

    func testProtectedOverviewRoundTripKeepsLogicalScopeAndCounts() throws {
        let original = overview(assets: [asset()])
        let decoded = try JSONDecoder().decode(SourceLibraryOverview.self, from: JSONEncoder().encode(original))
        XCTAssertEqual(decoded, original)
        XCTAssertTrue(decoded.isSupported)
        XCTAssertEqual(decoded.assets[0].referenceCount, 1)
        XCTAssertEqual(decoded.assets[0].leaseCount, 1)
        XCTAssertNil(decoded.physicalReclaimableBytes)
    }
    func testAbsentSourceStoreMustBeEmptyWithoutInventedGeneration() {
        XCTAssertTrue(overview(assets: [], total: 0, available: false, generation: nil).isSupported)
        XCTAssertFalse(overview(assets: [], total: 0, available: false, generation: 1).isSupported)
        XCTAssertFalse(overview(assets: [asset()], available: false, generation: nil).isSupported)
    }
    func testPhysicalSpaceClaimOrMismatchedAggregateIsNotSupported() {
        XCTAssertFalse(overview(assets: [asset()], physical: 0).isSupported)
        XCTAssertFalse(overview(assets: [asset()], total: 127).isSupported)
        XCTAssertFalse(overview(assets: [asset()], reclaimable: 1).isSupported)
    }
    func testDuplicateAssetsAndAggregateOverflowFailClosed() {
        XCTAssertFalse(overview(assets: [asset(), asset()], total: 256).isSupported)
        let first = asset(size: Int64.max)
        let second = asset(hash: String(repeating: "d", count: 64), size: 1)
        XCTAssertFalse(overview(assets: [first, second], total: Int64.max).isSupported)
    }
    func testProtectionOrIncompleteSourceCannotClaimReclaimableBytes() {
        for candidate in [
            asset(pinned: true, refs: 0, leases: 0, reasons: [], reclaimable: 128),
            asset(pinned: false, refs: 1, leases: 0, reasons: [], reclaimable: 128),
            asset(pinned: false, refs: 0, leases: 1, reasons: [], reclaimable: 128),
            asset(pinned: false, refs: 0, leases: 0, complete: false, reasons: [], reclaimable: 128),
            asset(pinned: false, refs: 0, leases: 0, reasons: ["owner_unknown"], reclaimable: 128)
        ] { XCTAssertFalse(candidate.isSupported) }
        XCTAssertTrue(asset(pinned: false, refs: 0, leases: 0, reasons: [], reclaimable: 128).isSupported)
    }
    func testInventoryCannotCertifyIntegrityOrAcceptNegativeCounts() {
        XCTAssertFalse(asset(integrity: "verified").isSupported)
        XCTAssertFalse(asset(refs: -1).isSupported)
        XCTAssertFalse(asset(leases: -1).isSupported)
        XCTAssertFalse(asset(size: -1).isSupported)
    }
    func testRestoreBodyContainsOnlyExpectedToken() throws {
        let data = try JSONEncoder().encode(StorageRestoreRequest(expectedToken: token))
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: String])
        XCTAssertEqual(object, ["expected_token": token])
    }
    func testReceiptRequiresExactRecordJobAndRequestToken() {
        let attempt = StorageRestoreAttempt(recoveryID: recoveryID, jobID: "fixture", requestToken: token)
        XCTAssertTrue(attempt.accepts(receipt()))
        XCTAssertFalse(attempt.accepts(receipt(id: String(repeating: "d", count: 64))))
        XCTAssertFalse(attempt.accepts(receipt(job: "different")))
        XCTAssertFalse(attempt.accepts(receipt(expected: String(repeating: "e", count: 64))))
        XCTAssertFalse(attempt.accepts(receipt(restored: false)))
    }
    func testReceiptPathsAndIdentifierInterpolationRejectUnsafeValues() {
        for path in ["relative/job", "/synthetic/../other", "/synthetic/\njob", "/synthetic/\0job"] {
            XCTAssertFalse(receipt(dir: path).isSupported)
        }
        XCTAssertFalse(StorageLibraryPolicy.isSHA("../" + recoveryID))
        XCTAssertFalse(StorageLibraryPolicy.isSHA(String(repeating: "A", count: 64)))
        XCTAssertFalse(StorageLibraryPolicy.isJobID("a/b"))
        XCTAssertFalse(StorageLibraryPolicy.isJobID(String(repeating: "a", count: 65)))
    }
    func testRestoredRecordMustBindReceiptAndCannotBeRestoredAgain() {
        XCTAssertTrue(record(state: "restored", canRestore: false, restoration: receipt()).isSupported)
        XCTAssertFalse(record(state: "restored", canRestore: true, restoration: receipt()).isSupported)
        XCTAssertFalse(record(state: "restored", canRestore: false).isSupported)
        XCTAssertFalse(record(state: "restored", canRestore: false,
                              restoration: receipt(expected: String(repeating: "f", count: 64))).isSupported)
        XCTAssertFalse(record(state: "available", restoration: receipt()).isSupported)
    }
    func testMissingUnavailableOrUnknownDispositionCannotRestore() {
        XCTAssertTrue(record(state: "unavailable", canRestore: false, reason: "TASK_FILES_MISSING").isSupported)
        XCTAssertFalse(record(state: "unavailable", canRestore: true).isSupported)
        XCTAssertFalse(record(disposition: "already_missing").isSupported)
        XCTAssertFalse(record(disposition: "future").isSupported)
    }
    func testRecoveryCatalogRejectsDuplicateRecordsOrSpaceReleaseClaim() {
        XCTAssertTrue(StorageRecoveryCatalog(schemaVersion: 1, records: [record()], sizeKind: "logical_bytes", spaceReleasedBytes: 0).isSupported)
        XCTAssertFalse(StorageRecoveryCatalog(schemaVersion: 1, records: [record(), record()], sizeKind: "logical_bytes", spaceReleasedBytes: 0).isSupported)
        XCTAssertFalse(StorageRecoveryCatalog(schemaVersion: 1, records: [record()], sizeKind: "logical_bytes", spaceReleasedBytes: 128).isSupported)
    }
    func testRegistrationPendingIsExplicitAndReasonsAreUserFacing() {
        let pending = record(reason: "RESTORE_REGISTRATION_PENDING")
        XCTAssertTrue(pending.isSupported)
        XCTAssertTrue(pending.reasonMessage?.contains("只完成登记") == true)
        for reason in ["RESTORE_TARGET_EXISTS", "TASK_FILES_MISSING", "TASK_FILES_INVALID", "TASK_DIRECTORY_CHANGED", "RESTORE_CONTENT_CHANGED"] {
            let message = record(state: "unavailable", canRestore: false, reason: reason).reasonMessage
            XCTAssertNotNil(message)
            XCTAssertFalse(message?.contains(reason) == true)
        }
    }
}
