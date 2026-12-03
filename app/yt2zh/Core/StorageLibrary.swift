import Foundation

/// Read-only storage inventory. Logical byte counts are not physical space promises.
struct SourceLibraryOverview: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let root: String
    let available: Bool
    let generation: Int?
    let sizeKind: String
    let totalBytes: Int64
    let reclaimableBytes: Int64
    let physicalReclaimableBytes: Int64?
    let assets: [SourceLibraryAsset]
    enum CodingKeys: String, CodingKey {
        case root, available, generation, assets
        case schemaVersion = "schema_version", sizeKind = "size_kind", totalBytes = "total_bytes"
        case reclaimableBytes = "reclaimable_bytes", physicalReclaimableBytes = "physical_reclaimable_bytes"
    }
    var isSupported: Bool {
        guard schemaVersion == 1, sizeKind == "logical_bytes", physicalReclaimableBytes == nil,
              StorageLibraryPolicy.isAbsolutePath(root), totalBytes >= 0, reclaimableBytes >= 0,
              assets.count <= 50_000, Set(assets.map(\.contentHash)).count == assets.count,
              assets.allSatisfy(\.isSupported) else { return false }
        guard available else {
            return generation == nil && assets.isEmpty && totalBytes == 0 && reclaimableBytes == 0
        }
        guard let generation, generation >= 0 else { return false }
        return StorageLibraryPolicy.sum(assets.map(\.sizeBytes)) == totalBytes
            && StorageLibraryPolicy.sum(assets.map(\.reclaimableBytes)) == reclaimableBytes
    }
}

struct SourceLibraryAsset: Codable, Equatable, Sendable, Identifiable {
    let contentHash: String
    let title: String?
    let sourceURL: String?
    let sizeBytes: Int64
    let pinned: Bool
    let referenceCount: Int
    let leaseCount: Int
    let complete: Bool
    let protectionReasons: [String]
    let reclaimableBytes: Int64
    let integrity: String
    var id: String { contentHash }
    enum CodingKeys: String, CodingKey {
        case title, pinned, complete, integrity
        case contentHash = "content_hash", sourceURL = "source_url", sizeBytes = "size_bytes"
        case referenceCount = "reference_count", leaseCount = "lease_count"
        case protectionReasons = "protection_reasons", reclaimableBytes = "reclaimable_bytes"
    }
    var isSupported: Bool {
        StorageLibraryPolicy.isSHA(contentHash) && sizeBytes > 0 && referenceCount >= 0 && leaseCount >= 0
            && reclaimableBytes >= 0 && reclaimableBytes <= sizeBytes && integrity == "not_verified"
            && StorageLibraryPolicy.optionalText(title, maximum: 2_000)
            && StorageLibraryPolicy.optionalText(sourceURL, maximum: 8_192)
            && protectionReasons.count <= 32
            && protectionReasons.allSatisfy { StorageLibraryPolicy.isText($0, maximum: 256) }
            && (reclaimableBytes == 0 || (complete && !pinned && referenceCount == 0 && leaseCount == 0 && protectionReasons.isEmpty))
    }
    var displayTitle: String { title?.isEmpty == false ? title! : String(contentHash.prefix(16)) }
    var protectionSummary: String {
        var messages: [String] = []
        if pinned { messages.append("已保留") }
        if referenceCount > 0 { messages.append("任务引用保护") }
        if leaseCount > 0 { messages.append("读取或下载租约保护") }
        if !complete { messages.append("文件缺失或不完整") }
        for reason in protectionReasons {
            let value: String
            switch reason {
            case "pinned": value = "已保留"
            case "referenced": value = "任务引用保护"
            case "leased": value = "读取或下载租约保护"
            case "download_in_progress_or_owner_unknown": value = "下载进行中或占用状态未确认"
            case "incomplete", "missing": value = "文件缺失或不完整"
            case "hardlinked", "hardlink": value = "硬链接保护"
            default: value = "存在其他保护条件"
            }
            if !messages.contains(value) { messages.append(value) }
        }
        return messages.isEmpty ? "当前无引用、保留或租约保护" : messages.joined(separator: " · ")
    }
}

struct StorageRecoveryCatalog: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let records: [StorageRecoveryRecord]
    let sizeKind: String
    let spaceReleasedBytes: Int64
    enum CodingKeys: String, CodingKey {
        case records, schemaVersion = "schema_version", sizeKind = "size_kind"
        case spaceReleasedBytes = "space_released_bytes"
    }
    var isSupported: Bool {
        schemaVersion == 1 && sizeKind == "logical_bytes" && spaceReleasedBytes == 0
            && records.count <= 50_000 && Set(records.map(\.recoveryID)).count == records.count
            && records.allSatisfy(\.isSupported)
    }
}

