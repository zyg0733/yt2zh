import SwiftUI
import AppKit

/// A narrow maintenance surface, not a recursive file browser.
struct JobStorageView: View {
    @EnvironmentObject private var store: JobStore
    @Environment(\.dismiss) private var dismiss
    @ObservedObject var job: JobViewModel
    @State private var workflow = StorageWorkflow()
    @State private var confirmCleanup = false
    @State private var deletionMode: StorageDeletionMode?

    private var available: Bool {
        job.status.state.isIdle && job.fileOperation == nil && !job.isActionInProgress && store.client != nil
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Label("任务存储", systemImage: "externaldrive")
                    .font(.title2.bold())
                Spacer()
                Button("完成") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("storage.close")
                    .disabled(workflow.isWorking)
            }
            Text(job.status.title ?? "当前任务").font(.headline).lineLimit(2)
            GroupBox("清理可重建缓存") {
                VStack(alignment: .leading, spacing: 10) {
                    Text("只清理本任务的分离音轨、分句合成等中间音频；保留导入副本、原文、译文、字幕和成品。重跑时可能需要重新生成缓存。")
                    if let plan = workflow.plan {
                        LabeledContent("候选文件", value: "\(plan.cacheFiles) 个")
                        LabeledContent("文件逻辑大小", value: ByteCountFormatter.string(fromByteCount: plan.cacheBytes, countStyle: .file))
                        if let files = plan.retainedObjectFiles, let bytes = plan.retainedObjectBytes, files > 0 {
                            LabeledContent("保留的复用对象", value: "\(files) 个 · " + ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file))
                            Text("本次清理会保留摘要、配音和字幕的复用对象。")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        if plan.protectedFiles > 0 {
                            Text("另有 \(plan.protectedFiles) 个候选受引用或硬链接保护，不会清理。")
                        }
                        if let last = plan.lastCleanup, last != "complete" {
                            Text("上次清理未确认完整结束；以下数量来自当前磁盘重新检查。")
                                .foregroundStyle(.orange)
                        }
                        Text("文件逻辑大小不等同于立即释放的物理磁盘空间。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    HStack {
                        Button("重新检查") { Task { await loadPlan() } }
                            .disabled(!available || workflow.isWorking)
                        Button("清理缓存…", role: .destructive) { confirmCleanup = true }
                            .disabled(!available || !workflow.canCleanup)
                            .accessibilityIdentifier("storage.cleanup")
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
            }
            GroupBox("删除任务及文件") {
                VStack(alignment: .leading, spacing: 10) {
                    Text(StorageDeletionMode.taskAndFiles.explanation)
                    Button("删除任务及文件…", role: .destructive) { deletionMode = .taskAndFiles }
                        .disabled(!available || workflow.isWorking)
                        .accessibilityIdentifier("storage.deleteTask")
                }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
            }
            GroupBox("仅移除任务记录（保留文件）") {
                VStack(alignment: .leading, spacing: 10) {
                    Text("从任务列表移除这条记录，重启后不再自动出现。磁盘文件全部保留，不释放空间；可从“素材与任务恢复”显式恢复登记。")
                    HStack {
                        Button("在 Finder 中查看文件") {
                            store.revealJobFolder(job)
                        }
                        Button("仅移除记录…", role: .destructive) { deletionMode = .recordOnly }
                            .disabled(!available || workflow.isWorking)
                            .accessibilityIdentifier("storage.deleteRecord")
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
            }
            if workflow.isWorking {
                ProgressView("正在处理存储操作…").accessibilityIdentifier("storage.inProgress")
            }
            if let message = workflow.message {
                Text(message).font(.callout).textSelection(.enabled)
                    .accessibilityIdentifier("storage.message")
            }
            if !job.status.state.isIdle {
                Text("请先等待任务结束或取消完成，运行中不能清理。")
            }
        }
        .padding(22)
        .frame(minWidth: 560, idealWidth: 620)
        .interactiveDismissDisabled(workflow.isWorking)
        .task { await loadPlan() }
        .confirmationDialog("确认清理可重建缓存？", isPresented: $confirmCleanup, titleVisibility: .visible) {
            Button("清理缓存", role: .destructive) { Task { await cleanup() } }
            Button("取消", role: .cancel) { }
        } message: {
            Text("永久删除当前检查列出的 \(workflow.plan?.cacheFiles ?? 0) 个缓存文件，不进入废纸篓。原始媒体、文本和成品保留；如文件已变化，服务端会拒绝本次操作。")
        }
        .confirmationDialog((deletionMode?.title ?? "删除任务") + "？", isPresented: deletionConfirmationPresented, titleVisibility: .visible) {
            Button(deletionMode?.title ?? "删除任务", role: .destructive) {
                guard let mode = deletionMode else { return }
                deletionMode = nil
                Task { await deleteRecord(mode: mode) }
            }
            Button("取消", role: .cancel) { deletionMode = nil }
        } message: {
            Text(deletionMode?.explanation ?? "")
        }
    }

    private func loadPlan() async {
        guard available, let client = store.client, workflow.begin() else { return }
        job.fileOperation = .storage
        defer { job.fileOperation = nil }
        do { workflow.loaded(try await client.storagePlan(id: job.id)) }
        catch { workflow.fail(error.localizedDescription) }
    }
    private func cleanup() async {
        guard available, let client = store.client, let plan = workflow.plan,
              workflow.canCleanup, workflow.begin() else { return }
        job.fileOperation = .storage
        defer { job.fileOperation = nil }
        do {
            let result = try await client.cleanupStorage(id: job.id, planToken: plan.planToken)
            workflow.finish(message: result.summary)
        } catch { workflow.fail("清理未确认完成：\(error.localizedDescription)。请重新检查磁盘状态。") }
    }
    private var deletionConfirmationPresented: Binding<Bool> {
        Binding(get: { deletionMode != nil }, set: { if !$0 { deletionMode = nil } })
    }
    private func deleteRecord(mode: StorageDeletionMode) async {
        guard available, workflow.begin() else { return }
        do {
            try await store.deleteRecord(job, mode: mode)
            dismiss()
        } catch { workflow.fail("删除记录未确认完成：\(error.localizedDescription)") }
    }
}
