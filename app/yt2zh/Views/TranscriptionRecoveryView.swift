import SwiftUI

/// Failed-ASR recovery is an explicit source-audio decision, not a retry of an
/// invalid response. Playback uses the same process-wide owner and read lease.
struct TranscriptionRecoveryView: View {
    @EnvironmentObject private var store: JobStore
    @Environment(\.dismiss) private var dismiss
    @ObservedObject var job: JobViewModel
    @ObservedObject var mediaPlayer: ReviewPlayerModel
    @State private var confirmedNonSpeech = false
    @State private var isOpeningAudio = false
    @State private var playbackError: String?
    @State private var viewGeneration = UUID()

    private var busy: Bool { job.isActionInProgress || job.fileOperation != nil || isOpeningAudio }

    var body: some View {
        ScrollView {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("检查转写异常").font(.title2.bold())
                Spacer()
                Button("关闭") { dismiss() }.disabled(busy)
            }
            Text("识别结果出现异常重复，不代表这段没有人声。请先试听原声，再决定是否保留无对白的尾段。")
                .foregroundStyle(.secondary)
            if let error = job.transcriptionRecoveryError ?? playbackError {
                Text(error).foregroundStyle(.red).textSelection(.enabled)
                    .accessibilityIdentifier("transcriptionRecovery.error")
            }
            if let report = job.transcriptionDiagnostic {
                Text(report.message).textSelection(.enabled)
                if report.available, let failure = report.failure {
                    Text("异常片段：\(timestamp(failure.start)) – \(timestamp(failure.end))")
                        .font(.headline).monospacedDigit()
                    Text("此前 \(report.prefixWindowCount) 个窗口已有可核验的识别缓存；原始响应保留。")
                        .font(.callout).foregroundStyle(.secondary)
                    Button {
                        Task { await preview(report) }
                    } label: {
                        Label("试听异常片段原声", systemImage: "play.circle")
                    }
                    .disabled(busy || !store.sidecarState.isRunning)
                    .accessibilityIdentifier("transcriptionRecovery.preview")
                    if mediaPlayer.ownsPlayback {
                        ReviewMediaPane(model: mediaPlayer, title: "异常片段原声")
                    }
                    if report.canRecoverTail, let duration = report.durationSeconds,
                       let token = report.diagnosticToken {
                        Divider()
                        Toggle("我确认从 \(timestamp(failure.start)) 到片尾 \(timestamp(duration)) 没有需要翻译的人声", isOn: $confirmedNonSpeech)
                            .toggleStyle(.checkbox)
                            .fixedSize(horizontal: false, vertical: true)
                            .disabled(busy)
                            .accessibilityIdentifier("transcriptionRecovery.confirm")
                        Text("将保留这段原声，不为它生成配音或字幕；前面的识别缓存经校验后继续使用。")
                            .font(.caption).foregroundStyle(.secondary)
                        Button("保留尾段原声并继续") {
                            Task {
                                let accepted = await job.confirmSourceAudioTail(
                                    diagnosticToken: token, confirmedNonSpeech: confirmedNonSpeech,
                                    releasingPlayback: { await mediaPlayer.stopAndRelease() })
                                if accepted { dismiss() }
                            }
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(!confirmedNonSpeech || busy || !store.sidecarState.isRunning)
                        .accessibilityIdentifier("transcriptionRecovery.resume")
                    } else {
                        Text("当前异常不能作为无对白尾段恢复。请保留原声与诊断记录；不要直接重跑相同的识别请求。")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                }
            }
            HStack {
                Button("重新检查") {
                    confirmedNonSpeech = false
                    Task { await job.loadTranscriptionDiagnostic() }
                }.disabled(busy || !store.sidecarState.isRunning)
                if job.isActionInProgress || isOpeningAudio { ProgressView().controlSize(.small) }
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(width: 640, height: 640)
        .interactiveDismissDisabled(busy)
        .task(id: store.connectionIdentity) {
            confirmedNonSpeech = false; playbackError = nil
            job.invalidateTranscriptionDiagnostic()
            await job.loadTranscriptionDiagnostic()
        }
        .onChange(of: job.transcriptionDiagnostic?.diagnosticToken) { _, _ in confirmedNonSpeech = false }
        .onDisappear {
            viewGeneration = UUID()
            job.invalidateTranscriptionDiagnostic()
            Task { _ = await mediaPlayer.stopAndRelease() }
        }
    }

    private func timestamp(_ value: Double) -> String {
        String(format: "%02d:%06.3f", Int(value) / 60, value.truncatingRemainder(dividingBy: 60))
    }

    @MainActor private func preview(_ report: TranscriptionDiagnostic) async {
        guard !busy, let failure = report.failure, report.isSupported,
              let client = store.client, job.needsTranscriptionDiagnostic else { return }
        let connection = store.connectionIdentity
        let jobID = job.id
        let generation = viewGeneration
        let token = report.diagnosticToken
        isOpeningAudio = true; playbackError = nil
        defer { isOpeningAudio = false }
        let opened = await mediaPlayer.open(client: client, jobID: jobID)
        guard generation == viewGeneration, connection == store.connectionIdentity,
              job.id == jobID, job.needsTranscriptionDiagnostic,
              !job.isActionInProgress, job.fileOperation == nil,
              job.transcriptionDiagnostic?.diagnosticToken == token else {
            _ = await mediaPlayer.stopAndRelease(); return
        }
        guard opened else { playbackError = mediaPlayer.error ?? "无法打开异常片段原声。"; return }
        mediaPlayer.selectAudio(.original)
        mediaPlayer.play(from: failure.start, to: failure.end)
    }
}
