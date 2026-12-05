import SwiftUI
import AppKit
import UniformTypeIdentifiers

@MainActor
struct RuntimePreflightPanel: View {
    @EnvironmentObject private var store: JobStore
    let options: JobOptions
    @State private var result: RuntimePreflightResponse?
    @State private var loading = false
    @State private var error: String?
    @State private var checkedOptions: JobOptions?
    @State private var checkedConnectionIdentity: UUID?
    @State private var checkGeneration = 0
    @State private var checkTask: Task<Void, Never>?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Button(loading ? "检查中…" : "检查模型与内存", action: beginCheck)
                    .disabled(loading || !store.sidecarState.isRunning)
                if loading { ProgressView().controlSize(.small) }
            }
            if checkedOptions == options, checkedConnectionIdentity == store.connectionIdentity,
               checkedConnectionIdentity != nil, let result {
                Label(result.ok ? "本次预检通过" : "当前配置需要处理", systemImage: result.ok ? "checkmark.circle" : "exclamationmark.triangle")
                    .foregroundStyle(result.ok ? Color.green : Color.orange)
                Text(result.message).font(.caption).foregroundStyle(.secondary)
                if let services = result.services {
                    ForEach(services.keys.sorted(), id: \.self) { provider in
                        if let service = services[provider] {
                            let profile = options.services.providers.first { $0.id == provider }
                            Label("\(profile?.displayName ?? provider)：\(service.message)",
                                  systemImage: service.ok ? "checkmark.circle" : "exclamationmark.triangle")
                                .font(.caption).foregroundStyle(service.ok ? Color.secondary : Color.orange)
                            ForEach(service.missingModels, id: \.self) { model in
                                HStack {
                                    Text("清单中缺少 \(model)").textSelection(.enabled)
                                    if let page = profile?.manualIndexModelPage(modelID: model) {
                                        Link("Hugging Face 模型页", destination: page)
                                            .disabled(DevelopmentTestSession.isRequested)
                                    }
                                }.font(.caption)
                            }
                            if profile?.dialect == .mlxServe, let models = service.inventoryModels, !models.isEmpty {
                                DisclosureGroup("本机模型（\(models.count)）") {
                                    ScrollView {
                                        LazyVStack(alignment: .leading, spacing: 4) {
                                            ForEach(models, id: \.self) { Text($0).textSelection(.enabled) }
                                        }
                                    }.frame(maxHeight: 140)
                                }.font(.caption)
                            }
                        }
                    }
                }
                ForEach(RuntimeMemoryPresentation.preflightLines(memoryScope: result.memoryScope,
                    estimateBasis: result.estimateBasis, clientWorkingSetGB: result.clientWorkingSetGB,
                    estimatedPeakGB: result.estimatedPeakGB), id: \.self) { line in
                    Text(line).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
                if let budget = result.memoryBudget, let capacity = budget.capacityGB {
                    Text(String(format: "配置预算上限 %.1f GB（不代表此刻可用）", capacity))
                        .font(.caption).foregroundStyle(.secondary)
                }
            } else if checkedOptions == options, checkedConnectionIdentity == store.connectionIdentity,
                      checkedConnectionIdentity != nil, let error {
                Text(error).font(.caption).foregroundStyle(.orange)
            } else {
                Text("不会创建任务或加载模型。配置改变后需重新检查；提交时服务端仍会再次预检。")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .onChange(of: options) { _, _ in cancelCheck() }
        .onChange(of: store.connectionIdentity) { _, _ in cancelCheck() }
        .onDisappear { cancelCheck() }
    }

    private func cancelCheck() {
        checkGeneration += 1
        checkTask?.cancel(); checkTask = nil
        loading = false; result = nil; error = nil; checkedOptions = nil
        checkedConnectionIdentity = nil
    }

    private func beginCheck() {
        guard !loading, let connectionID = store.connectionIdentity else { return }
        checkGeneration += 1
        let request = RequestIdentity(generation: checkGeneration, connectionID: connectionID)
        let submitted = options
        loading = true; error = nil; result = nil
        checkTask = Task {
            defer {
                if request.isCurrent(generation: checkGeneration, connectionID: store.connectionIdentity,
                                     cancelled: Task.isCancelled) {
                    loading = false; checkTask = nil
                }
            }
            do {
                let response = try await store.runtimePreflight(options: submitted)
                guard submitted == options,
                      request.isCurrent(generation: checkGeneration, connectionID: store.connectionIdentity,
                                        cancelled: Task.isCancelled) else { return }
                checkedOptions = submitted; checkedConnectionIdentity = request.connectionID; result = response
            } catch {
                guard submitted == options,
                      request.isCurrent(generation: checkGeneration, connectionID: store.connectionIdentity,
                                        cancelled: Task.isCancelled),
                      !RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) else { return }
                checkedOptions = submitted; checkedConnectionIdentity = request.connectionID
                self.error = error.localizedDescription
            }
        }
    }
}

