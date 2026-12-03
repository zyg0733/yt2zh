import Foundation

/// V6 additive contracts: the server, not the client, selects deletion paths.
struct StoragePlan: Codable, Sendable, Equatable {
    let jobID: String
    let planToken: String
    let cacheFiles: Int
    let cacheBytes: Int64
    let protectedFiles: Int
    let lastCleanup: String?
    let policy: String
    let originalMediaPreserved: Bool
    let outputsPreserved: Bool
    let sizeKind: String
    var retainedObjectFiles: Int? = nil
    var retainedObjectBytes: Int64? = nil
    var retainedCacheBytes: Int64? = nil
    var managedCacheBytes: Int64? = nil
    enum CodingKeys: String, CodingKey {
        case jobID = "job_id", planToken = "plan_token", cacheFiles = "cache_files"
        case cacheBytes = "cache_bytes", protectedFiles = "protected_files", lastCleanup = "last_cleanup"
        case policy, originalMediaPreserved = "original_media_preserved", outputsPreserved = "outputs_preserved"
        case sizeKind = "size_kind"
        case retainedObjectFiles = "retained_object_files", retainedObjectBytes = "retained_object_bytes"
        case retainedCacheBytes = "retained_cache_bytes", managedCacheBytes = "managed_cache_bytes"
    }
    var supportsCleanup: Bool {
        policy == "rebuildable_v1" && sizeKind == "logical_bytes" && !planToken.isEmpty
            && originalMediaPreserved && outputsPreserved && cacheFiles > 0 && cacheBytes >= 0
    }
}

struct StorageCleanupRequest: Encodable, Sendable {
    let planToken: String
    enum CodingKeys: String, CodingKey { case planToken = "plan_token" }
}

struct StorageCleanupResult: Codable, Sendable {
    let ok: Bool
    let status: String
    let plannedFiles: Int
    let deletedFiles: Int
    let deletedBytes: Int64
    let failedFiles: Int
    let journalPersisted: Bool
    let originalMediaPreserved: Bool
    let outputsPreserved: Bool
    enum CodingKeys: String, CodingKey {
        case ok, status, plannedFiles = "planned_files", deletedFiles = "deleted_files"
        case deletedBytes = "deleted_bytes", failedFiles = "failed_files", journalPersisted = "journal_persisted"
        case originalMediaPreserved = "original_media_preserved", outputsPreserved = "outputs_preserved"
    }
    var isComplete: Bool {
        ok && status == "complete" && failedFiles == 0 && journalPersisted
            && originalMediaPreserved && outputsPreserved
    }
    var summary: String {
        if isComplete { return "已清理 \(deletedFiles) 个缓存文件。原始媒体、文本和成品保留。" }
        return "清理未完全完成：已处理 \(deletedFiles) 个，剩余或失败 \(failedFiles) 个。请重新检查；不要重复使用旧确认结果。"
            + (journalPersisted ? "" : " 操作记录写入失败，当前磁盘状态需重新确认。")
    }
}

struct StorageDeleteResult: Codable, Sendable {
    let ok: Bool
    let recordDeleted: Bool
    let filesRetained: Bool
    let disposition: String
    let recoveryPath: String?
    enum CodingKeys: String, CodingKey {
        case ok, recordDeleted = "record_deleted", filesRetained = "files_retained"
        case disposition, recoveryPath = "recovery_path"
    }
    var isConfirmed: Bool {
        guard ok && recordDeleted else { return false }
        switch disposition {
        case "retained": return filesRetained && recoveryPath == nil
        case "already_missing": return !filesRetained && recoveryPath == nil
        case "recycled": return !filesRetained && recoveryURL != nil
        default: return false
        }
    }
    var recoveryURL: URL? {
        guard let recoveryPath, recoveryPath.hasPrefix("/"),
              !recoveryPath.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else { return nil }
        return URL(fileURLWithPath: recoveryPath, isDirectory: true)
    }
    var summary: String {
        switch disposition {
        case "recycled": return "任务记录已移除，任务目录已移至任务回收站，可在 Finder 中找回文件。回收站中的文件仍占用磁盘空间。"
        case "already_missing": return "任务目录已经不存在，残留任务记录已移除。"
        case "retained": return "仅移除任务记录；原任务文件仍保留在原位置，没有释放磁盘空间。"
        default: return "服务端未确认任务移除结果，请刷新列表后核对。"
        }
    }
}

enum StorageDeletionMode: Sendable, Equatable {
    case taskAndFiles, recordOnly
    var keepFiles: Bool { self == .recordOnly }
    var title: String { self == .taskAndFiles ? "删除任务及文件" : "仅移除任务记录" }
    var explanation: String {
        self == .taskAndFiles
            ? "将从列表移除任务，并把整个任务目录移至应用的任务回收站。文件可从回收位置找回，暂不释放磁盘空间；共享源素材缓存和已导出的文件保留。删除前会停止本应用的媒体预览。"
            : "只从任务列表移除记录；原任务目录和所有文件保留，不释放磁盘空间。重启后不再自动出现，可在“素材与任务恢复”中显式恢复登记。"
    }
}
struct StorageDeleteRequest: Encodable, Sendable {
    let keepFiles: Bool
    enum CodingKeys: String, CodingKey { case keepFiles = "keep_files" }
}
struct StorageDeletionTarget: Identifiable { let id: String; let mode: StorageDeletionMode }

struct StorageReadLease: Codable, Sendable {
    let leaseID: String
    enum CodingKeys: String, CodingKey { case leaseID = "lease_id" }
}

struct StorageTarget: Identifiable { let id: String }
enum JobFileOperation: Sendable, Equatable { case exporting, storage, reviewing, sourceReviewing, referenceEditing }

/// UI uses this same testable state machine. Any operation invalidates a plan;
/// errors never silently re-enable a destructive action with a stale token.
struct StorageWorkflow: Sendable {
    private(set) var plan: StoragePlan?
    private(set) var isWorking = false
    private(set) var message: String?
    var canCleanup: Bool { !isWorking && (plan?.supportsCleanup ?? false) }
    mutating func begin() -> Bool {
        guard !isWorking else { return false }
        isWorking = true
        plan = nil
        message = nil
        return true
    }
    mutating func loaded(_ value: StoragePlan) {
        plan = value
        isWorking = false
    }
    mutating func finish(message: String) {
        plan = nil
        isWorking = false
        self.message = message
    }
    mutating func fail(_ message: String) { finish(message: message) }
}
