import SwiftUI
import AppKit
import UniformTypeIdentifiers

/// R7-03: media-aware review workspace. Save, draft, and regenerate are distinct.
@MainActor
struct TranslationEditorView: View {
    @ObservedObject var job: JobViewModel
    @StateObject private var model: ReviewWorkspaceModel
    @EnvironmentObject private var store: JobStore
    private var player: ReviewPlayerModel { model.mediaPlayer }
    @Environment(\.dismiss) private var dismiss
    @State private var showClose = false
    @State private var selectedID: Int?
    @State private var rowFilter = ReviewRowFilter.all
    @State private var qualityQueue: OutputQualityReviewQueue?
    @State private var qualityIndex = 0
    @State private var qualityConnectionChanged = false
    @State private var exportError: String?
    @State private var auditionNotice: String?
    @State private var auditionInProgress = false
    @State private var auditionRequest = ReviewPlaybackState()
    @State private var mediaConnectionID: UUID?
    @FocusState private var searchFocused: Bool
    @FocusState private var editingSegment: Int?

    init(job: JobViewModel, qualityQueue: OutputQualityReviewQueue? = nil) {
        self.job = job
        _qualityQueue = State(initialValue: qualityQueue)
        _model = StateObject(wrappedValue: ReviewWorkspaceModel(job: job))
    }
    private func closeWorkspace() async {
        await model.deactivate()
        dismiss()
    }

