import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct VoiceReferenceInputView: View {
    @EnvironmentObject private var store: JobStore
    @Binding var path: String?
    @Binding var text: String?
    @Binding var startFrame: Int?
    @Binding var endFrame: Int?
    @Binding var selectionToken: String?
    @ObservedObject var model: VoiceReferenceModel
    var taskID: String? = nil
    var taskSourcePath: String? = nil
    var inputPlaybackAllowed = true
    @State private var retry = UUID()
    @State private var startText = "0"
    @State private var endText = "8"
    @State private var rangeError: String?
    @State private var pendingRange = false
    private var source: String { (path ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
    private var key: VoiceReferenceKey { VoiceReferenceKey(source: source, connectionIdentity: store.connectionIdentity, startFrame: startFrame, endFrame: endFrame) }
    private var report: VoiceReferenceInspection? { model.state.report(for: key) }
    private var requestKey: String { "\(key.source)|\(key.connectionIdentity?.uuidString ?? "")|\(startFrame ?? -1)|\(endFrame ?? -1)|\(retry)" }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                TextField("参考音频 WAV（可选）", text: Binding(get: { path ?? "" }, set: { path = $0.isEmpty ? nil : $0 }))
                    .textFieldStyle(.roundedBorder).accessibilityIdentifier("newJob.voiceRefPath")
                Button("选择文件…") {
                    let panel = NSOpenPanel(); panel.allowedContentTypes = [.wav]
                    panel.allowsMultipleSelection = false; panel.canChooseDirectories = false
                    if panel.runModal() == .OK, let url = panel.url { path = url.path }
                }
                if let taskSourcePath { Button("使用任务原声") { path = taskSourcePath } }
            }
            if !source.isEmpty {
                if let report, report.isSupported {
                    Text(String(format: "音频 %.2f 秒 · 已选 %.3f–%.3f 秒（%.3f 秒）", report.durationSeconds,
                        report.selection.startSeconds, report.selection.endSeconds, report.selectedSeconds))
                        .font(.caption.monospacedDigit()).accessibilityIdentifier("newJob.referenceInfo")
                    HStack(spacing: 8) {
                        Text("起点（秒）")
                        TextField("起点", text: rangeBinding(start: true)).frame(width: 100)
                        Text("终点（秒）")
                        TextField("终点", text: rangeBinding(start: false)).frame(width: 100)
                        Button("应用选段") { applyRange(report) }
                        if pendingRange { Text("选段尚未应用").font(.caption).foregroundStyle(.orange) }
                    }.textFieldStyle(.roundedBorder)
                    if let rangeError { Text(rangeError).font(.caption).foregroundStyle(.orange) }
                    if report.usable && inputPlaybackAllowed {
                        ReferencePlaybackView(url: URL(fileURLWithPath: source), seconds: report.selection.endSeconds,
                            startSeconds: report.selection.startSeconds,
                            validate: { !pendingRange && model.canUse(source: source, connectionIdentity: store.connectionIdentity, startFrame: startFrame, endFrame: endFrame) },
                            taskClient: source == taskSourcePath ? store.client : nil,
                            taskID: source == taskSourcePath ? taskID : nil, taskReference: false)
                            .id(requestKey + report.selection.token)
                    } else if !report.usable {
                        Label(report.reason ?? "参考音频不可用", systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                    } else {
                        Text("任务内参考请生成处理对照后试听独立副本。").font(.caption).foregroundStyle(.secondary)
                    }
                    if report.warnings.contains("REFERENCE_POSSIBLE_CLIPPING") {
                        Text("选段可能削波，建议选择更清晰的语音。").font(.caption).foregroundStyle(.orange)
                    }
                } else if model.state.isInspecting {
                    ProgressView("检查参考选段…").controlSize(.small)
                } else if let error = model.state.error {
                    Text(error).font(.caption).foregroundStyle(.red)
                }
                Button("重新检查") { selectionToken = nil; retry = UUID() }.buttonStyle(.link)
            }
            TextField("所选片段的原文（可选）", text: Binding(get: { text ?? "" }, set: { text = $0.isEmpty ? nil : $0 }), axis: .vertical)
                .lineLimit(2...5).textFieldStyle(.roundedBorder).accessibilityIdentifier("newJob.voiceRefText")
            Text("选择连续、清晰、单人说话的片段，最长8秒。原文只对应所选片段；留空时在生成配音前识别。检查与试听不会调用模型，也不判断音色或文字准确性。")
                .font(.caption).foregroundStyle(.secondary)
        }
        .task(id: requestKey) {
            selectionToken = nil
            await model.inspect(source: source, startFrame: startFrame, endFrame: endFrame,
                client: store.client, connectionIdentity: { store.connectionIdentity })
            guard !Task.isCancelled, let report, !pendingRange else { return }
            selectionToken = report.usable ? report.selection.token : nil
            startText = String(format: "%.6f", report.selection.startSeconds)
            endText = String(format: "%.6f", report.selection.endSeconds)
        }
        .onChange(of: source) { _, _ in
            model.cancel(); startFrame = nil; endFrame = nil; selectionToken = nil; text = nil
            pendingRange = false; rangeError = nil
        }
        .onDisappear { model.cancel() }
    }
    private func rangeBinding(start: Bool) -> Binding<String> {
        Binding(get: { start ? startText : endText }, set: { value in
            if start { startText = value } else { endText = value }
            pendingRange = true; selectionToken = nil; rangeError = nil
        })
    }
    private func applyRange(_ report: VoiceReferenceInspection) {
        guard let start = Double(startText.trimmingCharacters(in: .whitespacesAndNewlines)),
              let end = Double(endText.trimmingCharacters(in: .whitespacesAndNewlines)),
              let range = VoiceReferenceRangePolicy.frames(startSeconds: start, endSeconds: end,
                  sampleRate: report.sampleRate, totalFrames: report.totalFrames) else {
            rangeError = "请输入音频范围内的起止秒数，终点大于起点，时长不超过8秒。"; return
        }
        if range.start != report.selection.startFrame || range.end != report.selection.endFrame { text = nil }
        startFrame = range.start; endFrame = range.end; selectionToken = nil
        pendingRange = false; rangeError = nil; retry = UUID()
    }
}

