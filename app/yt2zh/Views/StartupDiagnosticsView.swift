import SwiftUI
import AppKit
import UniformTypeIdentifiers

/// Local-only diagnostics. Does not depend on a running sidecar or a selected job.
@MainActor
struct StartupDiagnosticsView: View {
    @EnvironmentObject private var store: JobStore
    @State private var text = ""
    @State private var exportMessage: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("启动日志", systemImage: "doc.text.magnifyingglass").font(.title2.bold())
            Text("包含最近几次启动的阶段、退出码和可识别错误类型。不会保存密钥、服务地址、用户路径、字幕、媒体或原始进程输出，也不会自动上传。")
                .font(.callout).foregroundStyle(.secondary)
            Text(store.startupDiagnostics.persistenceStatus == "persistent"
                 ? "已保存在本机；关闭并重新打开后仍可导出。"
                 : "本地文件暂不可写，当前会话仍可导出；退出后可能丢失。")
                .font(.caption).foregroundStyle(.secondary)
                .accessibilityIdentifier("startup.persistence")
            ScrollView {
                Text(text).font(.caption.monospaced()).textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                    .accessibilityIdentifier("startup.content")
            }.background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
            if let exportMessage {
                Text(exportMessage).font(.caption).textSelection(.enabled)
                    .accessibilityIdentifier("startup.exportResult")
            }
            HStack {
                Button("刷新日志", action: refresh).accessibilityIdentifier("startup.refresh")
                Spacer()
                Button("导出启动日志…", action: export).accessibilityIdentifier("startup.export")
            }
        }.padding(20).frame(minWidth: 620, minHeight: 420)
        .onAppear(perform: refresh)
        .onChange(of: store.sidecarState) { _, _ in refresh() }
    }

    private func refresh() { text = String(decoding: store.startupDiagnostics.snapshot(), as: UTF8.self) }

    private func export() {
        let panel = NSSavePanel()
        panel.title = "导出启动日志"
        panel.nameFieldStringValue = "yt2zh-startup-diagnostics.json"
        panel.allowedContentTypes = [.json]
        panel.canCreateDirectories = true
        #if DEBUG
        if let session = try? DevelopmentTestSession.current() { panel.directoryURL = session.root }
        #endif
        guard panel.runModal() == .OK, let destination = panel.url else { return }
        store.startupDiagnostics.record(event: "startup_export_requested")
        do {
            let scoped = destination.startAccessingSecurityScopedResource()
            defer { if scoped { destination.stopAccessingSecurityScopedResource() } }
            try store.startupDiagnostics.snapshot().write(to: destination, options: .atomic)
            exportMessage = "启动日志已保存到所选位置；没有上传。"
        } catch { exportMessage = "启动日志导出失败：\(error.localizedDescription)" }
        refresh()
    }
}
