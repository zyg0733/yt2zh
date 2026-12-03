import SwiftUI

@MainActor
struct ReferenceSettingsView: View {
    @EnvironmentObject private var store: JobStore
    @Environment(\.dismiss) private var dismiss
    @StateObject private var model: ReferenceSettingsModel
    @State private var confirmSave = false
    @State private var confirmProcessing = false
    @State private var confirmUndo = false
    init(job: JobViewModel) {
        let original = UUID(), processed = UUID()
        _model = StateObject(wrappedValue: ReferenceSettingsModel(job: job,
            releasePlayback: { await PlaybackSession.shared.stopAndRelease() },
            originalPreviewOwner: original, processedPreviewOwner: processed,
            releasePreviewPlayback: {
                let first = await PlaybackSession.shared.stopAndRelease(owner: original)
                let second = await PlaybackSession.shared.stopAndRelease(owner: processed)
                return first && second
            }))
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Label("更换参考音频", systemImage: "waveform.badge.mic").font(.title2.bold())
            Text("选择新的音色参考，试听选段并核对原文。保存会保留旧成品，配音、字幕和封装需要重新生成；原文与译文保持不变。")
                .foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if let settings = model.settings {
                        GroupBox("当前参考") {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(settings.cloneVoice ? (settings.voiceRefPath == nil ? "从任务原声自动提取" : "已保存的参考音频") : "当前未启用音色克隆；保存新参考后将启用")
                                if let text = settings.voiceRefText, !text.isEmpty { Text(text).font(.caption).foregroundStyle(.secondary).lineLimit(3) }
                                if let saved = settings.processing {
                                    Text(String(format: "已保存处理：首部移除%d帧，尾部移除%d帧，实际增益%+.2f dB。原始副本已保留。", saved.removedStartFrames, saved.removedEndFrames, saved.gainDB))
                                        .font(.caption).textSelection(.enabled)
                                    Button("还原原始参考…") { confirmUndo = true }.disabled(!model.canUndoProcessing)
                                        .accessibilityIdentifier("reference.processing.undo")
                                }
                                Button(settings.processing == nil ? "使用当前参考作为处理输入" : "使用保留的原始参考重新处理") {
                                    Task { await model.useCurrentReference() }
                                }.disabled(model.isWorking || !settings.canEdit)
                                Text("下面选择的是新参考，取消不会更改任务。").font(.caption).foregroundStyle(.secondary)
                            }.frame(maxWidth: .infinity, alignment: .leading)
                        }
                        GroupBox("选择新参考") {
                            VoiceReferenceInputView(path: $model.path, text: $model.text, startFrame: $model.startFrame,
                                endFrame: $model.endFrame, selectionToken: $model.selectionToken, model: model.inspection,
                                taskID: model.job.id, taskSourcePath: settings.sourceAudioPath,
                                inputPlaybackAllowed: !model.isTaskOwnedInput || model.path == settings.sourceAudioPath).padding(6).id(model.inputEpoch)
                        }.disabled(model.isWorking || !settings.canEdit)
                        processingControls
                        if !settings.canEdit { Text("当前任务不能更换参考，请等待任务停止后重新载入。").foregroundStyle(.orange) }
                    } else if model.isLoading { ProgressView("载入参考设置…") }
                    if let error = model.error { Text(error).font(.callout).foregroundStyle(.orange).textSelection(.enabled) }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(.trailing, 2)
            }
            Divider()
            HStack {
                Button("重新载入设置") { Task { await model.reload() } }.disabled(model.isWorking)
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction).disabled(model.isSaving || model.isCleaning)
                Button(model.isSaving ? "保存中…" : "保存新参考…") { confirmSave = true }
                    .buttonStyle(.borderedProminent).disabled(!model.canSave)
            }
            Text("只保存参考，不自动开始配音。保存后可使用任务中的“从配音阶段重新生成”。")
                .font(.caption).foregroundStyle(.secondary)
        }
        .padding(24).frame(minWidth: 820, idealWidth: 900, maxWidth: 1100, minHeight: 570, idealHeight: 650, maxHeight: 950)
        .task { await model.activate() }
        .interactiveDismissDisabled(model.isSaving || model.isCleaning)
        .onDisappear { model.deactivate() }
        .onChange(of: store.connectionIdentity) { _, _ in model.connectionChanged() }
        .onChange(of: model.job.status.state) { _, _ in model.connectionChanged() }
        .alert("保存新参考音频？", isPresented: $confirmSave) {
            Button("保存参考") { Task { if await model.save() { dismiss() } } }
            Button("取消", role: .cancel) {}
        } message: { Text("选段会保存为任务内独立副本。旧成品保留，重新配音后才会获得使用新音色的结果。本次不会调用模型。") }
        .alert("保存处理后的参考？", isPresented: $confirmProcessing) {
            Button("保存处理") { Task { _ = await model.saveProcessing() } }
            Button("取消", role: .cancel) {}
        } message: {
            Text("请核对裁边后的片段及对应文字：\n\n\(model.preview?.text ?? "（未提供，明确生成配音时才识别）")\n\n首尾静音处理可能影响低声语音，信号检查不证明文字未受损。原始参考和旧成品保留，本次不调用模型。")
        }
        .alert("还原保留的原始参考？", isPresented: $confirmUndo) {
            Button("还原原始参考") { Task { _ = await model.undoProcessing() } }
            Button("取消", role: .cancel) {}
        } message: { Text("将以新的保存版本恢复处理前的独立副本和对应文字。配音下游需要显式重新生成，旧成品保留；本次不调用模型。") }
    }
    private var processingControls: some View {
        GroupBox("参考处理与对照") {
            VStack(alignment: .leading, spacing: 10) {
                Toggle("峰值归一化（目标−3 dBFS，最多上调12 dB）", isOn: $model.recipe.normalizePeak)
                Toggle("处理首尾静音（保留100毫秒保护边）", isOn: $model.recipe.trimEdges)
                Text("只处理当前选区，不改变采样率、通道或内部停顿。两项默认关闭；处理不代表音色或文字准确性改善。")
                    .font(.caption).foregroundStyle(.secondary)
                if model.canSave && !model.canPreview {
                    Text("处理仅支持8–48 kHz、1–2通道的短PCM16参考；仍可使用原有更换参考功能。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                HStack {
                    Button(model.isPreviewing ? "生成预览中…" : "生成处理对照") { Task { _ = await model.generatePreview() } }
                        .disabled(!model.canPreview).accessibilityIdentifier("reference.processing.preview")
                    Button("撤销未保存处理") { Task { await model.discardProcessingPreview() } }
                        .disabled(model.preview == nil || model.isWorking)
                }
                if let preview = model.preview, let files = model.previewFiles {
                    Text(String(format: "原始 %.3f秒 → 处理后 %.3f秒；移除首部%d帧 / 尾部%d帧；增益%+.2f dB。", preview.original.seconds, preview.processed.seconds, preview.removedStartFrames, preview.removedEndFrames, preview.gainDB))
                        .font(.caption.monospacedDigit()).textSelection(.enabled)
                    Text(String(format: "原始 峰值 %.2f / RMS %.2f dBFS；处理后 峰值 %.2f / RMS %.2f dBFS。", preview.original.peakDBFS, preview.original.rmsDBFS, preview.processed.peakDBFS, preview.processed.rmsDBFS))
                        .font(.caption.monospacedDigit())
                    GroupBox("A · 原始选段") {
                        ReferencePlaybackView(url: files.original, seconds: preview.original.seconds,
                            validate: { model.preview?.token == preview.token && model.isPreviewCurrent },
                            label: "试听原始选段", owner: model.originalPreviewOwner).id(preview.token + "original")
                    }
                    GroupBox("B · 处理后（从0秒开始）") {
                        ReferencePlaybackView(url: files.processed, seconds: preview.processed.seconds,
                            validate: { model.preview?.token == preview.token && model.isPreviewCurrent },
                            label: "试听处理后", owner: model.processedPreviewOwner).id(preview.token + "processed")
                    }
                    Text(preview.text ?? "未提供对应文字；保存不会自动识别。")
                        .font(.callout).textSelection(.enabled)
                    ForEach(preview.warnings, id: \.self) { warning in
                        Text(warning == "REFERENCE_ORIGINAL_CLIPPING_NOT_REPAIRED"
                            ? "原始片段已有削波，归一化不能修复；可考虑选择其他片段。"
                            : warning == "REFERENCE_EDGE_TRIM_NOT_WORD_BOUNDARIES"
                            ? "首尾裁边依据音量，不是词语边界；请试听并核对对应文字。"
                            : "处理存在额外信号提示，请核对原始与处理后片段。")
                            .font(.caption).foregroundStyle(.orange)
                    }
                    if !preview.changesAudio { Text("音频没有实际变化，不提交处理版本。").font(.caption).foregroundStyle(.secondary) }
                    Button("保存处理…") { confirmProcessing = true }.disabled(!model.canSaveProcessing)
                        .accessibilityIdentifier("reference.processing.save")
                }
            }.disabled(model.isSaving || model.isCleaning || model.needsRefresh)
                .frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }
    }
}
