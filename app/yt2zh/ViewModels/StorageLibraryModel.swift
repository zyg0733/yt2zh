import Foundation
import Combine

/// Global, explicit restoration. A lost POST is reconciled only through GET.
@MainActor
final class StorageLibraryModel: ObservableObject {
    @Published private(set) var overview: SourceLibraryOverview?
    @Published private(set) var recovery: StorageRecoveryCatalog?
    @Published private(set) var overviewError: String?
    @Published private(set) var recoveryError: String?
    @Published private(set) var message: String?
    @Published private(set) var isLoading = false
    @Published private(set) var isRestoring = false
    @Published private(set) var needsRefresh = true
    @Published private(set) var pendingRestore: StorageRestoreAttempt?

    private let clientProvider: @MainActor () -> SidecarClient?
    private let releasePlayback: @MainActor () async -> Bool
    private let mutationAllowed: @MainActor () -> Bool
    private let activityChanged: @MainActor (Bool) -> Void
    private let didRestore: @MainActor (StorageRestoreReceipt) async throws -> Void
    private var active = false
    private var generation = 0
    private var loadGeneration = 0
    private var connection: UUID?

    init(clientProvider: @escaping @MainActor () -> SidecarClient?,
         releasePlayback: @escaping @MainActor () async -> Bool,
         mutationAllowed: @escaping @MainActor () -> Bool = { true },
         activityChanged: @escaping @MainActor (Bool) -> Void = { _ in },
         didRestore: @escaping @MainActor (StorageRestoreReceipt) async throws -> Void) {
        self.clientProvider = clientProvider
        self.releasePlayback = releasePlayback
        self.mutationAllowed = mutationAllowed
        self.activityChanged = activityChanged
        self.didRestore = didRestore
    }

    var isWorking: Bool { isLoading || isRestoring }

    func activate() async {
        active = true
        generation += 1
        await refresh()
    }

    func deactivate() {
        active = false
        generation += 1
        loadGeneration += 1
        connection = nil
        overview = nil
        recovery = nil
        isLoading = false
        needsRefresh = true
        // A submitted operation may still commit server-side. Its owner is
        // retained until the awaited call returns; no second POST is started.
    }

    func connectionDidChange() {
        generation += 1
        loadGeneration += 1
        connection = nil
        overview = nil
        recovery = nil
        isLoading = false
        needsRefresh = true
        overviewError = nil
        recoveryError = nil
        message = "连接已变化，请重新检查素材和回收记录。"
    }

    private func current(_ captured: Int, client: SidecarClient) -> Bool {
        active && generation == captured && !Task.isCancelled
            && clientProvider()?.connectionID == client.connectionID
    }

    func canRestore(_ record: StorageRecoveryRecord) -> Bool {
        active && !isWorking && !needsRefresh && pendingRestore == nil && record.isSupported && record.canRestore
            && connection != nil && connection == clientProvider()?.connectionID && mutationAllowed()
            && recovery?.records.contains(where: { $0 == record }) == true
    }

    func refresh() async {
        guard active, !isRestoring, let client = clientProvider() else { return }
        let captured = generation
        loadGeneration += 1
        let loading = loadGeneration
        connection = client.connectionID
        isLoading = true
        needsRefresh = true
        overview = nil
        recovery = nil
        overviewError = nil
        recoveryError = nil
        func accepts() -> Bool { current(captured, client: client) && loading == loadGeneration }
        defer { if accepts() { isLoading = false } }
        do {
            let value = try await client.sourceLibrary()
            guard accepts() else { return }
            overview = value
        } catch {
            guard accepts() else { return }
            overviewError = error.localizedDescription
        }
        do {
            let value = try await client.storageRecovery()
            guard accepts() else { return }
            recovery = value
            needsRefresh = false
        } catch {
            guard accepts() else { return }
            recoveryError = error.localizedDescription
        }
    }