struct ReferencePlaybackView: View {
    let url: URL
    let seconds: Double
    var startSeconds: Double = 0
    var validate: () -> Bool = { true }
    var taskClient: SidecarClient? = nil
    var taskID: String? = nil
    var taskReference = true
    var label = "试听所选片段"
    @StateObject private var player: ReviewPlayerModel
    @State private var error: String?
    @State private var generation = UUID()
    @State private var work: Task<Void, Never>?
    @State private var preparing = false
    init(url: URL, seconds: Double, startSeconds: Double = 0, validate: @escaping () -> Bool = { true },
         taskClient: SidecarClient? = nil, taskID: String? = nil, taskReference: Bool = true,
         label: String = "试听所选片段", owner: UUID = UUID()) {
        self.url = url; self.seconds = seconds; self.startSeconds = startSeconds; self.validate = validate
        self.taskClient = taskClient; self.taskID = taskID; self.taskReference = taskReference; self.label = label
        _player = StateObject(wrappedValue: ReviewPlayerModel(owner: owner))
    }
    var body: some View {
        HStack {
            Button {
                guard validate() else { error = "参考文件或选段已变化，请重新检查。"; stop(); return }
                error = nil; preparing = true; let request = UUID(); generation = request
                work = Task {
                    let ready: Bool
                    if let taskClient, let taskID { ready = await player.open(client: taskClient, jobID: taskID, reference: taskReference) }
                    else { ready = await player.loadReference(url) }
                    guard !Task.isCancelled, request == generation else { return }
                    preparing = false
                    guard ready, validate() else {
                        error = player.error ?? "参考文件或选段已变化。"; _ = await player.stopAndRelease(); return
                    }
                    if !taskReference { player.selectAudio(.original) }
                    player.play(from: startSeconds, to: seconds)
                }
            } label: { Label(label, systemImage: "play.circle") }
                .disabled(preparing).accessibilityIdentifier("reference.play")
            Button("停止") { stop() }
            if preparing { ProgressView().controlSize(.small); Text("准备试听…").font(.caption) }
            else if player.ownsPlayback { Text(player.session.transportState.label).font(.caption).foregroundStyle(.secondary) }
            if let message = error ?? player.error { Text(message).font(.caption).foregroundStyle(.orange) }
        }
        .controlSize(.small).accessibilityElement(children: .contain)
        .onDisappear { stop() }
        .onChange(of: validate()) { _, valid in if !valid { stop() } }
    }
    private func stop() {
        generation = UUID(); work?.cancel(); work = nil; player.stop()
        preparing = true; let captured = generation
        Task { _ = await player.stopAndRelease(); if generation == captured { preparing = false } }
    }
}

