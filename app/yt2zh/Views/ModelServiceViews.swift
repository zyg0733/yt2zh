import SwiftUI

struct ModelServiceReadinessRow: View {
    @ObservedObject var monitor: OmlxMonitor
    private var isolated: Bool { DevelopmentTestSession.isRequested }
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 10) {
                Circle().fill(color).frame(width: 9, height: 9)
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                    Text(isolated ? monitor.service.defaultBaseURL : monitor.effectiveBaseURL)
                        .font(.caption.monospaced()).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer()
                Button("刷新清单") { Task { await monitor.probe() } }.disabled(isolated)
                if monitor.service == .omlx {
                    if monitor.state == .stopped {
                        Button("启动") { monitor.startServer() }.disabled(isolated)
                    }
                    Button("打开面板") { monitor.openAdmin() }.disabled(isolated)
                }
                SettingsLink { Image(systemName: "gearshape") }
                    .help(monitor.service == .omlx ? "oMLX 地址与 API Key 设置" : "LM Studio 地址设置，无需 API Key")
            }
            if let error = monitor.lastError { Text(error).font(.caption).foregroundStyle(.orange) }
            Text(monitor.service == .lmstudio
                 ? "LM Studio 的启动与模型管理在其应用内完成；清单不证明模型已驻留或可推理。"
                 : "清单不证明 ASR/TTS 已通过或模型已驻留。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
    private var color: Color {
        switch monitor.state { case .running: .green; case .checking, .starting: .orange; case .stopped: .secondary }
    }
    private var title: String {
        switch monitor.state {
        case .running(let count): "\(monitor.service.displayName) 已连接 · \(count) 个模型"
        case .checking: "正在检查 \(monitor.service.displayName)"
        case .starting: "正在启动 \(monitor.service.displayName)"
        case .stopped: "\(monitor.service.displayName) 未连接"
        }
    }
}

struct ServiceModelField: View {
    let label: String
    @Binding var modelID: String
    @ObservedObject var monitor: OmlxMonitor
    var body: some View {
        HStack {
            TextField(label, text: $modelID).font(.caption.monospaced())
            Menu("从清单选择") {
                ForEach(monitor.modelIDs, id: \.self) { id in
                    Button(id) { modelID = id }
                }
            }
            .disabled(monitor.modelIDs.isEmpty || DevelopmentTestSession.isRequested)
            .help("仅从 \(monitor.service.displayName) 本次模型清单选择实际 ID")
        }
    }
}