struct StorageRecoveryRecord: Codable, Equatable, Sendable, Identifiable {
    let recoveryID: String
    let jobID: String
    let title: String?
    let disposition: String
    let state: String
    let token: String
    let canRestore: Bool
    let reason: String?
    let recoveryPath: String?
    let logicalBytes: Int64?
    let restoration: StorageRestoreReceipt?
    var id: String { recoveryID }
    enum CodingKeys: String, CodingKey {
        case title, disposition, state, token, reason, restoration
        case recoveryID = "recovery_id", jobID = "job_id", canRestore = "can_restore"
        case recoveryPath = "recovery_path", logicalBytes = "logical_bytes"
    }
    var isSupported: Bool {
        guard StorageLibraryPolicy.isSHA(recoveryID), StorageLibraryPolicy.isJobID(jobID),
              StorageLibraryPolicy.isSHA(token), ["recycled", "retained", "already_missing"].contains(disposition),
              ["available", "restored", "unavailable"].contains(state),
              StorageLibraryPolicy.optionalText(title, maximum: 2_000),
              StorageLibraryPolicy.optionalText(reason, maximum: 2_000),
              recoveryPath.map(StorageLibraryPolicy.isAbsolutePath) ?? true,
              logicalBytes.map({ $0 >= 0 }) ?? true else { return false }
        if let restoration, !restoration.matches(recoveryID: recoveryID, jobID: jobID) { return false }
        if canRestore && (state != "available" || disposition == "already_missing" || restoration != nil) { return false }
        if state == "restored" && (canRestore || restoration?.requestToken != token) { return false }
        return true
    }
    var displayTitle: String { title?.isEmpty == false ? title! : jobID }
    var stateLabel: String {
        switch state {
        case "restored": return "已恢复登记"
        case "available": return canRestore ? "可恢复" : "当前不可恢复"
        default: return "当前不可恢复"
        }
    }
    var dispositionLabel: String {
        switch disposition {
        case "retained": return "仅移除记录，文件留在原处"
        case "already_missing": return "原任务目录已缺失"
        default: return "任务目录已回收"
        }
    }
    var reasonMessage: String? {
        guard let reason, !reason.isEmpty else { return nil }
        switch reason {
        case "RESTORE_REGISTRATION_PENDING": return "文件已回到原目录，任务尚未登记；再次恢复只完成登记，不会再次移动文件。"
        case "RESTORE_TARGET_EXISTS", "RESTORE_DESTINATION_EXISTS", "RESTORE_DIRECTORY_CONFLICT", "STORAGE_RESTORE_CONFLICT": return "原任务位置已被占用；现有文件和回收文件均保留。"
        case "RESTORE_JOB_CONFLICT", "JOB_ID_CONFLICT": return "任务编号已被占用；现有任务和回收记录均保留。"
        case "RESTORE_SOURCE_MISSING", "STORAGE_RECOVERY_MISSING", "TASK_DIRECTORY_MISSING", "TASK_FILES_MISSING": return "恢复需要的任务文件已缺失，无法恢复登记。"
        case "TASK_FILES_INVALID": return "任务文件无法通过完整性检查，原文件保持保留。"
        case "TASK_DIRECTORY_CHANGED", "RESTORE_CONTENT_CHANGED": return "任务目录或内容已经变化；原文件保持保留，请重新检查。"
        case "JOB_BUSY", "STORAGE_BUSY", "RESTORE_BUSY": return "任务或文件正在使用，请结束相关操作后重新检查。"
        default: return "恢复条件未满足，请重新检查任务目录、文件完整性和占用状态。"
        }
    }
}

struct StorageRestoreRequest: Encodable, Equatable, Sendable {
    let expectedToken: String
    enum CodingKeys: String, CodingKey { case expectedToken = "expected_token" }
}

struct StorageRestoreReceipt: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let recoveryID: String
    let jobID: String
    let requestToken: String
    let restored: Bool
    let jobDir: String
    enum CodingKeys: String, CodingKey {
        case restored, schemaVersion = "schema_version", recoveryID = "recovery_id", jobID = "job_id"
        case requestToken = "request_token", jobDir = "job_dir"
    }
    var isSupported: Bool {
        schemaVersion == 1 && StorageLibraryPolicy.isSHA(recoveryID) && StorageLibraryPolicy.isJobID(jobID)
            && StorageLibraryPolicy.isSHA(requestToken) && restored && StorageLibraryPolicy.isAbsolutePath(jobDir)
    }
    func matches(recoveryID: String, jobID: String, requestToken: String? = nil) -> Bool {
        isSupported && self.recoveryID == recoveryID && self.jobID == jobID
            && (requestToken == nil || self.requestToken == requestToken)
    }
}

struct StorageRestoreAttempt: Equatable, Sendable {
    let recoveryID: String
    let jobID: String
    let requestToken: String
    func accepts(_ receipt: StorageRestoreReceipt) -> Bool {
        receipt.matches(recoveryID: recoveryID, jobID: jobID, requestToken: requestToken)
    }
}

enum StorageLibraryPolicy {
    static func isSHA(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }
    static func isJobID(_ value: String) -> Bool {
        !value.isEmpty && value.utf8.count <= 64 && value.utf8.allSatisfy {
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }
    }
    static func isText(_ value: String, maximum: Int) -> Bool {
        !value.isEmpty && value.unicodeScalars.count <= maximum
            && !value.unicodeScalars.contains { CharacterSet.controlCharacters.contains($0) }
    }
    static func optionalText(_ value: String?, maximum: Int) -> Bool {
        value.map { $0.isEmpty || isText($0, maximum: maximum) } ?? true
    }
    static func isAbsolutePath(_ value: String) -> Bool {
        value.hasPrefix("/") && isText(value, maximum: 32_768)
            && !value.split(separator: "/").contains(where: { $0 == "." || $0 == ".." })
    }
    static func sum(_ values: [Int64]) -> Int64? {
        var result: Int64 = 0
        for value in values {
            let (next, overflow) = result.addingReportingOverflow(value)
            if overflow { return nil }
            result = next
        }
        return result
    }
}