struct TaskVoiceReferenceView: View {
    @EnvironmentObject private var store: JobStore
    @ObservedObject var job: JobViewModel
    @State private var report: TaskVoiceReference?
    @State private var reportKey: String?
    @State private var audioIdentity: VoiceReferenceFileIdentity?
    @State private var error: String?
    @State private var generation = UUID()
    @State private var retry = UUID()
    private var key: String { "\(job.id)|\(job.referenceSettingsEpoch)|\(job.status.jobDir)|\(job.status.state.rawValue)|\(job.reviewDocument?.revision ?? "")|\(store.connectionIdentity?.uuidString ?? "")" }
    private var currentReport: TaskVoiceReference? { reportKey == key ? report : nil }
    var body: some View {
        DisclosureGroup("实际使用的参考音频") {
            if let report = currentReport, report.isSupported, report.state == "current", let inspection = report.inspection {
                Text(String(format: "任务内参考 %.2f 秒；下方文字对应此完整短片段。", inspection.durationSeconds)).font(.caption)
                ReferencePlaybackView(url: URL(fileURLWithPath: job.status.jobDir).appendingPathComponent("05_ref.wav"), seconds: inspection.selectedSeconds,
                    validate: { reportKey == key && audioIdentity != nil && audioIdentity == VoiceReferenceFileIdentity.read(URL(fileURLWithPath: job.status.jobDir).appendingPathComponent("05_ref.wav").path) },
                    taskClient: store.client, taskID: job.id)
                    .id((report.token ?? "") + key)
                Text(report.text ?? "").font(.callout).textSelection(.enabled)
                Text("可更换参考音频后从配音阶段重新生成；保存参考不会自动调用模型。")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                Text(error ?? "当前没有经验证的参考快照；生成完成并刷新后可查看。旧版或失效参考不作为当前参考。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Button("更换参考音频…") { store.perform(.referenceSettings, job: job) }
                .disabled(!store.desktopContext(for: job).permits(.referenceSettings))
            Button("刷新参考快照") { retry = UUID() }
                .buttonStyle(.link)
                .accessibilityIdentifier("reference.refresh")
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("reference.snapshot")
        .task(id: key + "|" + retry.uuidString) {
            let request = UUID(); generation = request; report = nil; reportKey = nil; audioIdentity = nil; error = nil
            guard job.status.state.isTerminal, let client = store.client else { return }
            let identity = store.connectionIdentity
            let requestKey = key
            let jobID = job.id
            let audioPath = URL(fileURLWithPath: job.status.jobDir).appendingPathComponent("05_ref.wav").path
            let before = VoiceReferenceFileIdentity.read(audioPath)
            do {
                var value: TaskVoiceReference?
                for attempt in 0..<4 {
                    try Task.checkCancellation()
                    do { value = try await client.voiceReference(id: jobID); break }
                    catch SidecarError.api(_, "JOB_BUSY", _, _) where attempt < 3 {
                        try await Task.sleep(for: .milliseconds(200 * (1 << attempt)))
                    }
                }
                guard let value else { return }
                guard !Task.isCancelled, generation == request, key == requestKey, store.connectionIdentity == identity, value.isSupported else { return }
                if let revision = job.reviewDocument?.revision, value.revision != revision { return }
                if value.state == "current", before == nil || VoiceReferenceFileIdentity.read(audioPath) != before { return }
                audioIdentity = before; reportKey = requestKey; report = value
            } catch {
                guard !Task.isCancelled, generation == request, key == requestKey, store.connectionIdentity == identity else { return }
                self.error = error.localizedDescription
            }
        }
        .onDisappear { generation = UUID(); report = nil; reportKey = nil; audioIdentity = nil }
    }
}
