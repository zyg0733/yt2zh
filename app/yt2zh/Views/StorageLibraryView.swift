import SwiftUI

/// Managed inventories only: no recursive browser, permanent clear, or model action.
struct StorageLibraryView: View {
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var store: JobStore
    @StateObject private var model: StorageLibraryModel
    @State private var confirmation: StorageRecoveryRecord?

    init(store: JobStore) {
        self.store = store
        let owner = UUID()
        _model = StateObject(wrappedValue: StorageLibraryModel(
            clientProvider: { [weak store] in store?.client },
            releasePlayback: { await PlaybackSession.shared.stopAndRelease() },
            mutationAllowed: { [weak store] in store?.mayRestoreStorage(owner: owner) == true },
            activityChanged: { [weak store] active in store?.setStorageLibraryOperation(owner: owner, active: active) },
            didRestore: { [weak store] receipt in
                guard let store else { throw SidecarError.notReady }
                try await store.refreshStorageRestoredTask(receipt)
            }))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                WorkspaceHeading(title: "素材与任务恢复", symbol: "externaldrive.badge.timemachine")
                Spacer()
                Button("重新检查") { Task { await model.refresh() } }
                    .disabled(model.isWorking || store.client == nil)
                    .accessibilityIdentifier("storageLibrary.refresh")
                Button("完成") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .disabled(model.isRestoring)
                    .accessibilityIdentifier("storageLibrary.close")
            }
            Text("共享素材与任务目录分别管理。回收和恢复均保留文件，不会释放磁盘空间。")
                .font(.callout).foregroundStyle(.secondary)
            TabView {
                sourceOverview.tabItem { Label("共享素材", systemImage: "film.stack") }
                recoveryOverview.tabItem { Label("可恢复任务", systemImage: "arrow.uturn.backward") }
            }
            if model.isWorking {
                ProgressView(model.isRestoring ? "正在确认任务恢复…" : "正在读取素材和回收记录…")
                    .accessibilityIdentifier("storageLibrary.inProgress")
            }
            if let message = model.message { Text(message).textSelection(.enabled).font(.callout) }
            if model.pendingRestore != nil {
                HStack {
                    Text("有一次恢复请求尚未确认；检查结果只读取记录，不会再次提交。")
                        .font(.callout)
                    Spacer()
                    Button("检查恢复结果") { Task { _ = await model.reconcilePendingRestore() } }
                        .disabled(model.isWorking || store.client == nil)
                        .accessibilityIdentifier("storageLibrary.reconcile")
                }
            }
            if store.client == nil { Text("服务当前不可用，连接恢复后可重新检查。").foregroundStyle(.secondary) }
        }
        .padding(22)
        .frame(minWidth: 680, idealWidth: 800, minHeight: 540, idealHeight: 680)
        .interactiveDismissDisabled(model.isRestoring)
        .task { await model.activate() }
        .onDisappear { model.deactivate() }
        .onChange(of: store.connectionIdentity) { _, _ in
            confirmation = nil
            model.connectionDidChange()
        }
        .confirmationDialog("恢复任务登记？", isPresented: confirmationPresented, titleVisibility: .visible) {
            Button("恢复到任务列表") {
                guard let record = confirmation else { return }
                confirmation = nil
                Task { _ = await model.restore(record) }
            }
            Button("取消", role: .cancel) { confirmation = nil }
        } message: {
            Text("恢复任务 \(confirmation?.jobID ?? "") 的登记和原任务目录。已有目录或任务编号冲突时会保留双方；不会自动继续处理、重发未知请求或清空回收文件。恢复前会停止本应用的媒体预览。")
        }
    }

    private var sourceOverview: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let value = model.overview {
                    GroupBox("共享源素材总览") {
                        VStack(alignment: .leading, spacing: 8) {
                            LabeledContent("素材数量", value: "\(value.assets.count) 项")
                            LabeledContent("文件逻辑大小", value: bytes(value.totalBytes))
                            LabeledContent("当前无保护的候选大小", value: bytes(value.reclaimableBytes))
                            Text("候选大小来自当前引用、保留和租约快照；不等同于立即可释放的物理磁盘空间。本页只读，不执行清理。")
                                .font(.caption).foregroundStyle(.secondary)
                            Text("此总览未重新校验素材内容。").font(.caption).foregroundStyle(.secondary)
                            Text(value.root).font(.caption).textSelection(.enabled)
                            if !value.available { Text("尚未建立共享素材库。").foregroundStyle(.secondary) }
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                    ForEach(value.assets) { asset in sourceRow(asset) }
                    if value.available && value.assets.isEmpty { Text("素材库中暂无受管素材。").foregroundStyle(.secondary) }
                }
                if let error = model.overviewError { Text("素材读取失败：\(error)").foregroundStyle(.orange).textSelection(.enabled) }
            }.padding(12)
        }
        .accessibilityIdentifier("storageLibrary.sources")
    }

    private func sourceRow(_ asset: SourceLibraryAsset) -> some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 8) {
                Text(asset.displayTitle).font(.headline).textSelection(.enabled)
                if let source = asset.sourceURL, !source.isEmpty {
                    Text(source).font(.caption).foregroundStyle(.secondary).lineLimit(2).textSelection(.enabled)
                }
                HStack {
                    Text(bytes(asset.sizeBytes))
                    Spacer()
                    Text("引用 \(asset.referenceCount) · 租约 \(asset.leaseCount)")
                    if asset.pinned { Label("已保留", systemImage: "pin.fill") }
                }.font(.callout)
                Text(asset.protectionSummary).font(.caption).foregroundStyle(.secondary)
                Text(asset.contentHash).font(.caption.monospaced()).textSelection(.enabled)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }
    }

    private var recoveryOverview: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Text("包含已回收的任务目录和仅移除的任务记录。恢复不清理原始素材或共享引用，也不自动开始推理。")
                    .font(.callout).foregroundStyle(.secondary)
                if let catalog = model.recovery {
                    ForEach(catalog.records) { record in recoveryRow(record) }
                    if catalog.records.isEmpty { Text("暂无可恢复的任务记录。").foregroundStyle(.secondary) }
                }
                if let error = model.recoveryError { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            }.padding(12)
        }
        .accessibilityIdentifier("storageLibrary.recovery")
    }

    private func recoveryRow(_ record: StorageRecoveryRecord) -> some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text(record.displayTitle).font(.headline)
                    Spacer()
                    Text(record.stateLabel).foregroundStyle(record.canRestore ? Color.primary : Color.secondary)
                }
                Text("任务编号：\(record.jobID)").font(.caption).textSelection(.enabled)
                Text(record.dispositionLabel).font(.callout)
                if let size = record.logicalBytes { Text("文件逻辑大小：\(bytes(size))").font(.caption) }
                if let path = record.recoveryPath { Text(path).font(.caption).textSelection(.enabled) }
                if let reason = record.reasonMessage { Text(reason).font(.callout).foregroundStyle(.secondary) }
                if record.state != "restored" {
                    Button(record.reason == "RESTORE_REGISTRATION_PENDING" ? "完成任务登记…" : "恢复到任务列表…") { confirmation = record }
                        .disabled(!model.canRestore(record))
                        .accessibilityIdentifier("storageLibrary.restore.\(record.jobID)")
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }
    }

    private var confirmationPresented: Binding<Bool> {
        Binding(get: { confirmation != nil }, set: { if !$0 { confirmation = nil } })
    }
    private func bytes(_ value: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: value, countStyle: .file)
    }
}