    var body: some View {
        VStack(spacing:0) {
            header
            Divider()
            if model.state.document?.sourceIsCurrent == false {
                Label("原文已修订。请在“修订原文”中重新翻译，再使用新的译文。", systemImage: "exclamationmark.triangle")
                    .font(.callout).foregroundStyle(.orange).padding(12).frame(maxWidth: .infinity, alignment: .leading)
            }
            if model.isLoading && model.state.document == nil {
                ProgressView("载入修订与本地草稿…").frame(maxWidth:.infinity,maxHeight:.infinity)
            } else if model.state.document == nil {
                ContentUnavailableView {
                    Label("校对暂不可用",systemImage:"exclamationmark.triangle")
                } description: { Text(model.loadError ?? "请等待翻译完成且任务停止后打开。") }
                actions: { Button("重试") { Task { await model.reload() } } }
            } else {
                HSplitView {
                    mediaPanel.frame(minWidth: 280, idealWidth: 380, maxWidth: 640)
                    textPanel.frame(minWidth:440,maxWidth:.infinity)
                }
            }
            Divider()
            footer
        }
        .frame(minWidth:900,idealWidth:1120,maxWidth:1600,minHeight:560,idealHeight:740,maxHeight:1100)
        .focusedSceneValue(\.reviewActions, ReviewActions(
            canSave: model.state.canSave && !model.fileActionInProgress && !auditionInProgress,
            canPlay: player.ownsPlayback && player.player.currentItem != nil && !auditionUnavailable
                && mediaConnectionID != nil && mediaConnectionID == store.connectionIdentity,
            save: { guard model.state.canSave && !model.fileActionInProgress && !auditionInProgress else { return }; Task { _ = await model.save() } },
            search: { searchFocused = true },
            togglePlayback: {
                guard !auditionUnavailable, mediaConnectionID != nil,
                      mediaConnectionID == store.connectionIdentity else { return }
                player.togglePlayback()
            }))
        .task {
            await model.activate()
            await openMedia()
            if !Task.isCancelled, editingSegment == nil { locateQualityCue() }
        }
        .interactiveDismissDisabled(model.isWorking || auditionInProgress || model.state.isDirty || model.draftError != nil)
        .onDisappear { [model] in Task { await model.deactivate() } }
        .onChange(of: editingSegment) { _, value in
            player.setEditing(value != nil)
            if value != nil { auditionRequest.stop() }
        }
        .onChange(of: model.search) { _, query in
            auditionRequest.stop()
            if !query.isEmpty { qualityQueue = nil }
        }
        .onChange(of: rowFilter) { _, _ in auditionRequest.stop() }
        .onChange(of: store.connectionIdentity) { _, _ in
            qualityConnectionChanged = true
            mediaConnectionID = nil
            auditionRequest.stop()
            auditionNotice = "服务连接已变化，请重新打开媒体后试听。"
            Task { _ = await player.stopAndRelease() }
        }
        .alert("关闭校对工作区？",isPresented:$showClose) {
            Button("保留本地草稿并关闭") { Task { if await model.persistNow() { await closeWorkspace() } } }.accessibilityIdentifier("review.keepDraft")
            Button("放弃草稿并关闭",role:.destructive) { Task { if await model.discardAndClose() { await closeWorkspace() } } }
            Button("继续编辑",role:.cancel) {}
        } message: { Text("保留草稿不会提交译文，也不会生成新音频；下次打开可恢复。") }
        .alert("草稿导出失败",isPresented:Binding(get:{exportError != nil},set:{if !$0 {exportError=nil}})) {
            Button("好") { exportError=nil }
        } message: { Text(exportError ?? "") }
    }
    private var header: some View {
        HStack {
            WorkspaceHeading(title: "校对译文", symbol: "character.bubble",
                             detail: model.state.document.map { "修订 \($0.revisionNumber) · \($0.revision.prefix(8))" })
            Spacer()
            TextField("搜索原文、译文、发声或 #编号",text:$model.search).textFieldStyle(.roundedBorder).frame(width:260)
                .focused($searchFocused)
                .accessibilityLabel("搜索原文、译文草稿、已保存译文或当前实际发声文本；用井号加编号定位句段")
                .accessibilityIdentifier("review.search")
        }.padding(12)
    }
    private var useDubbing: Bool { player.session.policy.audioTrack == .dubbed && player.ownsPlayback }
    private var playbackTitle: String { useDubbing ? "已保存译文的配音" : "原始媒体" }
    private func openMedia() async {
        guard !model.fileActionInProgress, !job.hasNoMedia, model.state.document != nil, let client = store.client else { return }
        let connection = store.connectionIdentity
        let revision = model.state.document?.revision
        let opened = await player.open(client: client, jobID: job.id, expectedRevision: revision)
        if store.connectionIdentity != connection || model.state.document?.revision != revision || Task.isCancelled {
            mediaConnectionID = nil; _ = await player.stopAndRelease()
        } else { mediaConnectionID = opened ? connection : nil }
    }
    private var auditionUnavailable: Bool {
        model.fileActionInProgress || auditionInProgress || model.state.needsRefresh
            || !model.state.conflicts.isEmpty || model.state.incompatibleDraft != nil
    }
    private func audition(_ segment: ReviewSegment, track: PlaybackAudioTrack) async {
        guard !auditionUnavailable else { auditionNotice = "请先完成当前操作、处理冲突或重新载入。"; return }
        let revision = model.state.document?.revision
        let connection = store.connectionIdentity
        guard revision != nil, connection != nil else { auditionNotice = "请先载入校对与服务连接。"; return }
        let request = auditionRequest.begin(range: nil)
        auditionInProgress = true
        auditionNotice = "正在准备第\(segment.id)句\(track == .original ? "原声" : "配音")…"
        defer { auditionInProgress = false; _ = auditionRequest.finish(request) }
        if !player.ownsPlayback || player.manifest?.revision != revision || mediaConnectionID != connection {
            await openMedia()
        }
        guard !Task.isCancelled, revision == model.state.document?.revision,
              connection == store.connectionIdentity else {
            auditionNotice = "试听期间修订或服务连接已变化，请重新载入。"; return
        }
        guard mediaConnectionID == connection else {
            auditionNotice = player.error ?? "媒体尚未就绪，请重新打开后再试听。"; return
        }
        guard auditionRequest.accepts(request) else {
            auditionNotice = "试听准备期间编辑位置已改变；媒体已就绪，可重新选择试听。"; return
        }
        let blocked = model.fileActionInProgress || model.state.needsRefresh || !model.state.conflicts.isEmpty || model.state.incompatibleDraft != nil
        if let error = player.audition(segmentID: segment.id, track: track, document: model.state.document,
                                       workspaceUnavailable: blocked) {
            auditionNotice = error; return
        }
        selectedID = segment.id
        auditionNotice = track == .original ? "第\(segment.id)句原声：播放来源字幕区间，到区间末停止；估算时间可能包含相邻语音。"
            : "第\(segment.id)句配音：播放已保存修订的完整片段；草稿尚未用于此次配音。"
    }
    private var mediaPanel: some View {
        ScrollView {
        VStack(alignment:.leading,spacing:12) {
            if !job.hasNoMedia {
                ReviewMediaPane(model: player, title: playbackTitle)
                HStack {
                    if !player.ownsPlayback || player.player.currentItem == nil || mediaConnectionID != store.connectionIdentity || player.error != nil {
                        Button("打开媒体") { Task { await openMedia() } }
                            .disabled(model.fileActionInProgress || auditionInProgress || player.session.isLoading)
                            .accessibilityIdentifier("review.openMedia")
                    }
                    Button("跟随当前句") { player.resumeFollowing() }.disabled(!player.ownsPlayback)
                        .accessibilityIdentifier("review.follow")
                }
                if let auditionNotice {
                    Text(auditionNotice).font(.caption).foregroundStyle(.secondary)
                        .accessibilityIdentifier("review.auditionNotice")
                }
            }
            GroupBox("译文与结果") {
                VStack(alignment:.leading,spacing:8) {
                    Text(model.state.document?.result.label ?? "尚无结果状态").font(.callout)
                    Text(model.draftStatus).font(.caption).foregroundStyle(.secondary)
                    Text(model.state.document?.contextCoverage?.notice ?? "摘要输入覆盖范围未记录，不能据此视为全文。")
                        .font(.caption).foregroundStyle(.secondary)
                        .accessibilityIdentifier("review.contextCoverage")
                    DisclosureGroup("校对与生成说明") {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("文字核对会标记已保存译文中的数字、否定表达和固定译法疑点。")
                            Text(job.subtitleOnly ? "保存译文后，可用当前时间轴重新生成中文与双语字幕。"
                                 : "时长改写可能改变实际配音文本。请对照成品回听，重新生成时会复用有效的句级音频。")
                        }.font(.caption).foregroundStyle(.secondary)
                    }
                    if let previous=model.state.document?.result.previous {
                        Text("已保留上一份可验证结果：修订 \(previous.revisionNumber)。历史文件不作为最新版导出。").font(.caption)
                    }
                }.frame(maxWidth:.infinity,alignment:.leading)
            }
            if let notice=model.notice { Text(notice).font(.caption).foregroundStyle(.secondary) }
            if let error=model.draftError { Text(error).font(.caption).foregroundStyle(.red) }
            if let error=model.loadError { Text(error).font(.caption).foregroundStyle(.red) }
            if let error=model.state.error { Text(error).font(.caption).foregroundStyle(.orange) }
            Button("重新载入并合并草稿") { Task { _ = await player.stopAndRelease(); await model.reload(); await openMedia() } }
                .disabled(model.isWorking || auditionInProgress).accessibilityIdentifier("review.reloadMerge")
            Button("导出未提交草稿文本…") { exportDraft() }.disabled(!model.state.isDirty || model.isWorking)
        }.padding(12)
        }
    }
    private func problems(_ segment: ReviewSegment, saved: ReviewSegment?, evidence: ReviewSegment?) -> [ReviewProblem] {
        ReviewProblemPolicy.problems(draft: segment, saved: saved,
            evidence: evidence, hasConflict: model.state.conflicts.contains(segment.id),
            sourceIsCurrent: model.state.document?.sourceIsCurrent == true)
    }
    private func needsAttention(_ segment: ReviewSegment, saved: ReviewSegment?, evidence: ReviewSegment?) -> Bool {
        !problems(segment, saved: saved, evidence: evidence).isEmpty
    }
    private var problemIDs: [Int] {
        let saved = Dictionary(uniqueKeysWithValues: (model.state.document?.segments ?? []).map { ($0.id, $0) })
        let current = model.state.document?.canExportLatest == true
        return model.state.segments.filter { segment in
            let evidence = current ? saved[segment.id].flatMap { $0.hasSupportedEvidence ? $0 : nil } : nil
            return needsAttention(segment, saved: saved[segment.id], evidence: evidence)
        }.map(\.id)
    }
    private var currentQualityQueue: OutputQualityReviewQueue? {
        guard !qualityConnectionChanged, !model.state.needsRefresh, model.loadError == nil,
              let qualityQueue, qualityQueue.matches(document: model.state.document, report: job.outputQuality)
        else { return nil }
        return qualityQueue
    }
    private func locateQualityCue() {
        guard let queue = currentQualityQueue, queue.rows.indices.contains(qualityIndex) else { return }
        let id = queue.rows[qualityIndex].id
        selectedID = id
        guard !job.hasNoMedia, player.ownsPlayback, mediaConnectionID != nil,
              mediaConnectionID == store.connectionIdentity else { return }
        auditionRequest.stop()
        player.pauseFollowing()
        auditionNotice = player.audition(segmentID: id, track: player.session.policy.audioTrack,
            document: model.state.document, workspaceUnavailable: auditionUnavailable, play: false)
        if auditionNotice != nil { player.stop() }
    }
    private func changeQualityCue(by delta: Int) {
        guard let queue = currentQualityQueue, queue.rows.indices.contains(qualityIndex + delta) else { return }
        editingSegment = nil
        qualityIndex += delta
        locateQualityCue()
    }
    @ViewBuilder private func qualityNavigation(_ queue: OutputQualityReviewQueue) -> some View {
        let row = queue.rows[qualityIndex]
        HStack {
            Label(queue.isPartial ? "已返回的检查记录" : "输出检查", systemImage: "checklist").font(.headline)
            Spacer()
            Text("\(qualityIndex + 1) / \(queue.rows.count)").monospacedDigit()
            Button { changeQualityCue(by: -1) } label: { Image(systemName: "chevron.up") }
                .accessibilityLabel("上一条检查句段").disabled(qualityIndex == 0)
                .accessibilityIdentifier("review.qualityPrevious")
            Button { changeQualityCue(by: 1) } label: { Image(systemName: "chevron.down") }
                .accessibilityLabel("下一条检查句段").disabled(qualityIndex + 1 == queue.rows.count)
                .accessibilityIdentifier("review.qualityNext")
        }.disabled(model.isWorking || auditionInProgress)
        VStack(alignment: .leading, spacing: 4) {
            ForEach(row.issues, id: \.code) { issue in
                Label(issue.title, systemImage: issue.severity == "blocker" ? "exclamationmark.octagon" : "exclamationmark.circle")
                    .font(.callout)
            }
        }.accessibilityElement(children: .combine).accessibilityIdentifier("review.qualityCue.\(row.id)")
    }
    private func navigateProblem(backwards: Bool) {
        guard let id = ReviewProblemPolicy.nextProblem(ids: problemIDs, after: selectedID ?? player.activeID,
                                                       backwards: backwards, order: model.state.segments.map(\.id)) else { return }
        editingSegment = nil; model.search = ""; rowFilter = .attention; selectedID = id
        player.pauseFollowing()
    }
    private var visibleSegments: [ReviewSegment] {
        if let queue = currentQualityQueue {
            let id = queue.rows[qualityIndex].id
            return model.state.segments.first(where: { $0.id == id }).map { [$0] } ?? []
        }
        let saved = Dictionary(uniqueKeysWithValues: (model.state.document?.segments ?? []).map { ($0.id, $0) })
        let validEvidence = model.state.document?.canExportLatest == true
            ? (model.state.document?.segments ?? []).filter(\.hasSupportedEvidence) : []
        let evidence = Dictionary(uniqueKeysWithValues: validEvidence.map { ($0.id, $0) })
        return model.state.segments.filter { seg in
            // Keep the focused editor mounted while a change removes it from
            // the current filter. Never move focus or follow-scroll mid-input.
            return editingSegment == seg.id || (
                ReviewRowPresentation.matchesSearch(model.search, id: seg.id, source: seg.text, translated: seg.textZH,
                    savedTranslated: saved[seg.id]?.textZH, spokenTranslated: evidence[seg.id]?.renderedTextZH)
                && ReviewRowPresentation.matches(filter: rowFilter, isEdited: saved[seg.id]?.textZH != seg.textZH,
                    needsAttention: needsAttention(seg, saved: saved[seg.id], evidence: evidence[seg.id])))
        }
    }
    private var textPanel: some View {
        let rows = visibleSegments
        return VStack(spacing:0) {
            VStack(alignment: .leading, spacing: 8) {
                if qualityQueue != nil {
                    if let queue = currentQualityQueue {
                        qualityNavigation(queue)
                    } else {
                        Label("报告已失效。请关闭校对并刷新输出检查。", systemImage: "arrow.clockwise.circle")
                            .foregroundStyle(.secondary)
                    }
                    Button("查看全部句段") { qualityQueue = nil }
                        .buttonStyle(.link).accessibilityIdentifier("review.qualityShowAll")
                } else {
                    let issues = problemIDs
                    HStack { Text("原文（只读） / 中文译文").font(.headline); Spacer(); Text("\(rows.count)/\(model.state.segments.count) 句").foregroundStyle(.secondary) }
                    Picker("句段筛选", selection: $rowFilter) {
                        ForEach(ReviewRowFilter.allCases, id: \.self) { Text($0.title).tag($0) }
                    }.pickerStyle(.segmented).accessibilityIdentifier("review.filter")
                    HStack {
                        Label("需处理 \(issues.count) 句", systemImage: "exclamationmark.bubble")
                            .font(.caption).foregroundStyle(issues.isEmpty ? Color.secondary : Color.orange)
                        Spacer()
                        Button("上一问题句") { navigateProblem(backwards: true) }
                            .accessibilityIdentifier("review.previousProblem")
                        Button("下一问题句") { navigateProblem(backwards: false) }
                            .accessibilityIdentifier("review.nextProblem")
                    }.controlSize(.small).disabled(issues.isEmpty || model.isWorking || auditionInProgress)
                    Text("“需处理”包含配音时间偏紧或可能超时、空译文、草稿冲突和实际发声文字变化。")
                        .font(.caption).foregroundStyle(.secondary)
                    Text(model.singleSegmentGuidance)
                        .font(.caption).foregroundStyle(.secondary)
                        .accessibilityIdentifier("review.singleSegmentGuidance")
                }
            }.padding(12)
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier(qualityQueue == nil ? "review.rowFilters" : "review.qualityQueue")
            if rows.isEmpty {
                ContentUnavailableView("没有匹配的句段", systemImage: "line.3.horizontal.decrease.circle",
                    description: Text("可切换到全部句段，或用 #编号 定位指定句。"))
            }
            else {
                ScrollViewReader { proxy in
                    List {
                        ForEach(rows, id: \.id) { segment in
                            segmentRow(segment).id(segment.id)
                        }
                    }
                    .listStyle(.inset)
                    .onScrollPhaseChange { _, phase in
                        if phase == .interacting || phase == .tracking { player.pauseFollowing() }
                    }
                    .onChange(of: player.activeID) { _, id in
                        guard let id, editingSegment == nil, player.session.policy.shouldFollow,
                              rows.contains(where: { $0.id == id }) else { return }
                        withAnimation { proxy.scrollTo(id, anchor: .center) }
                    }
                    .onChange(of: selectedID) { _, id in
                        guard let id, editingSegment == nil,
                              rows.contains(where: { $0.id == id }) else { return }
                        withAnimation { proxy.scrollTo(id, anchor: .center) }
                    }
                }
            }
        }
    }
    private func segmentRow(_ segment: ReviewSegment) -> some View {
        let evidence = model.state.document?.currentEvidence(for: segment.id)
        let saved = model.state.document?.segments.first(where: { $0.id == segment.id })
        let issues = problems(segment, saved: saved, evidence: evidence)
        return VStack(alignment:.leading,spacing:8) {
            HStack {
                Text("#\(segment.id)  \(time(segment.start)) → \(time(segment.end))")
                    .font(.caption.monospaced()).textSelection(.enabled)
                Spacer()
                Text("\(segment.textZH.count) 字").font(.caption)
                    .foregroundStyle(segment.textZH.count > job.maxCharsPerLine ? Color.orange : Color.secondary)
                if !job.subtitleOnly {
                    Button(model.state.dirtySegmentIDs.contains(segment.id) ? "保存此句并重配" : "重配此句") {
                        Task { if await model.regenerateSegment(id: segment.id) { await closeWorkspace() } }
                    }
                    .controlSize(.small)
                    .disabled(model.singleSegmentBlockReason(id: segment.id) != nil || auditionInProgress)
                    .help(model.singleSegmentBlockReason(id: segment.id) ?? "仅重新合成修改或失效的句段。")
                    .accessibilityIdentifier("review.regenerate.\(segment.id)")
                }
            }
            if !job.hasNoMedia { auditionButtons(segment) }
            if !issues.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("本句需处理").font(.caption.weight(.semibold))
                        Spacer()
                        Button("编辑本句") { selectedID = segment.id; editingSegment = segment.id }
                            .controlSize(.small).disabled(model.isWorking || model.state.incompatibleDraft != nil || model.state.document?.sourceIsCurrent == false)
                            .accessibilityIdentifier("review.editProblem.\(segment.id)")
                    }
                    ForEach(issues) { issue in
                        VStack(alignment: .leading, spacing: 2) {
                            Label(issue.title, systemImage: "exclamationmark.triangle").font(.caption.weight(.semibold))
                            Text(issue.detail).font(.caption).foregroundStyle(.secondary)
                            if !issue.sourceEvidence.isEmpty {
                                Text("原文片段：" + issue.sourceEvidence.joined(separator: " · "))
                                    .font(.caption).textSelection(.enabled)
                            }
                            if !issue.targetEvidence.isEmpty {
                                Text("译文片段：" + issue.targetEvidence.joined(separator: " · "))
                                    .font(.caption).textSelection(.enabled)
                            }
                            Text("建议：\(issue.action)").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }.padding(8).frame(maxWidth: .infinity, alignment: .leading)
                    .background(.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: 6))
                    .accessibilityIdentifier("review.problems.\(segment.id)")
            }
            if let notice = ReviewProblemPolicy.textReviewNotice(draft: segment, saved: saved) {
                Text(notice).font(.caption).foregroundStyle(.secondary)
                    .accessibilityIdentifier("review.textReviewNotice.\(segment.id)")
            }
            HStack(alignment:.top,spacing:14) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(model.state.document?.sourceIsCurrent == false ? "旧译文所用原文 · 只读" : "原文 · 只读").font(.caption).foregroundStyle(.secondary)
                    Text(segment.text).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
                        .frame(maxWidth:.infinity,alignment:.leading)
                        .accessibilityLabel("第 \(segment.id) 句原文，只读：\(segment.text)")
                }.frame(maxWidth: .infinity, alignment: .leading)
                VStack(alignment: .leading, spacing: 4) {
                    Text(saved?.textZH == segment.textZH ? "已保存译文" : "译文草稿 · 未提交")
                        .font(.caption).foregroundStyle(.secondary)
                    TextEditor(text:Binding(get:{model.state.segments.first(where:{$0.id==segment.id})?.textZH ?? ""},set:{model.update(id:segment.id,text:$0)}))
                    .font(.body).frame(minHeight:72,maxHeight:180)
                    .focused($editingSegment, equals: segment.id)
                    .disabled(model.isWorking || model.state.incompatibleDraft != nil || model.state.document?.sourceIsCurrent == false)
                    .accessibilityLabel("第 \(segment.id) 句中文译文").accessibilityIdentifier("review.edit.\(segment.id)")
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            if model.state.conflicts.contains(segment.id) {
                VStack(alignment:.leading,spacing:6) {
                    Text("服务端版本：\(model.state.document?.segments.first(where:{$0.id==segment.id})?.textZH ?? "")").font(.caption)
                    HStack {
                        Button("保留我的草稿") { model.resolve(id:segment.id,useServer:false) }
                        Button("使用服务端版本") { model.resolve(id:segment.id,useServer:true) }
                    }.controlSize(.small)
                }.padding(8).background(.orange.opacity(0.1),in:RoundedRectangle(cornerRadius:6))
            }
            if !job.subtitleOnly { durationReviewRow(segment, saved: saved) }
            timingDetails(segment, evidence: evidence)
            if let saved, saved.textZH != segment.textZH {
                Text("已保存译文（现有配音的依据）：\(saved.textZH)")
                    .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
            }
            if let rendered=evidence?.renderedTextZH, let saved, rendered != saved.textZH {
                ReviewTextComparisonView(originalTitle: "已保存译文", revisedTitle: "成品实际发声文本（时长处理后）",
                    originalText: saved.textZH, revisedText: rendered,
                    revisedAccessibilityIdentifier: "review.spokenText.\(segment.id)")
            }
        }.padding(.vertical,8)
            .listRowBackground(player.activeID == segment.id ? Color.accentColor.opacity(0.16) : (selectedID == segment.id ? Color.accentColor.opacity(0.06) : Color.clear))
            .overlay(alignment: .leading) { if player.activeID == segment.id { RoundedRectangle(cornerRadius: 2).fill(Color.accentColor).frame(width: 3).accessibilityElement().accessibilityLabel("正在播放第 \(segment.id) 句").accessibilityIdentifier("review.active.\(segment.id)") } }
    }
    @ViewBuilder private func durationReviewRow(_ segment: ReviewSegment, saved: ReviewSegment?) -> some View {
        if model.state.document?.sourceIsCurrent == false {
            Text("原文已变更，请重新翻译后核对配音时长。").font(.caption).foregroundStyle(.secondary)
        } else if saved?.textZH != segment.textZH || model.state.conflicts.contains(segment.id) {
            Text("草稿时长尚未分析，保存后会重新核对。").font(.caption).foregroundStyle(.secondary)
                .accessibilityIdentifier("review.durationDraft.\(segment.id)")
        } else if let assessment = saved?.durationReview, assessment.isSupported {
            VStack(alignment: .leading, spacing: 4) {
                if !["tight", "over"].contains(assessment.risk) {
                    Text("配音时长 · \(assessment.riskLabel) · \(assessment.timingSummary)").font(.caption.weight(.semibold))
                    Text(assessment.suggestion).font(.caption).foregroundStyle(.secondary)
                }
                if assessment.risk != "unavailable" {
                    Button(model.suggestingID == segment.id ? "正在请求短译…" : "建议短译") {
                        Task { await model.suggestDuration(id: segment.id) }
                    }
                    .controlSize(.small).disabled(!model.canSuggestDuration(id: segment.id) || auditionInProgress)
                    .help("用当前已保存的译文请求一个候选，供你对照和修改。")
                    .accessibilityIdentifier("review.suggestDuration.\(segment.id)")
                }
                if let candidate = model.candidate(for: segment.id) {
                    ReviewTextComparisonView(originalTitle: "已保存译文", revisedTitle: "短译候选",
                        originalText: candidate.originalText, revisedText: candidate.textZH)
                    Text("\(candidate.assessment.riskLabel) · \(candidate.assessment.timingSummary)").font(.caption)
                    if !candidate.issues.isEmpty {
                        Text(candidate.issues.joined(separator: "\n")).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
                    }
                    HStack {
                        Button("采用到草稿") { model.adoptDurationCandidate(id: segment.id) }
                            .accessibilityIdentifier("review.adoptDuration.\(segment.id)")
                        Button("收起候选") { model.dismissDurationCandidate() }
                    }.controlSize(.small)
                }
            }.accessibilityIdentifier("review.durationAssessment.\(segment.id)")
        } else {
            Text("此修订暂无可用的配音时长分析。").font(.caption).foregroundStyle(.secondary)
        }
    }
    private func auditionBlockReason(_ segment: ReviewSegment, track: PlaybackAudioTrack) -> String? {
        guard !auditionUnavailable else { return "请先完成当前操作、处理冲突或重新载入。" }
        guard let document = model.state.document, document.isSupported, store.connectionIdentity != nil else {
            return "请先载入校对与服务连接。"
        }
        if track == .dubbed && !document.canExportLatest { return "尚无对应当前保存修订的有效配音。" }
        if player.ownsPlayback, let manifest = player.manifest, mediaConnectionID == store.connectionIdentity {
            return ReviewAuditionPolicy.availability(segmentID: segment.id, track: track,
                document: document, manifest: manifest).reason
        }
        return nil // The explicit action opens a read-only, leased media session.
    }
    private func auditionButtons(_ segment: ReviewSegment) -> some View {
        let originalReason = auditionBlockReason(segment, track: .original)
        let dubbedReason = auditionBlockReason(segment, track: .dubbed)
        return ViewThatFits(in: .horizontal) {
            HStack(spacing: 12) { auditionControls(segment, originalReason: originalReason, dubbedReason: dubbedReason) }
            VStack(alignment: .leading, spacing: 6) { auditionControls(segment, originalReason: originalReason, dubbedReason: dubbedReason) }
        }.controlSize(.small)
    }
    @ViewBuilder private func auditionControls(_ segment: ReviewSegment, originalReason: String?, dubbedReason: String?) -> some View {
        Button { Task { await audition(segment, track: .original) } } label: { Label("试听原声", systemImage: "play.circle") }
            .disabled(originalReason != nil).help(originalReason ?? "按来源字幕区间试听，到区间末停止；估算时间可能包含相邻语音。")
            .accessibilityLabel("试听第\(segment.id)句原声区间，到区间末停止")
            .accessibilityIdentifier("review.seek.\(segment.id)")
        if !job.subtitleOnly {
            Button { Task { await audition(segment, track: .dubbed) } } label: { Label("试听已保存配音", systemImage: "waveform.circle") }
                .disabled(dubbedReason != nil).help(dubbedReason ?? "播放现有配音的完整片段，到片段末停止；草稿尚未用于此次配音。")
                .accessibilityLabel("试听第\(segment.id)句已保存配音，到句末停止")
                .accessibilityIdentifier("review.auditionDubbed.\(segment.id)")
        }
    }
    @ViewBuilder private func timingDetails(_ segment: ReviewSegment, evidence: ReviewSegment?) -> some View {
        let timing = evidence?.timingEvidence
        let sourceTiming = model.state.document?.sourceTimingEvidence(for: segment.id)
        VStack(alignment: .leading, spacing: 4) {
            Text(sourceTiming?.sourceLabel ?? "来源时间：定位证据未记录")
                .font(.caption).foregroundStyle(.secondary)
            if let timing, timing.isSupported {
                if let capacity = timing.capacitySeconds {
                    Text(String(format: "本来源窗口容量 %.2f 秒（同窗句段共享）", capacity))
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    if let original = timing.windowOriginalDuration {
                        Text(String(format: "同窗原始配音合计 %.2f 秒", original)
                             + String(format: original > capacity ? " · 比容量长 %.2f 秒" : " · 容量余量 %.2f 秒", abs(original - capacity)))
                            .font(.caption.monospacedDigit()).foregroundStyle(original > capacity ? Color.orange : Color.secondary)
                    }
                    if let input = timing.windowAlignmentDuration, let rendered = timing.windowRenderedDuration {
                        Text(String(format: "同窗改写后输入 %.2f 秒 · 最终放置 %.2f 秒", input, rendered))
                            .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    }
                }
                if let original = timing.originalTTSDuration {
                    Text(String(format: "原始合成 %.2f 秒", original)
                         + (timing.alignmentInputDuration.map { String(format: " · 时长处理后输入 %.2f 秒", $0) } ?? "")
                         + (timing.renderedDuration.map { String(format: " · 最终片段 %.2f 秒", $0) } ?? ""))
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                        .accessibilityIdentifier("review.duration.\(segment.id)")
                } else if let rendered = timing.renderedDuration {
                    Text(String(format: "最终配音片段 %.2f 秒；原始合成时长未记录", rendered))
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                        .accessibilityIdentifier("review.duration.\(segment.id)")
                }
                if let tempo = timing.tempo, tempo > 1.0001 {
                    Text(String(format: "不变调变速 %.3f 倍", tempo)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
                Text(timing.subtitleLabel).font(.caption).foregroundStyle(.secondary)
                if let start = timing.subtitleStart, let end = timing.subtitleEnd {
                    Text("字幕显示区间 \(time(start)) → \(time(end))")
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
            } else if let duration = evidence?.ttsDuration {
                Text(String(format: "最终配音片段 %.2f 秒 · 来源字幕区间 %.2f 秒", duration, segment.end - segment.start))
                    .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    .accessibilityIdentifier("review.duration.\(segment.id)")
            }
            if let start = evidence?.renderedStart, let end = evidence?.renderedEnd {
                Text("完整配音位置 \(time(start)) → \(time(end))")
                    .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
            }
            let notices = Array(Set(evidence?.qualityFlags ?? [])).filter { ReviewProblemPolicy.timingNotices.contains($0) }.sorted()
            if !notices.isEmpty {
                DisclosureGroup("时间定位说明") {
                    ForEach(notices, id: \.self) { flag in
                        Text(OutputQualityIssue.labels[flag] ?? flag).font(.caption).foregroundStyle(.secondary)
                    }
                }.font(.caption)
            }
        }.accessibilityElement(children: .contain)
    }
    private var footer: some View {
        HStack {
            if model.isWorking { ProgressView().controlSize(.small) }
            Text(model.state.isDirty ? "有未提交修改" : "与已保存译文一致").font(.caption).foregroundStyle(.secondary)
            if job.status.state == .awaitingReview {
                Text(job.subtitleOnly ? "保存并关闭后，在任务详情确认生成字幕。" : "保存并关闭后，在任务详情确认开始配音。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            Button("关闭") {
                if model.state.isDirty || model.draftError != nil { showClose=true } else { Task { await closeWorkspace() } }
            }.keyboardShortcut(.cancelAction).disabled(model.isWorking || auditionInProgress).accessibilityIdentifier("review.close")
            Button("保存译文") { Task { _ = await model.save() } }
                .disabled(!model.state.canSave || model.fileActionInProgress || auditionInProgress)
                .accessibilityIdentifier("review.save")
            if job.status.state != .awaitingReview && model.state.isDirty {
                Button(job.subtitleOnly ? "保存并生成字幕" : "保存并重新生成") { Task { if await model.regenerate(saveFirst:true) { await closeWorkspace() } } }
                    .disabled(!model.state.canSave || model.fileActionInProgress || auditionInProgress)
                    .accessibilityIdentifier("review.saveRegenerate")
            } else if job.status.state != .awaitingReview {
                Button(job.subtitleOnly ? "从已保存译文生成字幕" : "从已保存译文重新生成") { Task { if await model.regenerate(saveFirst:false) { await closeWorkspace() } } }
                    .disabled(!model.state.canRegenerate || model.fileActionInProgress || auditionInProgress)
                    .accessibilityIdentifier("review.regenerate")
            }
        }.padding(12)
    }
    private func time(_ seconds:Double) -> String {
        let milliseconds = (seconds * 1000).rounded()
        guard seconds.isFinite, seconds >= 0, milliseconds.isFinite,
              milliseconds >= 0, milliseconds < Double(Int64.max) else { return "--:--" }
        let value = Int64(milliseconds)
        if value >= 3_600_000 {
            return String(format: "%02lld:%02lld:%02lld.%03lld", value / 3_600_000,
                          value / 60_000 % 60, value / 1000 % 60, value % 1000)
        }
        return String(format: "%02lld:%02lld.%03lld", value / 60_000, value / 1000 % 60, value % 1000)
    }
    private func exportDraft() {
        let panel=NSSavePanel();panel.nameFieldStringValue="未提交译文-\(job.id).txt"
        panel.allowedContentTypes=[.plainText]
        guard panel.runModal() == .OK,let url=panel.url else { return }
        do { try model.state.textForExport(identity:model.identity).write(to:url,atomically:true,encoding:.utf8) }
        catch { exportError=error.localizedDescription }
    }
}

/// The complete saved and proposed/spoken strings stay selectable. Marks
/// describe the text difference only; they do not rate translation quality.
@MainActor
private struct ReviewTextComparisonView: View {
    let originalTitle: String
    let revisedTitle: String
    let originalText: String
    let revisedText: String
    var revisedAccessibilityIdentifier: String? = nil

    var body: some View {
        let comparison = ReviewTextComparison.compare(original: originalText, revised: revisedText)
        VStack(alignment: .leading, spacing: 6) {
            Text("文字变化 · 删除线为删去，下划线为新增")
                .font(.caption2).foregroundStyle(.secondary)
            line(originalTitle, fullText: originalText, fragments: comparison.original)
            line(revisedTitle, fullText: revisedText, fragments: comparison.revised,
                 identifier: revisedAccessibilityIdentifier)
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 6))
    }

    @ViewBuilder private func line(_ title: String, fullText: String, fragments: [ReviewTextFragment],
                                   identifier: String? = nil) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            let content = markedText(fragments).font(.callout).textSelection(.enabled)
                .accessibilityLabel("\(title)：\(fullText)")
            if let identifier { content.accessibilityIdentifier(identifier) }
            else { content }
        }
    }

    private func markedText(_ fragments: [ReviewTextFragment]) -> Text {
        fragments.reduce(Text("")) { result, fragment in
            let text = Text(fragment.text)
            switch fragment.change {
            case .unchanged: return result + text
            case .removed: return result + text.strikethrough().foregroundColor(.orange)
            case .inserted: return result + text.underline().foregroundColor(.accentColor)
            }
        }
    }
}