@MainActor
struct RuntimeCapabilitiesPanel: View {
    @EnvironmentObject private var store: JobStore
    @StateObject private var model = RuntimeCapabilitiesModel()
    @AppStorage(OmlxSettings.baseURLDefaultsKey) private var configuredBaseURL = OmlxSettings.defaultBaseURL
    @AppStorage(LmstudioSettings.baseURLDefaultsKey) private var configuredTextBaseURL = LmstudioSettings.defaultBaseURL
    private var options: JobOptions {
        var value = JobOptions.externalLocal
        value.omlxBaseURL = DevelopmentTestSession.isRequested ? OmlxSettings.defaultBaseURL : configuredBaseURL
        value.lmstudioBaseURL = DevelopmentTestSession.isRequested ? LmstudioSettings.defaultBaseURL : configuredTextBaseURL
        return value
    }
    var body: some View {
        let checking = model.isChecking(options: options, connectionIdentity: store.connectionIdentity)
        VStack(alignment: .leading, spacing: 8) {
            Button(checking ? "探测中…" : "检查服务能力") {
                Task { await model.check(options: options, store: store) }
            }.disabled(checking || !store.sidecarState.isRunning)
            Text("只读取接口声明与模型状态。不获取管理员会话，不执行模型加载或卸载。")
                .font(.caption).foregroundStyle(.secondary)
            if let result = model.report(options: options, connectionIdentity: store.connectionIdentity) {
                if let services = result.services {
                    ForEach(services.keys.sorted(), id: \.self) { provider in
                        if let service = services[provider] {
                            LabeledContent("\(options.services.providers.first { $0.id == provider }?.name ?? provider) 清单",
                                           value: service.inventoryCount.map { "\($0) 个" } ?? "未知（\(service.inventoryStatus)）")
                            Text(service.message).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                } else {
                    LabeledContent("模型清单", value: result.inventoryCount.map { "\($0) 个" } ?? "未知（\(result.inventoryStatus)）")
                }
                LabeledContent("卸载接口声明", value: advertised(result.operations["unload"]?.advertised))
                LabeledContent("加载接口声明", value: advertised(result.operations["load"]?.advertised))
                LabeledContent("驻留状态来源", value: result.residency.truth == "server_reported" ? "服务端本次报告" : "未知（\(result.residency.status)）")
                Text("已声明 ≠ 已授权 ≠ 已验证。此工作台没有启用生命周期写操作。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let error = model.failure(options: options, connectionIdentity: store.connectionIdentity) {
                Text(error).font(.caption).foregroundStyle(.orange)
            }
        }
        .onChange(of: options) { _, _ in model.cancel() }
        .onChange(of: store.connectionIdentity) { _, _ in model.cancel() }
        .onDisappear { model.cancel() }
    }
    private func advertised(_ value: Bool?) -> String {
        guard let value else { return "无法确定" }
        return value ? "已声明，未执行验证" : "本次 schema 未声明"
    }
}

@MainActor
struct RuntimeInsightsView: View {
    @EnvironmentObject private var store: JobStore
    @ObservedObject var job: JobViewModel
    @State private var metrics: JobMetrics?
    @State private var sampledJob: String?
    @State private var sampledConnection: UUID?
    @State private var error: String?
    @State private var exportHint: String?
    @State private var exporting = false

    var body: some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Label("运行洞察", systemImage: "chart.bar.xaxis").font(.headline)
                    Spacer()
                    Button(exporting ? "导出中…" : "导出诊断包") { Task { await export() } }
                        .disabled(exporting || !store.sidecarState.isRunning)
                }
                if sampledJob == job.id, sampledConnection == store.connectionIdentity, let metrics {
                    HStack(spacing: 24) {
                        LabeledContent("本次执行", value: duration(metrics.executionSeconds))
                        LabeledContent("本次排队", value: duration(metrics.queueSeconds))
                    }.monospacedDigit()
                    if let rows = metrics.nativeModels, !rows.isEmpty {
                        DisclosureGroup("本任务的内置模型（\(rows.count)）") {
                            VStack(alignment: .leading, spacing: 9) {
                                ForEach(rows) { row in
                                    VStack(alignment: .leading, spacing: 3) {
                                        Label("\(row.role.displayName) · \(row.modelID)", systemImage: row.role.symbol)
                                            .font(.callout.weight(.medium))
                                        Text("权重 \(row.weightsSHA256.prefix(12))").font(.caption.monospaced())
                                            .help(row.weightsSHA256).textSelection(.enabled)
                                        Text("请求 \(row.requests) · 已返回 \(row.responses) · 失败 \(row.failed) · 待确定 \(row.unresolved)")
                                        if row.measuredRequests > 0 {
                                            Text("\(row.measuredRequests) 次计时 · 累计 \(duration(row.elapsedMS / 1000))")
                                        }
                                        if let bytes = row.workerPeakBytes {
                                            Text(String(format: "MLX 进程峰值 %.2f GiB", Double(bytes) / 1_073_741_824))
                                        }
                                        if row.role == .translate || row.role == .rewrite {
                                            Text("输入 \(row.promptTokens) · 生成 \(row.generatedTokens) · 复用 \(row.cachedTokens) token")
                                            if row.firstTokenSamples > 0 {
                                                Text(String(format: "平均首 token %.2f 秒（%d 次）",
                                                            row.firstTokenTotalMS / Double(row.firstTokenSamples) / 1000,
                                                            row.firstTokenSamples))
                                            }
                                        }
                                    }
                                }
                            }
                            .font(.caption).monospacedDigit().foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 4)
                        }.accessibilityIdentifier("metrics.nativeModels")
                    }
                    Text(etaText(metrics.eta)).font(.callout)
                    Text("预计时间不包含未来排队；至少 3 次相似配置成功运行才开始估算。Mock 与真实模型样本隔离。")
                        .font(.caption).foregroundStyle(.secondary)
                    if metrics.persistenceStatus != "available" || metrics.historyStatus != "available" {
                        Label("历史记录暂不可用，不影响任务执行", systemImage: "exclamationmark.triangle")
                            .font(.caption).foregroundStyle(.orange)
                    }
                } else { Text("尚无运行数据").foregroundStyle(.secondary) }
                Text("诊断包只含状态、耗时和资源数字，不含源文件、URL、字幕、日志或密钥；导出后仍请检查再分享。")
                    .font(.caption).foregroundStyle(.secondary)
                if let error { Text(error).font(.caption).foregroundStyle(.orange) }
                if let exportHint { Text(exportHint).font(.caption).foregroundStyle(.secondary) }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(4)
        }
        .task(id: "\(job.id)-\(job.status.state.rawValue)-\(store.connectionIdentity?.uuidString ?? "")") {
            repeat {
                await refresh()
                if job.status.state.isIdle { break }
                do { try await Task.sleep(for: .seconds(3)) } catch { break }
            } while !Task.isCancelled
        }
    }
    private func duration(_ seconds: Double) -> String {
        guard seconds.isFinite, seconds >= 0 else { return "未知" }
        let bounded = min(seconds, 315360000)
        return bounded < 60 ? String(format: "%.0f 秒", bounded) : String(format: "%.1f 分钟", bounded / 60)
    }
    private func etaText(_ eta: JobMetrics.ETA) -> String {
        switch eta.status {
        case "awaiting_review": return "等待校对确认后继续配音，当前不计算剩余时间"
        case "terminal": return "本次执行已结束"
        case "overrun": return "已超出历史耗时范围，暂不显示倒计时"
        case "estimated":
            guard let lower = eta.lowerSeconds, let upper = eta.upperSeconds else { return "待校准" }
            return "预计剩余执行时间：\(duration(lower)) – \(duration(upper))（历史范围估算）"
        default: return "预计剩余时间：待校准"
        }
    }
    private func refresh() async {
        guard let client = store.client else { return }
        do {
            let currentJob = job.id
            let response = try await client.jobMetrics(id: currentJob)
            guard !Task.isCancelled, currentJob == job.id, client.connectionID == store.connectionIdentity else { return }
            sampledJob = currentJob; sampledConnection = client.connectionID
            metrics = response; error = nil
        } catch { if !Task.isCancelled { self.error = "运行数据读取失败：\(error.localizedDescription)" } }
    }
    private func export() async {
        guard let client = store.client else { return }
        let panel = NSSavePanel()
        panel.title = "保存本地诊断包"
        panel.nameFieldStringValue = "yt2zh-diagnostics.zip"
        panel.allowedContentTypes = [.zip]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        exporting = true; exportHint = nil
        defer { exporting = false }
        do {
            let data = try await client.diagnostics(id: job.id)
            let scoped = url.startAccessingSecurityScopedResource()
            defer { if scoped { url.stopAccessingSecurityScopedResource() } }
            try data.write(to: url, options: .atomic)
            exportHint = "已保存到所选位置。没有上传。"
        } catch { exportHint = "导出失败：\(error.localizedDescription)" }
    }
}
