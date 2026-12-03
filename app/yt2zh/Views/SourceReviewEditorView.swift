import SwiftUI
import AppKit
import UniformTypeIdentifiers

@MainActor
struct SourceReviewEditorView: View {
    @ObservedObject var job: JobViewModel
    @StateObject private var model: SourceReviewWorkspaceModel
    @StateObject private var player = ReviewPlayerModel()
    @EnvironmentObject private var store: JobStore
    @Environment(\.dismiss) private var dismiss
    @State private var showSave = false
    @State private var showRetranslate = false
    @State private var showClose = false
    @State private var exportError: String?
    @State private var rowFilter = SourceReviewRowFilter.all
    @State private var selectedID: Int?
    @State private var playbackBinding: SourceReviewPlaybackBinding?
    @State private var mediaConnectionID: UUID?
    @State private var mediaRequest = ReviewPlaybackState()
    @State private var isOpeningMedia = false
    @State private var playbackNotice: String?
    @State private var structureEdit: SourceStructureEditProposal?
    @FocusState private var searchFocused: Bool
    @FocusState private var editingSegment: Int?
    init(job: JobViewModel) {
        self.job = job
        _model = StateObject(wrappedValue: SourceReviewWorkspaceModel(job: job,
            releasePlayback: { await PlaybackSession.shared.stopAndRelease() }))
    }
    var body: some View {
        VStack(spacing: 0) {
            HStack {
                WorkspaceHeading(title: "修订原文", symbol: "text.badge.checkmark",
                                 detail: model.state.document.map { "原文修订 \($0.revisionNumber)" })
                Spacer()
                TextField("搜索原文或 #句段编号", text: $model.search)
                    .textFieldStyle(.roundedBorder).frame(width: 260).focused($searchFocused)
                    .accessibilityLabel("搜索原始原文、已保存原文或草稿；用井号加编号定位句段")
                    .accessibilityIdentifier("sourceReview.search")
            }.padding(16)
            VStack(alignment: .leading, spacing: 6) {
                if let doc = model.state.document {
                    Text(doc.translationState == "stale" ? "旧译文待更新，请重新翻译后校对。" : doc.translationState == "missing" ? "尚无译文，可按已保存原文开始翻译。" : "现有译文对应已保存原文。")
                        .font(.callout).foregroundStyle(doc.translationState == "current" ? Color.secondary : Color.orange)
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal,16).padding(.bottom,12)
            Divider()
            if model.isLoading && model.state.document == nil {
                ProgressView("载入原文和本地草稿…").frame(maxWidth: .infinity,maxHeight: .infinity)
            } else if model.state.document == nil {
                ContentUnavailableView { Label("原文暂不可用", systemImage: "exclamationmark.triangle") }
                description: { Text(model.loadError ?? (job.importedSubtitles ? "请等待字幕导入并停止任务。" : "请先完成转写并等待任务停止。")) }
                actions: { Button("重新载入") { Task { await model.reload() } }.disabled(model.isWorking) }
            } else {
                HSplitView {
                    sourceMediaPanel.frame(minWidth: 280, idealWidth: 380, maxWidth: 640)
                    sourceTextPanel.frame(minWidth: 560, maxWidth: .infinity)
                }
            }
            Divider()
            VStack(alignment: .leading, spacing: 6) {
                ForEach(messages, id: \.self) { Text($0).font(.caption).foregroundStyle(.orange).textSelection(.enabled) }
                HStack {
                    Text(model.draftStatus).font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("导出草稿…") { exportDraft() }.disabled(model.state.document == nil || model.isWorking)
                    Button("重新载入") { Task { await reloadSource() } }.disabled(model.isWorking || isOpeningMedia)
                    Button("关闭") { close() }.disabled(model.isWorking || isOpeningMedia)
                    Button("保存原文…") { showSave = true }.disabled(!model.state.canSave || model.isWorking || isOpeningMedia)
                    if !job.isAwaitingSourceReview {
                        Button("按已保存原文重新翻译…") { showRetranslate = true }
                            .buttonStyle(.borderedProminent).disabled(!model.state.canRetranslate || model.isWorking || isOpeningMedia || model.draftError != nil)
                    }
                }
                if job.isAwaitingSourceReview {
                    Text("保存并关闭后，在任务详情核对术语并明确确认开始翻译。保存原文不会自动继续。")
                        .font(.caption).foregroundStyle(.secondary).accessibilityIdentifier("sourceReview.checkpointGuidance")
                }
                if model.state.isDirty { Text("未提交的原文草稿不会参与翻译，请先保存。关闭时可保留草稿。").font(.caption).foregroundStyle(.secondary) }
            }.padding(12)
        }
        .frame(minWidth: 1000, idealWidth: 1200, maxWidth: 1600, minHeight: 600, idealHeight: 760, maxHeight: 1100)
        .focusedSceneValue(\.reviewActions, ReviewActions(saveTitle: "保存原文…", canSave: model.state.canSave && !model.isWorking && !isOpeningMedia,
            canPlay: canControlPlayback, save: { guard !model.isWorking && !isOpeningMedia else { return }; showSave = true },
            search: { searchFocused = true }, togglePlayback: { if canControlPlayback { player.togglePlayback() } }))
        .task { await model.activate() }
        .interactiveDismissDisabled(model.isWorking || isOpeningMedia || model.state.isDirty || model.draftError != nil)
        .onDisappear { [model, player] in
            invalidatePlayback()
            Task { _ = await player.stopAndRelease(); await model.deactivate() }
        }
        .onChange(of: store.connectionIdentity) { _, _ in invalidatePlayback() }
        .onChange(of: model.state.document?.revision) { _, _ in invalidatePlayback() }
        .onChange(of: job.status.state) { _, value in if !value.isIdle { invalidatePlayback() } }
        .onChange(of: editingSegment) { _, value in
            player.setEditing(value != nil)
            if value != nil { mediaRequest.stop() }
        }
        .onChange(of: model.search) { _, _ in mediaRequest.stop() }
        .onChange(of: rowFilter) { _, _ in mediaRequest.stop() }
        .onChange(of: model.state.pendingOperations) { _, _ in invalidatePlayback() }
        .sheet(item: $structureEdit) { proposal in
            SourceStructureDraftSheet(proposal: proposal) { operation in
                guard model.state.document?.revision == proposal.revision,
                      model.state.document?.maxSegmentID == proposal.maximum,
                      store.connectionIdentity == proposal.connection,
                      model.state.segments.first(where: { $0.id == proposal.row.id }) == proposal.row else {
                    return "原文或连接已变化，请关闭预览并重新载入。"
                }
                guard model.applyStructure(operation) else { return model.notice ?? "无法修改，请核对来源范围和相邻句。" }
                editingSegment = nil; selectedID = nil; invalidatePlayback()
                return nil
            }
        }
        .alert("保存原文修订？", isPresented: $showSave) {
            Button("保存原文") { Task { _ = await model.save() } }
            Button("取消", role: .cancel) {}
        } message: { Text(job.subtitleOnly ? "保存后，需重新翻译才能生成当前字幕。" : "保存后，需重新翻译才能生成当前配音和字幕。") }
        .alert("按已保存原文重新翻译？", isPresented: $showRetranslate) {
            Button("重新翻译") { Task { if await model.retranslate() { dismiss() } } }
            Button("取消", role: .cancel) {}
        } message: { Text("将调用任务已配置的翻译服务并继续原有流程，替换当前中文修订；不会重新识别音频。尚未提交的译文草稿仍保留，之后可能需要重新核对。") }
        .alert("关闭原文修订？", isPresented: $showClose) {
            Button("保留本地草稿并关闭") { Task { if await model.persistNow() { dismiss() } } }
            Button("放弃原文草稿并关闭", role: .destructive) { Task { if await model.discardAndClose() { dismiss() } } }
            Button("继续编辑", role: .cancel) {}
        } message: { Text("原文草稿与译文草稿独立保存；保留本地草稿不会提交原文或启动翻译。") }
    }
    private var messages: [String] { [model.loadError, model.state.error, model.draftError, model.notice, exportError].compactMap { $0 } }
    private var filteredRows: [SourceReviewSegment] {
        let saved = Dictionary(uniqueKeysWithValues: (model.state.document?.segments ?? []).map { ($0.id, $0.text) })
        return model.state.segments.filter { row in
            editingSegment == row.id || (rowFilter.matches(row, hasConflict: model.state.conflicts.contains(row.id))
                && ReviewRowPresentation.matchesSearch(model.search, id: row.id, source: row.originalText,
                    translated: row.text, savedTranslated: saved[row.id]))
        }
    }
    private var sourceTextPanel: some View {
        let rows = filteredRows
        return VStack(spacing: 0) {
            HStack {
                Picker("原文筛选", selection: $rowFilter) {
                    ForEach(SourceReviewRowFilter.allCases, id: \.self) { Text($0.title).tag($0) }
                }.pickerStyle(.segmented).accessibilityIdentifier("sourceReview.filter")
                Text("\(rows.count)/\(model.state.segments.count) 句").font(.caption).foregroundStyle(.secondary)
            }.padding(12)
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 12) {
                        ForEach(rows) { row in sourceRow(row).id(row.id) }
                        if rows.isEmpty { Text("没有匹配的句段").foregroundStyle(.secondary).padding() }
                    }.padding(16)
                }
                .onChange(of: selectedID) { _, id in
                    guard let id, editingSegment == nil, rows.contains(where: { $0.id == id }) else { return }
                    withAnimation { proxy.scrollTo(id, anchor: .center) }
                }
            }
        }
    }
    private var hasSourceMedia: Bool { !job.hasNoMedia || model.state.document?.sourceAudioSHA256 != nil }
    private var canControlPlayback: Bool {
        model.canPrepareSourcePlayback && !isOpeningMedia && player.ownsPlayback && playbackBinding != nil
            && mediaConnectionID != nil && mediaConnectionID == store.connectionIdentity
    }
    private var sourceMediaPanel: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if hasSourceMedia {
                    if playbackBinding != nil, player.ownsPlayback {
                        ReviewMediaPane(model: player, title: "原始媒体 · 原声", sourceOnly: true)
                            .disabled(!canControlPlayback).allowsHitTesting(canControlPlayback)
                    } else if isOpeningMedia {
                        ProgressView("正在打开并核对原声…").frame(maxWidth: .infinity, minHeight: 240)
                    } else {
                        ContentUnavailableView("原声校订", systemImage: "play.rectangle",
                            description: Text("打开原声或选择一句试听，与右侧原文对照。"))
                            .frame(minHeight: 240)
                    }
                    if !canControlPlayback || player.error != nil {
                        Button(isOpeningMedia ? "正在打开原声…" : "打开原声") { Task { _ = await openSourceMedia() } }
                            .disabled(!model.canPrepareSourcePlayback || isOpeningMedia)
                            .accessibilityIdentifier("sourceReview.openMedia")
                    }
                    if let selectedID { Text("已选择句段 #\(selectedID)").font(.caption).accessibilityIdentifier("sourceReview.selected") }
                    Text("点击句段的“试听原声”，按已保存来源区间播放并在句末停止。区间可能为估算时间，可能包含相邻语音。")
                        .font(.caption).foregroundStyle(.secondary)
                    Text(model.state.hasPendingStructure ? "存在未保存的结构或时间调整。请先保存，再按新区间试听原声。"
                        : "草稿不会修改原媒体或开始翻译。保存和重译前会先停止播放并释放媒体。")
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    Label("此任务仅含字幕，没有可试听的原声。", systemImage: "text.alignleft").font(.callout)
                    Text("仍可校订原文、保存和翻译。").font(.caption).foregroundStyle(.secondary)
                }
                if let playbackNotice { Text(playbackNotice).font(.caption).foregroundStyle(.secondary).accessibilityIdentifier("sourceReview.playbackNotice") }
            }.padding(12)
        }
    }
    private func invalidatePlayback() {
        mediaRequest.stop(); playbackBinding = nil; mediaConnectionID = nil; player.stop()
    }
    private func reloadSource() async {
        guard !isOpeningMedia, !model.isWorking else { return }
        invalidatePlayback()
        guard await player.stopAndRelease() else { playbackNotice = "原声尚未释放，请重新打开后再载入。"; return }
        await model.reload()
    }
    private func openSourceMedia() async -> Bool {
        guard !isOpeningMedia, model.canPrepareSourcePlayback, hasSourceMedia,
              let document = model.state.document, let connection = store.connectionIdentity,
              let client = store.client else { return false }
        editingSegment = nil
        let request = mediaRequest.begin(range: nil)
        isOpeningMedia = true; playbackBinding = nil; mediaConnectionID = nil
        defer { isOpeningMedia = false; _ = mediaRequest.finish(request) }
        let opened = await player.open(client: client, jobID: job.id, sourceOnly: true)
        guard opened, mediaRequest.accepts(request), connection == store.connectionIdentity,
              document == model.state.document, !Task.isCancelled else {
            _ = await player.stopAndRelease(); playbackNotice = player.error ?? "原文或连接已变化，请重新打开原声。"; return false
        }
        guard let verified = await model.verifySourcePlaybackDocument(document), mediaRequest.accepts(request),
              connection == store.connectionIdentity, let manifest = player.manifest,
              let binding = SourceReviewPlaybackPolicy.bind(document: document, revalidated: verified, manifest: manifest) else {
            _ = await player.stopAndRelease(); playbackNotice = "无法将原声绑定到当前原文，请重新载入后重试。"; return false
        }
        playbackBinding = binding; mediaConnectionID = connection
        playbackNotice = "原声已就绪；选择需要回听的句段。"
        return true
    }
    private func audition(_ id: Int) async {
        guard model.canPrepareSourcePlayback, !isOpeningMedia else { return }
        editingSegment = nil
        if !canControlPlayback { guard await openSourceMedia() else { return } }
        guard canControlPlayback else { return }
        if let reason = player.session.auditionSource(segmentID: id, owner: player.owner,
            document: model.state.document, binding: playbackBinding) { playbackNotice = reason; return }
        selectedID = id
        playbackNotice = "句段 #\(id) 原声：按已保存来源区间试听，到句末停止；草稿保持未提交。"
    }
    private func sourceRow(_ row: SourceReviewSegment) -> some View {
        let saved = model.state.document?.segments.first(where: { $0.id == row.id })
        let pendingLayout = saved.map { !row.sameLayout(as: $0) } ?? true
        let pendingText = saved.map { !SourceReviewSegment.sameText(row.text, $0.text) } ?? true
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("第\(row.position ?? ((model.state.segments.firstIndex(where: { $0.id == row.id }) ?? 0) + 1))段 · #\(row.id)").font(.headline)
                Text(String(format: "%.2f–%.2f 秒", row.start, row.end)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                Spacer()
                if hasSourceMedia {
                    Button("试听原声") { Task { await audition(row.id) } }
                        .controlSize(.small).disabled(!model.canPrepareSourcePlayback || isOpeningMedia)
                        .accessibilityLabel("试听编号\(row.id)的句段原声，到来源区间末停止")
                        .accessibilityIdentifier("sourceReview.audition.\(row.id)")
                }
                if pendingLayout || pendingText {
                    Text(pendingLayout ? "结构/时间草稿 · 未提交" : "原文草稿 · 未提交").font(.caption).foregroundStyle(.orange)
                } else if row.changed || row.layoutChanged == true { Text("已修订 · 按句段定位").font(.caption).foregroundStyle(.secondary) }
            }
            if model.state.document?.canEditStructure == true {
                HStack {
                    Button("调整区间…") { proposeStructure(.retime, row: row) }
                        .accessibilityIdentifier("sourceReview.retime.\(row.id)")
                    Button("拆分本句…") { proposeStructure(.split, row: row) }
                        .disabled(row.text.count < 2)
                        .accessibilityIdentifier("sourceReview.split.\(row.id)")
                    Button("与下一句合并…") {
                        guard let index = model.state.segments.firstIndex(where: { $0.id == row.id }), index + 1 < model.state.segments.count else { return }
                        proposeStructure(.merge, row: row, next: model.state.segments[index + 1])
                    }
                    .disabled(model.state.segments.last?.id == row.id)
                    .accessibilityIdentifier("sourceReview.merge.\(row.id)")
                }.controlSize(.small)
                    .disabled(!model.state.canEditStructure || model.isWorking || isOpeningMedia)
                if let origins = row.originIDs, let start = row.originalStart, let end = row.originalEnd {
                    Text("来源编号 \(origins.map { "#\($0)" }.joined(separator: "、")) · 原区间 \(String(format: "%.3f–%.3f 秒", start, end))")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            HStack(alignment: .top, spacing: 20) {
                VStack(alignment: .leading, spacing: 6) {
                    Text(job.importedSubtitles ? "导入的 SRT 原文" : "原始识别").font(.caption).foregroundStyle(.secondary)
                    Text(row.originalText).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                }.frame(maxWidth: .infinity, alignment: .leading)
                VStack(alignment: .leading, spacing: 6) {
                    Text("用于翻译的原文").font(.caption).foregroundStyle(.secondary)
                    TextEditor(text: Binding(get: { model.state.segments.first(where: { $0.id == row.id })?.text ?? "" },
                                             set: { model.update(id: row.id, text: $0) }))
                        .font(.body).frame(minHeight: 80, maxHeight: 200)
                        .focused($editingSegment, equals: row.id)
                        .disabled(model.isWorking || isOpeningMedia || model.state.incompatibleDraft != nil)
                        .accessibilityLabel("编号 \(row.id) 的原文修订")
                        .accessibilityIdentifier("sourceReview.edit.\(row.id)")
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            if model.state.conflicts.contains(row.id) {
                Text("当前已保存：\(model.state.document?.segments.first(where: { $0.id == row.id })?.text ?? "")")
                    .font(.caption).foregroundStyle(.orange).textSelection(.enabled)
                HStack {
                    Button("保留我的原文草稿") { model.resolve(id: row.id, useServer: false) }
                    Button("使用已保存原文") { model.resolve(id: row.id, useServer: true) }
                }.controlSize(.small).disabled(model.isWorking)
            }
        }.padding(12).background(selectedID == row.id ? Color.accentColor.opacity(0.1) : Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 10))
    }
    private func close() {
        if model.state.isDirty || model.draftError != nil { showClose = true }
        else { dismiss() }
    }
    private func proposeStructure(_ action: SourceStructureEditProposal.Action, row: SourceReviewSegment, next: SourceReviewSegment? = nil) {
        guard model.state.canEditStructure, let document = model.state.document, let connection = store.connectionIdentity else { return }
        structureEdit = SourceStructureEditProposal(action: action, row: row, next: next,
            revision: document.revision, maximum: document.maxSegmentID, connection: connection)
    }
    private func exportDraft() {
        let panel = NSSavePanel(); panel.allowedContentTypes = [.plainText]; panel.nameFieldStringValue = "原文修订草稿.txt"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do { try model.state.exportText.write(to: url, atomically: true, encoding: .utf8); exportError = nil }
        catch { exportError = "草稿导出失败：\(error.localizedDescription)" }
    }
}

private struct SourceStructureEditProposal: Identifiable {
    enum Action { case split, merge, retime }
    let id = UUID()
    let action: Action
    let row: SourceReviewSegment
    let next: SourceReviewSegment?
    let revision: String
    let maximum: Int?
    let connection: UUID
}

@MainActor
private struct SourceStructureDraftSheet: View {
    let proposal: SourceStructureEditProposal
    let apply: (SourceStructureOperation) -> String?
    @Environment(\.dismiss) private var dismiss
    @State private var splitIndex: Int
    @State private var splitTime: String
    @State private var start: String
    @State private var end: String
    @State private var error: String?

    init(proposal: SourceStructureEditProposal, apply: @escaping (SourceStructureOperation) -> String?) {
        self.proposal = proposal; self.apply = apply
        _splitIndex = State(initialValue: max(1, proposal.row.text.count / 2))
        _splitTime = State(initialValue: String((proposal.row.start + proposal.row.end) / 2))
        _start = State(initialValue: String(proposal.row.start)); _end = State(initialValue: String(proposal.row.end))
    }
    private var title: String {
        switch proposal.action { case .split: return "拆分本句"; case .merge: return "合并相邻两句"; case .retime: return "调整来源区间" }
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(title).font(.title2.bold())
            Text("句段 #\(proposal.row.id) · \(String(format: "%.3f–%.3f 秒", proposal.row.start, proposal.row.end))")
                .font(.caption).foregroundStyle(.secondary)
            Text(proposal.row.text).textSelection(.enabled)
            switch proposal.action {
            case .split:
                Stepper("在第 \(splitIndex) 个字符后拆分", value: $splitIndex, in: 1...max(1, proposal.row.text.count - 1))
                TextField("拆分时间（秒）", text: $splitTime).textFieldStyle(.roundedBorder)
                GroupBox("两句预览") {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(SourceStructurePolicy.trim(String(proposal.row.text.prefix(splitIndex)))).textSelection(.enabled)
                        Divider()
                        Text(SourceStructurePolicy.trim(String(proposal.row.text.dropFirst(splitIndex)))).textSelection(.enabled)
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                Text("拆分时间是手工边界，请核对原声；不会据此生成词级定位。")
                    .font(.caption).foregroundStyle(.secondary)
            case .merge:
                if let next = proposal.next {
                    Text("下一句 #\(next.id)：\(next.text)").textSelection(.enabled)
                    GroupBox("合并后原文") {
                        Text(SourceStructurePolicy.trim(proposal.row.text, leading: false) + " " + SourceStructurePolicy.trim(next.text, trailing: false))
                            .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            case .retime:
                TextField("开始时间（秒）", text: $start).textFieldStyle(.roundedBorder)
                TextField("结束时间（秒）", text: $end).textFieldStyle(.roundedBorder)
                Text("新区间不得越过来源范围、原音频窗口或相邻句。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Text("应用只修改本地草稿，保存后才生效；取消不改变当前草稿。")
                .font(.caption).foregroundStyle(.secondary)
            if let error { Text(error).font(.caption).foregroundStyle(.orange) }
            HStack {
                Button("取消", role: .cancel) { dismiss() }
                Spacer()
                Button("应用到草稿") { commit() }.buttonStyle(.borderedProminent)
            }
        }.padding(24).frame(minWidth: 500, idealWidth: 620)
    }
    private func commit() {
        let operation: SourceStructureOperation
        switch proposal.action {
        case .split:
            guard let value = Double(splitTime) else { error = "请输入有效的秒数。"; return }
            operation = .split(id: proposal.row.id, splitAt: proposal.row.text.prefix(splitIndex).unicodeScalars.count, at: value)
        case .merge:
            guard let next = proposal.next else { error = "下一句已变化，请重新打开预览。"; return }
            operation = .merge(ids: [proposal.row.id, next.id])
        case .retime:
            guard let first = Double(start), let last = Double(end) else { error = "请输入有效的秒数。"; return }
            operation = .retime(id: proposal.row.id, start: first, end: last)
        }
        if let reason = apply(operation) { error = reason }
        else { dismiss() }
    }
}
