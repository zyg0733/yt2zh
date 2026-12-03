//
//  NewJobView.swift
//  yt2zh
//
//  新建任务：把“最常用的决定”放在首屏，把后端/模型细节收进高级选项。
//

import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct NewJobView: View {
    @EnvironmentObject private var store: JobStore
    @Environment(\.dismiss) private var dismiss
    @StateObject private var inspection = MediaInspectionModel()
    @StateObject private var reference = VoiceReferenceModel()

    @State private var urlText = ""
    @State private var options = JobOptions.default
    private enum Page: String, CaseIterable {
        case media = "来源与输出"
        case services = "模型中心"
        case advanced = "处理参数"
    }
    @State private var page = Page.media
    @State private var showQualityGuide = false
    @State private var isCreating = false
    @State private var alignmentSetupPending = false
    @State private var validationError: String?
    @State private var createError: String?
    @State private var glossaryError: String?
    @State private var isLoadingGlossary = false
    @State private var inspectionRetry = UUID()
    @FocusState private var urlFieldFocused: Bool

    private var bundledProfile: Bool { (try? SidecarManager.runtimeLocation().bundled) ?? false }

    var body: some View {
        VStack(spacing: 0) {
            header
            Picker("任务配置", selection: $page) {
                ForEach(Page.allCases, id: \.self) { Text($0.rawValue).tag($0) }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .frame(maxWidth: 420)
            .padding(.bottom, 14)
            .disabled(isCreating)
            Divider()
            // Keep model inspections and unsubmitted editor state alive while
            // navigating. Inactive forms cannot receive input or AX focus.
            ZStack {
                pageContent(.media) { mediaPage }
                pageContent(.services) { servicesPage }
                pageContent(.advanced) { advancedPage }
            }
            .disabled(isCreating)

            Divider()
            footer
        }
        .frame(minWidth: 570, idealWidth: 660, maxWidth: 840, minHeight: 500, idealHeight: 690, maxHeight: 900)
        .interactiveDismissDisabled(isCreating)
        .onAppear(perform: prepareInitialURL)
        .onChange(of: options.backendMode) { _, mode in
            normalizeOptions(for: mode)
        }
        .onChange(of: options.voiceRefPath) { _, _ in
            options.voiceRefText = nil
        }
        .onChange(of: options.services.roles.asr.timestampMode) { _, mode in
            if mode != .word { options.realignSubtitles = false }
        }
        .onChange(of: options.services.alignment) { _, value in
            if value == nil { options.forcedAlignment = nil }
        }
        .onChange(of: options.forcedAlignment) { _, value in
            if value != nil { options.realignSubtitles = false }
        }
        .onChange(of: options.realignSubtitles) { _, value in
            if value { options.forcedAlignment = nil }
        }
        .onChange(of: urlText) { _, _ in
            validationError = nil
            createError = nil
            options.subtitleInputPath = nil
        }
        .task(id: (store.connectionIdentity?.uuidString ?? "") + localRoles.map(\.rawValue).joined(separator: ",")) {
            for role in localRoles {
                guard !Task.isCancelled else { return }
                await store.inspectLocalModel(role)
            }
        }
        .task(id: inspectionKey) { await inspectLocalSource() }
        .onDisappear { inspection.cancel(); reference.cancel() }
    }

    private func pageContent<Content: View>(_ item: Page, @ViewBuilder content: () -> Content) -> some View {
        content()
            .opacity(page == item ? 1 : 0)
            .disabled(page != item)
            .allowsHitTesting(page == item)
            .accessibilityHidden(page != item)
            .zIndex(page == item ? 1 : 0)
    }

    private var mediaPage: some View {
        VStack(spacing: 0) {
            sourceCard
            Form {
                if inspectionSource != nil {
                    Section("来源检查") {
                        mediaInspectionSummary
                    }
                }
                if !isStandaloneSubtitle && (localSourceURL != nil || YouTubeURL.normalize(trimmedSource) != nil) {
                    Section("原文字幕（可选）") { attachedSubtitleControl }
                }
                Section("处理方式") {
                    Picker("质量", selection: $options.quality) {
                        Text("标准").tag(Quality.default)
                        Text("高质量").tag(Quality.high)
                    }
                    .pickerStyle(.segmented)

                    HStack {
                        Label(qualitySummary, systemImage: options.quality == .high ? "sparkles" : "bolt")
                            .font(.callout)
                            .foregroundStyle(.secondary)
                        Spacer()
                        Button("查看模型") { showQualityGuide.toggle() }
                            .buttonStyle(.link)
                            .popover(isPresented: $showQualityGuide, arrowEdge: .trailing) {
                                qualityGuide
                                    .padding()
                                    .frame(width: 360)
                            }
                    }

                    outputControls
                }

                if !subtitleOnly { Section("声音") {
                    Toggle(isOn: $options.cloneVoice) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("保留演讲者音色")
                            Text("需要可用参考音频；短参考未填原文时会独立转写。自动选段取决于来源的时间信息，请确保已获得声音使用授权。")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }

                    Toggle(isOn: $options.separateVocals) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("保留背景音乐")
                            Text(bundledProfile ? "此独立发布配置不内嵌 Demucs；开发环境可安装人声分离扩展" : "先做人声/伴奏分离，再把中文配音与背景重新混合；更慢但更自然")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }.disabled(bundledProfile)
                } }

                if options.backendMode == .omlx {
                    Section("本任务术语") {
                        HStack {
                            Text(options.manualGlossary.map { "已选用 \($0.count) 条固定译法" } ?? "未选用固定译法")
                            Spacer()
                            Button(options.manualGlossary == nil ? "选用术语库" : "载入最新术语库") {
                                Task { await useGlossaryLibrary() }
                            }.disabled(isLoadingGlossary)
                            if options.manualGlossary != nil {
                                Button("清除") { options.manualGlossary = nil; glossaryError = nil }
                                    .disabled(isLoadingGlossary)
                            }
                        }
                        if let glossaryError {
                            Text(glossaryError).font(.caption).foregroundStyle(.orange)
                        } else if options.manualGlossary != nil {
                            Text("以这次载入的固定译法创建任务。")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .formStyle(.grouped)
        }
    }

    private var servicesPage: some View {
        Form {
            Section("执行方式") {
                Picker("推理后端", selection: $options.backendMode) {
                    Text("本机模型").tag(BackendMode.omlx)
                    Text("Mock 演示").tag(BackendMode.mock)
                }
            }
            if options.backendMode == .omlx {
                ProviderConfigurationView(configuration: $options.services,
                        alignmentSetupPending: $alignmentSetupPending,
                        activeRoles: activeRoles, showsAlignment: !subtitleOnly)
                if !subtitleOnly, options.services.alignment != nil {
                    Section("对齐范围") {
                        Picker("字幕时间定位范围", selection: $options.forcedAlignment) {
                            Text("关闭").tag(Optional<ForcedAlignmentMode>.none)
                            ForEach(ForcedAlignmentMode.allCases.filter { !usesImportedSubtitles || $0 == .dubbed }, id: \.self) { value in
                                Text(value.displayName).tag(Optional(value))
                            }
                        }.accessibilityIdentifier("newJob.forcedAlignment")
                        if options.forcedAlignment != nil {
                            Text("使用实际音频与对应正文定位词时间。原声模式在断句前对齐；最终配音使用实际采用中文，含时长改写结果。")
                                .font(.caption).foregroundStyle(.secondary)
                            if options.forcedAlignment == .sourceAndDubbed {
                                TextField("原文对齐语言，例如 en", text: Binding(
                                    get: { options.services.alignment?.sourceLanguage ?? "" },
                                    set: { options.services.alignment?.sourceLanguage = $0.isEmpty ? nil : $0 }))
                                    .accessibilityIdentifier("newJob.alignment.sourceLanguage")
                                Text("留空时使用语音识别设置的原语言。此处单独设置对齐语言，不会改变已有转写请求。")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
                if let serviceConfigurationError {
                    Label(serviceConfigurationError, systemImage: "exclamationmark.circle")
                        .font(.caption).foregroundStyle(.orange)

                }
            }
            if !subtitleOnly { Section("模型与内存预检") {
                if options.backendMode == .omlx && !uncheckedRoles.isEmpty {
                    Text("先检查本任务所用模型，再查看资源用量。")
                        .font(.caption).foregroundStyle(.secondary)
                } else if options.backendMode == .mock || options.services.usesOnlyLoopbackProviders {
                    RuntimePreflightPanel(options: effectiveOptions)
                } else {
                    Text("远程服务按配置声明接入；此窗口不会自动访问远程模型清单或执行推理。")
                        .font(.caption).foregroundStyle(.secondary)
                }
            } }
        }
        .formStyle(.grouped)
    }

    private var advancedPage: some View {
        Form {
            Section("处理参数") {
                Picker("排队优先级", selection: $options.priority) {
                    ForEach(JobPriority.allCases) { value in
                        Text(value.displayName).tag(value)
                    }
                }
                Text("只影响等待顺序，不抢占正在执行的任务；等待越久，优先级会逐步提高。")
                    .font(.caption).foregroundStyle(.secondary)
                if options.backendMode != .mock {
                    Stepper("字幕单行上限：\(options.maxCharsPerLine) 字",
                            value: $options.maxCharsPerLine, in: 8...40)
                    if !usesImportedSubtitles {
                        Stepper("原文分段目标：\(options.asrMaxChars) 字符",
                                value: $options.asrMaxChars, in: 8...240)
                    }
                    Stepper("译文长度目标：\(options.translationMaxChars) 字",
                            value: $options.translationMaxChars, in: 8...240)
                    Text("字幕单行上限只改变排版；断句或译文目标变化会使相应生成结果失效。")
                        .font(.caption).foregroundStyle(.secondary)
                    if !subtitleOnly, options.services.alignment == nil {
                        Text("先配置可选对齐服务，再启用已知文本对齐。当前使用句级声学字幕。")
                            .font(.caption).foregroundStyle(.secondary)
                    } else if !subtitleOnly, options.forcedAlignment != nil {
                        Text("会向对齐服务发送实际音频与已知正文。源音模式在断句前对齐；最终配音使用实际采用中文。服务缺少正文透传或完整时间时会停止。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if !subtitleOnly, options.forcedAlignment == nil && options.services.roles.asr.timestampMode == .word {
                        Toggle("配音后二次识别并严格对齐字幕", isOn: $options.realignSubtitles)
                            .accessibilityIdentifier("newJob.realignSubtitles")
                        Text("会额外向所选识别服务发送最终中文配音。服务须提供覆盖全文的词时间，识别文字须与实际配音文本一致；缺少时间或文字不一致会停止，不自动重试或替换译文。")
                            .font(.caption).foregroundStyle(.secondary)
                    } else if !subtitleOnly, options.forcedAlignment == nil {
                        Text("配音后二次词级定位需要先为识别服务选择“要求完整词级时间”。当前仍采用句级声学边界。")
                            .font(.caption).foregroundStyle(.secondary)
                    }

                    if !subtitleOnly, options.cloneVoice {
                        VoiceReferenceInputView(path: $options.voiceRefPath, text: $options.voiceRefText,
                            startFrame: $options.voiceRefStartFrame, endFrame: $options.voiceRefEndFrame, selectionToken: $options.voiceRefToken, model: reference)
                        Text("手动短参考未填原文时，会独立转写该参考；未选择参考时尝试从来源提取。Base 模型缺少可用参考时会阻断配音，请提供参考音频及原文。")
                            .font(.caption).foregroundStyle(.secondary)
                    }

                    Text("模型中心会列出本任务所用的本机模型和已选外部服务。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    Label("Mock 会运行完整任务状态机，但不调用真实模型。", systemImage: "testtube.2")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .formStyle(.grouped)
    }

    @ViewBuilder
    private var outputControls: some View {
        if isStandaloneSubtitle {
            LabeledContent("输出", value: "中文和双语 SRT")
        } else {
            Picker("输出", selection: Binding(get: { effectiveOutput }, set: { options.output = $0 })) {
                if !isAudioSource { Text("视频 MP4").tag(OutputFormat.mp4) }
                Text("音频 M4A").tag(OutputFormat.m4a)
                Text("音频 WAV").tag(OutputFormat.wav)
                Text("仅字幕 SRT").tag(OutputFormat.srt)
            }.pickerStyle(.segmented)
        }
        Toggle("先确认原文再翻译", isOn: $options.reviewBeforeTranslate)
            .accessibilityIdentifier("newJob.reviewBeforeTranslate")
        Text("识别或导入原文后暂停，可回听校订并核对任务术语；明确确认后才开始翻译。")
            .font(.caption).foregroundStyle(.secondary)
        if subtitleOnly {
            Text(usesImportedSubtitles ? "按原 SRT 时间轴翻译，生成中文和双语字幕。" : "转写音视频并翻译，生成中文和双语字幕。")
                .font(.caption).foregroundStyle(.secondary)
            Toggle("先校对译文再生成字幕", isOn: $options.reviewBeforeTTS)
                .accessibilityIdentifier("newJob.reviewBeforeTTS")
        } else {
            if effectiveOutput == .mp4 {
                Picker("字幕方式", selection: mp4Subtitles) {
                    ForEach(MP4Subtitles.allCases) { mode in Text(mode.title).tag(mode) }
                }.pickerStyle(.menu)
                Text(mp4Subtitles.wrappedValue.detail).font(.caption).foregroundStyle(.secondary)
            } else {
                Text(OutputProfile(rawValue: effectiveOutput.rawValue)?.detail ?? "未知输出格式")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Toggle("先校对译文再配音", isOn: $options.reviewBeforeTTS)
                .accessibilityIdentifier("newJob.reviewBeforeTTS")
            Text("同步生成中文和双语 SRT 文件。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private var mp4Subtitles: Binding<MP4Subtitles> {
        Binding(get: {
            if options.burnSubtitles { return .burned }
            return options.embedSubtitles ? .soft : .external
        }, set: { mode in
            options.burnSubtitles = mode == .burned
            options.embedSubtitles = mode == .soft
        })
    }

    @ViewBuilder
    private var attachedSubtitleControl: some View {
        HStack {
            if let path = options.subtitleInputPath {
                Label(URL(fileURLWithPath: path).lastPathComponent, systemImage: "captions.bubble")
                    .lineLimit(1).truncationMode(.middle).help(path)
            } else {
                Text("使用 SRT 的原文与时间轴").foregroundStyle(.secondary)
            }
            Spacer()
            Button(options.subtitleInputPath == nil ? "选择 SRT…" : "更换…", action: chooseAttachedSubtitle)
            if options.subtitleInputPath != nil { Button("移除") { options.subtitleInputPath = nil } }
        }
    }

    private var header: some View {
        HStack(spacing: 14) {
            WorkspaceHeading(title: "新建任务", symbol: "film.stack",
                             detail: "从 YouTube、本地音视频或 SRT 制作中文配音与字幕")
            Spacer()
        }
        .padding(.horizontal, 24)
        .padding(.top, 20)
        .padding(.bottom, 14)
    }

    private var sourceCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("来源").font(.headline)
            // Keep this editor outside Form: macOS grouped Form can extract a
            // TextField's label and rearrange the row when its value changes.
            VStack(alignment: .leading, spacing: 10) {
                TextField("", text: $urlText,
                          prompt: Text("YouTube 链接或本地音视频、SRT 路径"))
                    .labelsHidden()
                    .textFieldStyle(.roundedBorder)
                    .multilineTextAlignment(.leading)
                    .lineLimit(1)
                    .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
                    .autocorrectionDisabled()
                    .accessibilityLabel("YouTube 链接或本地音视频、SRT 路径")
                    .accessibilityIdentifier("newJob.source")
                    .focused($urlFieldFocused)
                    .onSubmit { createIfValid() }
                HStack(spacing: 8) {
                    Button("粘贴链接") { pasteURL() }
                        .accessibilityIdentifier("newJob.paste")
                    Button {
                        chooseLocalMedia()
                    } label: {
                        Label("选择文件…", systemImage: "folder")
                    }
                    .accessibilityIdentifier("newJob.chooseFile")
                    Spacer(minLength: 0)
                }
                .fixedSize(horizontal: false, vertical: true)
                sourceSummary
            }
            .controlSize(.regular)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(12)
            .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 10))
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("newJob.sourceCard")
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
        .disabled(isCreating)
    }

    @ViewBuilder
    private var sourceSummary: some View {
        if let validationError {
            Label(validationError, systemImage: "exclamationmark.circle")
                .accessibilityIdentifier("newJob.validationError")
                .font(.caption)
                .foregroundStyle(.red)
        } else if YouTubeURL.normalize(urlText) != nil {
            Label("YouTube 链接格式有效", systemImage: "link")
                .font(.caption)
                .foregroundStyle(.secondary)
                .accessibilityIdentifier("newJob.urlValid")
            Text("下载时再检查媒体；当前尚未读取在线视频的时长或磁盘需求。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    @ViewBuilder
    private var mediaInspectionSummary: some View {
        if let report = inspectedMedia {
            let subtitle = report.sourceKind == "subtitle"
            Label("\(subtitle ? "SRT 时间轴" : "已读取媒体信息") · \(durationLabel(report.durationSeconds)) · \(byteLabel(report.sizeBytes))",
                  systemImage: subtitle ? "captions.bubble" : (report.hasVideo ? "film" : "waveform"))
                .font(.caption)
                .accessibilityIdentifier("newJob.mediaInfo")
            if !subtitle {
                Text(report.hasVideo ? "包含音轨与视频画面" : "包含音轨，无可复用的视频画面")
                    .font(.caption).foregroundStyle(.secondary)
            }
            diskSummary(report.disk)
            ForEach(report.warnings, id: \.self) { warning in
                Text(warning).font(.caption).foregroundStyle(.orange)
            }
            Button("重新检查", action: retryInspection)
                .buttonStyle(.link).font(.caption)
        } else if inspectionSource.map(isSupportedLocalMedia) != true {
            Label("请选择可读取的音视频或 SRT 文件", systemImage: "exclamationmark.circle")
                .font(.caption).foregroundStyle(.orange)
                .accessibilityIdentifier("newJob.mediaError")
        } else if !store.sidecarState.isRunning {
            Text("等待处理服务连接后检查媒体。")
                .font(.caption).foregroundStyle(.secondary)
        } else {
            if let source = inspectionSource, let message = inspection.failure(source: source, output: requestedOutput,
                                                connectionIdentity: store.connectionIdentity) {
                Label(message, systemImage: "exclamationmark.circle")
                    .font(.caption).foregroundStyle(.red)
                    .accessibilityIdentifier("newJob.mediaError")
                Button("重试检查", action: retryInspection)
                    .buttonStyle(.link).font(.caption)
            } else {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text(requestedOutput == .srt && usesImportedSubtitles
                        ? "正在检查 SRT 时间轴和可用空间…" : "正在检查时长、音视频轨与可用空间…").font(.caption)
                }.accessibilityIdentifier("newJob.mediaInspecting")
            }
        }
    }

    @ViewBuilder
    private func diskSummary(_ disk: MediaDiskBudget) -> some View {
        if let free = disk.freeBytes {
            Text("任务磁盘可用 \(byteLabel(free))；本次最低 \(byteLabel(disk.minimumBytes))，建议预留 \(byteLabel(disk.recommendedBytes))。")
                .font(.caption).foregroundStyle(.secondary)
        } else {
            Text("未能读取任务磁盘的可用空间；建议预留 \(byteLabel(disk.recommendedBytes))。")
                .font(.caption).foregroundStyle(.orange)
        }
        if disk.status == .insufficient {
            Label("空间低于本次最低需求，请释放任务磁盘空间后重新检查。", systemImage: "exclamationmark.triangle")
                .font(.caption).foregroundStyle(.red)
        } else if disk.status == .low {
            Text("可用空间低于建议预留，处理中间文件可能使磁盘不足。")
                .font(.caption).foregroundStyle(.orange)
        }
        Text("空间为当前估算；并行任务、模型文件与重生成备份还会占用空间。提交时会重新检查。")
            .font(.caption).foregroundStyle(.secondary)
    }

    private var hiddenRequirement: (page: Page, reason: String)? {
        if page != .media {
            if trimmedSource.isEmpty { return (.media, "请先添加媒体或字幕来源。") }
            if localInspectionBlocksCreation { return (.media, "请查看来源检查，确认媒体与磁盘空间可用。") }
        }
        if page != .advanced && referenceBlocksCreation {
            return (.advanced, "请检查参考音频的文件与选区。")
        }
        if page != .services, !trimmedSource.isEmpty, let reason = serviceConfigurationError {
            return (.services, reason)
        }
        return nil
    }

    private var footer: some View {
        VStack(spacing: 8) {
            if let createError {
                Label(createError, systemImage: "exclamationmark.triangle.fill")
                    .accessibilityIdentifier("newJob.error")
                    .font(.caption)
                    .foregroundStyle(.red)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if let blocker = hiddenRequirement {
                HStack {
                    Label(blocker.reason, systemImage: "exclamationmark.circle").font(.caption)
                    Spacer()
                    Button(blocker.page.rawValue) { page = blocker.page }.controlSize(.small)
                }.foregroundStyle(.secondary)
            }
            HStack {
                Button("取消") { dismiss() }
                    .accessibilityIdentifier("newJob.cancel")
                    .keyboardShortcut(.cancelAction)
                    .disabled(isCreating)
                Spacer()
                Button {
                    createIfValid()
                } label: {
                    if isCreating {
                        ProgressView().controlSize(.small)
                            .frame(minWidth: 76)
                    } else {
                        Label(subtitleOnly ? "翻译字幕" : "开始处理", systemImage: "play.fill")
                    }
                }
                .keyboardShortcut(.defaultAction)
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("newJob.create")
                .disabled(isCreating || isLoadingGlossary || trimmedSource.isEmpty || !store.sidecarState.isRunning
                          || localInspectionBlocksCreation || referenceBlocksCreation || serviceConfigurationError != nil)
            }
        }
        .padding(16)
    }

    private var qualitySummary: String {
        if usesImportedSubtitles && subtitleOnly { return "使用所选的翻译模型" }
        if subtitleOnly { return "使用所选的识别与翻译模型" }
        return usesImportedSubtitles ? "导入原文字幕，使用所选的翻译与配音模型" : "使用所选的识别、翻译与配音模型"
    }

    private var qualityGuide: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("本次模型配置").font(.headline)
            if activeRoles.contains(.asr) {
                presetRow(title: "语音识别", detail: options.services.roles.asr.modelID,
                    note: usesImportedSubtitles ? "用于需要识别的参考音频或配音后定位" : "识别结果可在原文校对中定位")
                Divider()
            }
            presetRow(
                title: "中文翻译",
                detail: options.services.roles.translate.modelID,
                note: "根据上下文与术语生成译文"
            )
            if !subtitleOnly {
                Divider()
                presetRow(title: "配音长度改写", detail: options.services.roles.rewrite?.modelID ?? "关闭",
                    note: "配音过长时尝试改写并重新生成")
                Divider()
                presetRow(title: "中文配音", detail: options.services.roles.tts.modelID,
                    note: "Base 模型需要可用参考；未填原文的短参考会独立转写")
            }
            Divider()
            Text("内置模型在使用时加载；可在模型中心查看权重位置。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private func presetRow(title: String, detail: String, note: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).bold()
            Text(detail).font(.callout.monospaced())
            Text(note).font(.caption).foregroundStyle(.secondary)
        }
    }

    private func prepareInitialURL() {
        urlFieldFocused = true
        if DevelopmentTestSession.isRequested {
            guard let session = try? DevelopmentTestSession.current() else { return }
            urlText = session.source.path
            options.backendMode = .mock; options.mock = true; options.output = .wav
            options.separateVocals = false; options.cloneVoice = false
            return
        }
        if let prefill = store.newJobPrefillURL {
            urlText = prefill
            store.newJobPrefillURL = nil
            return
        }
        if let pasted = sourcePasteboard?.string(forType: .string),
           YouTubeURL.normalize(pasted) != nil {
            urlText = pasted
        }
    }

    private func pasteURL() {
        guard let pasted = sourcePasteboard?.string(forType: .string) else { return }
        urlText = pasted.trimmingCharacters(in: .whitespacesAndNewlines)
        validationError = nil
    }

    private var sourcePasteboard: NSPasteboard? {
        #if DEBUG
        if DevelopmentTestSession.isRequested {
            // Only the validated test session's unique, synthetic pasteboard.
            // Invalid opt-in must never fall back to the user's clipboard.
            guard let session = try? DevelopmentTestSession.current() else { return nil }
            return NSPasteboard(name: .init(session.root.lastPathComponent))
        }
        #endif
        return .general
    }

    private func chooseLocalMedia() {
        let panel = NSOpenPanel()
        panel.title = "选择音视频或 SRT"
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.allowedContentTypes = [.movie, .audio, UTType(filenameExtension: "srt") ?? .plainText]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        urlText = url.path
        validationError = nil
    }

    private func chooseAttachedSubtitle() {
        let panel = NSOpenPanel()
        panel.title = "选择原文 SRT"
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.allowedContentTypes = [UTType(filenameExtension: "srt") ?? .plainText]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        guard MediaImportPolicy.isSubtitle(url), isSupportedLocalMedia(path: url.path) else {
            createError = "请选择可读取的 SRT 文件。"
            return
        }
        options.subtitleInputPath = url.path
        if options.forcedAlignment == .sourceAndDubbed { options.forcedAlignment = .dubbed }
        createError = nil
    }

    private func normalizeOptions(for mode: BackendMode) {
        options.mock = false // 显式演示开关由 backendMode 统一表达。
        if mode == .mock {
            options.separateVocals = false
            options.realignSubtitles = false
            options.forcedAlignment = nil
        }
    }

    private var effectiveOptions: JobOptions {
        var value = options
        value.omlxBaseURL = nil
        value.lmstudioBaseURL = nil
        if value.backendMode != .omlx { value.manualGlossary = nil }
        value.output = effectiveOutput
        if value.output != .mp4 {
            value.embedSubtitles = false
            value.burnSubtitles = false
        }
        if isStandaloneSubtitle { value.subtitleInputPath = nil }
        if subtitleOnly {
            value.cloneVoice = false
            value.separateVocals = false
            value.voiceRefPath = nil
            value.voiceRefText = nil
            value.voiceRefStartFrame = nil
            value.voiceRefEndFrame = nil
            value.voiceRefToken = nil
            value.realignSubtitles = false
            value.forcedAlignment = nil
        }
        if !subtitleOnly, let path = value.voiceRefPath?.trimmingCharacters(in: .whitespacesAndNewlines),
           reference.canUse(source: path, connectionIdentity: store.connectionIdentity,
               startFrame: value.voiceRefStartFrame, endFrame: value.voiceRefEndFrame),
           let report = reference.state.report(for: VoiceReferenceKey(source: path, connectionIdentity: store.connectionIdentity,
               startFrame: value.voiceRefStartFrame, endFrame: value.voiceRefEndFrame)) {
            value.voiceRefPath = path
            value.bindInspectedReference(report)
        }
        if value.backendMode == .mock { value.services = .localDual }
        else if let resolved = try? resolvedServices() { value.services = resolved }
        if let canonical = try? value.services.canonicalized() { value.services = canonical }
        value.asrModel = value.services.roles.asr.modelID
        value.translateModel = value.services.roles.translate.modelID
        value.ttsModel = value.services.roles.tts.modelID
        value.rewriteModel = value.services.roles.rewrite?.modelID
        value.translateQuantization = value.services.roles.translate.quantization
        value.rewriteQuantization = value.services.roles.rewrite?.quantization
        return value
    }

    private var serviceConfigurationError: String? {
        guard options.backendMode == .omlx else { return nil }
        if !uncheckedRoles.isEmpty {
            return "请在模型中心检查" + uncheckedRoles.map(\.displayName).joined(separator: "、") + "的本机权重。"
        }
        if !subtitleOnly && alignmentSetupPending { return "请完成本机对齐模型检查，或将字幕时间定位服务设为未启用。" }
        do {
            try resolvedServices().validate(cloneVoice: subtitleOnly ? nil : options.cloneVoice)
            if subtitleOnly { return nil }
            if options.forcedAlignment != nil && options.services.alignment == nil { return "请先配置已知文本对齐服务。" }
            if options.forcedAlignment != nil && options.realignSubtitles { return "已知文本强制对齐与二次识别词时间不能同时选择。" }
            if options.forcedAlignment == .sourceAndDubbed,
               options.services.alignment?.sourceLanguage?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true,
               options.services.roles.asr.language?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true {
                return "请填写原语言，例如英文 en，再开始原声对齐。"
            }
            return nil
        }
        catch { return error.localizedDescription }
    }

    private var localSourceURL: URL? {
        let source = trimmedSource
        return source.hasPrefix("/") ? URL(fileURLWithPath: source) : nil
    }
    private var referenceBlocksCreation: Bool {
        guard !subtitleOnly, options.backendMode != .mock, options.cloneVoice,
              let path = options.voiceRefPath?.trimmingCharacters(in: .whitespacesAndNewlines), !path.isEmpty else { return false }
        guard let report = reference.state.report(for: VoiceReferenceKey(source: path, connectionIdentity: store.connectionIdentity,
                  startFrame: options.voiceRefStartFrame, endFrame: options.voiceRefEndFrame)),
              options.voiceRefToken == report.selection.token,
              reference.canUse(source: path, connectionIdentity: store.connectionIdentity,
                  startFrame: options.voiceRefStartFrame, endFrame: options.voiceRefEndFrame) else { return true }
        return false
    }
    private var trimmedSource: String { urlText.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var isStandaloneSubtitle: Bool { localSourceURL.map(MediaImportPolicy.isSubtitle) == true }
    private var usesImportedSubtitles: Bool { isStandaloneSubtitle || options.subtitleInputPath != nil }
    private var requestedOutput: OutputFormat { isStandaloneSubtitle ? .srt : options.output }
    private var effectiveOutput: OutputFormat {
        if let output = inspectedMedia.flatMap({ OutputFormat(rawValue: $0.effectiveOutput) }) { return output }
        if isAudioSource && requestedOutput == .mp4 { return .m4a }
        return requestedOutput
    }
    private var subtitleOnly: Bool { effectiveOutput == .srt }
    private var activeRoles: [InferenceRole] {
        if !subtitleOnly { return InferenceRole.allCases }
        return usesImportedSubtitles ? [.translate] : [.asr, .translate]
    }
    private var localRoles: [InferenceRole] {
        guard options.backendMode == .omlx else { return [] }
        return activeRoles.filter { options.services.profile(for: $0)?.dialect.isBuiltIn == true }
    }
    private var uncheckedRoles: [InferenceRole] {
        localRoles.filter { store.modelChecks[$0]?.report?.usable != true }
    }
    private func resolvedServices() throws -> ProviderServiceConfig {
        var result = options.services
        for role in localRoles {
            guard let report = store.modelChecks[role]?.report, report.usable else {
                throw ProviderConfigurationError.invalid("请检查" + role.displayName + "模型。")
            }
            result = try BuiltInModels.applying(report, role: role, to: result)
        }
        return BuiltInModels.submission(result, activeRoles: Set(activeRoles))
    }
    private var inspectionSource: String? {
        if requestedOutput == .srt, !isStandaloneSubtitle, let path = options.subtitleInputPath { return path }
        return localSourceURL == nil ? nil : trimmedSource
    }
    private var inspectedMedia: MediaInspectionReport? {
        guard let source = inspectionSource else { return nil }
        return inspection.report(source: source, output: requestedOutput,
                          connectionIdentity: store.connectionIdentity)
    }
    private var isAudioSource: Bool {
        localSourceURL.map(MediaImportPolicy.isAudio) == true || inspectedMedia.map { $0.hasAudio && !$0.hasVideo } == true
    }
    private var localInspectionBlocksCreation: Bool {
        inspectionSource != nil && inspectedMedia?.canCreate != true
    }
    private struct InspectionKey: Equatable {
        let source: String
        let output: OutputFormat
        let connectionIdentity: UUID?
        let retry: UUID
    }
    private var inspectionKey: InspectionKey {
        InspectionKey(source: inspectionSource ?? "", output: requestedOutput,
                      connectionIdentity: store.connectionIdentity, retry: inspectionRetry)
    }
    private func inspectLocalSource() async {
        guard !Task.isCancelled else { return }
        guard let source = inspectionSource, isSupportedLocalMedia(path: source),
              store.sidecarState.isRunning else { inspection.cancel(); return }
        let key = inspectionKey
        do { try await Task.sleep(for: .milliseconds(250)) }
        catch { return }
        guard !Task.isCancelled, key == inspectionKey else { return }
        await inspection.inspect(source: key.source, output: key.output, store: store)
    }
    private func retryInspection() {
        inspection.cancel()
        inspectionRetry = UUID()
    }
    private func byteLabel(_ bytes: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
    }
    private func durationLabel(_ seconds: Double) -> String {
        seconds.formatted(.number.precision(.fractionLength(1))) + " 秒"
    }

    private func useGlossaryLibrary() async {
        guard !isLoadingGlossary else { return }
        isLoadingGlossary = true
        glossaryError = nil
        defer { isLoadingGlossary = false }
        do {
            let library = try await store.glossaryLibrary()
            guard options.backendMode == .omlx else { return }
            options.manualGlossary = library.entries.isEmpty ? nil : library.entries
            if library.entries.isEmpty { glossaryError = "术语库为空，可从“任务”菜单添加固定译法。" }
        } catch is CancellationError {
            glossaryError = "本机服务连接已更换，请重新载入术语库。"
        } catch {
            glossaryError = "术语库载入失败。\(error.localizedDescription)"
        }
    }

    private func createIfValid() {
        guard !isCreating, !isLoadingGlossary, store.sidecarState.isRunning, !referenceBlocksCreation else { return }
        guard serviceConfigurationError == nil else { createError = serviceConfigurationError; return }
        let trimmed = urlText.trimmingCharacters(in: .whitespacesAndNewlines)
        let source: String
        if let normalized = YouTubeURL.normalize(trimmed) {
            source = normalized
        } else if isSupportedLocalMedia(path: trimmed) {
            source = trimmed
        } else {
            page = .media
            urlFieldFocused = true
            validationError = "请输入合法 YouTube 链接，或选择受支持的音视频、SRT 文件。"
            return
        }
        guard !localInspectionBlocksCreation else { return }
        validationError = nil
        createError = nil
        let submittedOptions = effectiveOptions
        isCreating = true
        Task {
            let job = await store.createJob(url: source, options: submittedOptions)
            isCreating = false
            if let job {
                store.selectedJobId = job.id
                dismiss()
            } else {
                createError = store.globalError ?? "创建任务失败，请检查推理服务与模型设置"
            }
        }
    }

    private func isSupportedLocalMedia(path: String) -> Bool {
        let candidate = path.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !candidate.isEmpty, FileManager.default.isReadableFile(atPath: candidate) else { return false }
        let url = URL(fileURLWithPath: candidate)
        let directory = (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) ?? false
        return MediaImportPolicy.accepts(url, isDirectory: directory)
    }
}

#Preview {
    NewJobView()
        .environmentObject(JobStore())
}