    @discardableResult
    func restore(_ record: StorageRecoveryRecord) async -> Bool {
        guard canRestore(record), let client = clientProvider() else { return false }
        let captured = generation
        isRestoring = true
        activityChanged(true)
        needsRefresh = true
        message = nil
        recoveryError = nil
        defer { isRestoring = false; activityChanged(false) }
        let released = await releasePlayback()
        guard current(captured, client: client) else { return false }
        guard released else {
            recoveryError = "无法释放播放资源，任务未恢复。请停止播放后重新检查。"
            return false
        }
        guard mutationAllowed() else {
            recoveryError = "其他文件操作正在进行，请结束后重新检查。"
            return false
        }
        let attempt = StorageRestoreAttempt(recoveryID: record.recoveryID, jobID: record.jobID, requestToken: record.token)
        do {
            let fresh = try await client.storageRecoveryRecord(id: record.recoveryID)
            guard current(captured, client: client) else { return false }
            guard mutationAllowed() else {
                recoveryError = "其他文件操作正在进行，请结束后重新检查。"
                return false
            }
            guard fresh.isSupported, fresh.jobID == record.jobID, fresh.token == record.token, fresh.canRestore,
                  fresh.state == "available", fresh.restoration == nil else {
                recoveryError = "回收记录或恢复条件已变化，请重新检查后再决定。"
                return false
            }
            pendingRestore = attempt
            do {
                let receipt = try await client.restoreStorageRecord(id: attempt.recoveryID, jobID: attempt.jobID,
                                                                  expectedToken: attempt.requestToken)
                guard current(captured, client: client) else { return false }
                guard attempt.accepts(receipt) else {
                    return await reconcile(attempt, client: client, captured: captured)
                }
                return await confirmed(receipt, attempt: attempt, client: client, captured: captured)
            } catch SidecarError.api(let status, let code, _, _) where status == 409 && code == "JOB_BUSY" {
                guard current(captured, client: client) else { return false }
                pendingRestore = nil
                needsRefresh = true
                recoveryError = "任务或文件正在使用，本次恢复未执行。请结束相关操作，重新检查后再显式恢复。"
                return false
            } catch {
                guard current(captured, client: client) else { return false }
                return await reconcile(attempt, client: client, captured: captured)
            }
        } catch {
            guard current(captured, client: client) else { return false }
            recoveryError = "恢复前检查失败：\(error.localizedDescription)。请重新检查。"
            return false
        }
    }

    /// This button never retries the mutation, including after reconnect.
    @discardableResult
    func reconcilePendingRestore() async -> Bool {
        guard active, !isWorking, let attempt = pendingRestore, let client = clientProvider() else { return false }
        let captured = generation
        connection = client.connectionID
        isRestoring = true
        activityChanged(true)
        defer { isRestoring = false; activityChanged(false) }
        return await reconcile(attempt, client: client, captured: captured)
    }

    private func reconcile(_ attempt: StorageRestoreAttempt, client: SidecarClient, captured: Int) async -> Bool {
        do {
            let record = try await client.storageRecoveryRecord(id: attempt.recoveryID)
            guard current(captured, client: client) else { return false }
            if record.jobID == attempt.jobID, record.token == attempt.requestToken, record.state == "available",
               record.canRestore, record.reason == "RESTORE_REGISTRATION_PENDING", record.restoration == nil {
                pendingRestore = nil
                message = record.reasonMessage
                recoveryError = nil
                needsRefresh = true
                return false
            }
            guard record.jobID == attempt.jobID, record.state == "restored", let receipt = record.restoration,
                  attempt.accepts(receipt) else {
                recoveryError = "恢复结果尚未确认。已保留原文件和回收记录；请只读检查结果，不要重复提交。"
                needsRefresh = true
                return false
            }
            return await confirmed(receipt, attempt: attempt, client: client, captured: captured)
        } catch {
            guard current(captured, client: client) else { return false }
            recoveryError = "恢复结果暂时无法查询：\(error.localizedDescription)。请稍后检查恢复结果。"
            needsRefresh = true
            return false
        }
    }

    private func confirmed(_ receipt: StorageRestoreReceipt, attempt: StorageRestoreAttempt,
                           client: SidecarClient, captured: Int) async -> Bool {
        guard current(captured, client: client), attempt.accepts(receipt) else { return false }
        pendingRestore = nil
        recoveryError = nil
        message = "任务已恢复登记；不会自动继续处理或提交模型请求。"
        needsRefresh = true
        if let catalog = recovery {
            let records = catalog.records.map { record in
                guard record.recoveryID == attempt.recoveryID, record.jobID == attempt.jobID,
                      record.token == attempt.requestToken else { return record }
                return StorageRecoveryRecord(recoveryID: record.recoveryID, jobID: record.jobID, title: record.title,
                    disposition: record.disposition, state: "restored", token: record.token, canRestore: false,
                    reason: nil, recoveryPath: record.recoveryPath, logicalBytes: record.logicalBytes, restoration: receipt)
            }
            recovery = StorageRecoveryCatalog(schemaVersion: catalog.schemaVersion, records: records,
                sizeKind: catalog.sizeKind, spaceReleasedBytes: catalog.spaceReleasedBytes)
        }
        do {
            try await didRestore(receipt)
            guard current(captured, client: client) else { return false }
        } catch {
            guard current(captured, client: client) else { return false }
            recoveryError = "任务已恢复登记，但列表刷新失败：\(error.localizedDescription)。请刷新任务列表。"
        }
        return true
    }
}
