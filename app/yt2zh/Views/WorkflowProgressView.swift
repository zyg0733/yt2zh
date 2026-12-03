import SwiftUI

/// A compact route through the existing workflow. This view observes state;
/// it neither sends requests nor authorizes a retry or checkpoint confirmation.
struct WorkflowProgressView: View {
    @ObservedObject var job: JobViewModel

    private var groups: [StageGroup] { job.workflowGroups }
    private func title(_ group: StageGroup) -> String {
        if group == .transcribe { return job.stageTitle(.transcribe) }
        if group == .mux { return job.stageTitle(.mux) }
        return group.rawValue
    }
    private var focus: StageGroup? {
        if job.status.state == .awaitingReview { return job.isAwaitingSourceReview ? .transcribe : .translate }
        if let failed = groups.first(where: { job.groupStatus($0) == .failed }) { return failed }
        if let current = job.status.currentStage,
           let group = groups.first(where: { $0.stages.contains(current) }) { return group }
        return groups.first(where: { job.groupStatus($0) == .running })
            ?? groups.first(where: { job.groupStatus($0) == .pending }) ?? groups.last
    }
    private var needsAttention: Bool {
        [.awaitingReview, .failed, .paused, .unknown].contains(job.status.state) || job.status.runtimeWait != nil
    }
    private var focusColor: Color {
        if needsAttention { return .orange }
        if job.status.state == .done { return .green }
        return .accentColor
    }
    private var isLive: Bool {
        job.status.state == .running && job.status.runtimeWait == nil && job.isStreamConnected
    }
    private func percent(_ group: StageGroup) -> Int? {
        TaskPresentationPolicy.progressPercent(stageStatus: job.groupStatus(group).rawValue,
            fraction: job.groupFraction(group), indeterminate: job.groupIsIndeterminate(group))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("处理进度", systemImage: "point.3.connected.trianglepath.dotted")
                    .font(.subheadline.weight(.semibold))
                Spacer()
                Text("已完成 \(job.completedGroupCount)/\(groups.count) 个阶段")
                    .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
            }
            if job.status.state == .done {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 14) {
                        ForEach(groups) { compactStep($0) }
                    }.fixedSize(horizontal: true, vertical: false)
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 76), alignment: .leading)], alignment: .leading) {
                        ForEach(groups) { compactStep($0) }
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("job.workflowCurrent")
            } else {
                ViewThatFits(in: .horizontal) {
                    HStack(alignment: .top, spacing: 0) {
                        ForEach(Array(groups.enumerated()), id: \.element.id) { index, group in
                            step(group, index: index).frame(minWidth: 78, maxWidth: .infinity)
                            if index < groups.count - 1 {
                                Rectangle().fill(Color(nsColor: .separatorColor)).frame(width: 16, height: 1).padding(.top, 16)
                            }
                        }
                    }
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 86))], alignment: .center, spacing: 10) {
                        ForEach(Array(groups.enumerated()), id: \.element.id) { index, group in step(group, index: index) }
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityLabel("处理阶段")
                if let focus { focusPanel(focus) }
            }
        }
        .padding(12)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 10))
        .overlay { RoundedRectangle(cornerRadius: 10).strokeBorder(Color(nsColor: .separatorColor).opacity(0.45)) }
        .accessibilityIdentifier("job.workflowProgress")
    }

    private func compactStep(_ group: StageGroup) -> some View {
        let status = job.groupStatus(group)
        let symbol: String
        switch status {
        case .done: symbol = "checkmark.circle.fill"
        case .skipped: symbol = "forward.circle"
        case .failed: symbol = "exclamationmark.circle"
        case .running: symbol = "circle.dotted"
        case .pending: symbol = "circle"
        }
        return HStack(spacing: 4) {
            Image(systemName: symbol).foregroundStyle(nodeColor(status))
            Text(title(group))
        }
        .font(.caption)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(title(group))，\(stepLabel(group))")
        .accessibilityIdentifier("job.workflow.\(group.stages.last?.rawValue ?? group.rawValue)")
    }

    private func step(_ group: StageGroup, index: Int) -> some View {
        let status = job.groupStatus(group)
        let selected = group == focus && status == .running && isLive
        return VStack(spacing: 5) {
            ZStack {
                Circle().fill(nodeColor(status).opacity(selected ? 1 : 0.10)).frame(width: 32, height: 32)
                Group {
                    switch status {
                    case .done: Image(systemName: "checkmark").font(.system(size: 13, weight: .semibold))
                    case .failed: Image(systemName: "exclamationmark").font(.system(size: 14, weight: .semibold))
                    case .skipped: Image(systemName: "forward.fill").font(.system(size: 11))
                    case .running: Image(systemName: group.systemImage).font(.system(size: 14))
                    case .pending: Text("\(index + 1)").font(.caption.monospacedDigit())
                    }
                }.foregroundStyle(selected ? Color.white : nodeColor(status))
            }
            Text(title(group)).font(.caption.weight(group == focus ? .semibold : .regular))
                .foregroundStyle(status == .pending ? .secondary : .primary)
                .multilineTextAlignment(.center)
            Text(stepLabel(group)).font(.caption2.monospacedDigit()).foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(title(group))，\(stepLabel(group))")
        .accessibilityIdentifier("job.workflow.\(group.stages.last?.rawValue ?? group.rawValue)")
    }

    private func nodeColor(_ status: StageStatus) -> Color {
        switch status {
        case .done: return .green
        case .failed: return .orange
        case .running: return .accentColor
        case .pending, .skipped: return .secondary
        }
    }
    private func stepLabel(_ group: StageGroup) -> String {
        switch job.groupStatus(group) {
        case .done: return "完成"
        case .pending: return "等待"
        case .failed: return "未完成"
        case .skipped: return "已跳过"
        case .running:
            if job.status.runtimeWait != nil { return "等待资源" }
            switch job.status.state {
            case .canceled: return "已停止"
            case .paused: return "已暂停"
            case .awaitingReview: return "等待确认"
            case .failed: return "未完成"
            case .unknown: return "待核对"
            case .queued: return "等待"
            case .done: return "待核对"
            case .running: break
            }
            guard isLive else { return "等待连接" }
            if let percent = percent(group) { return group == .download ? "当前轨道 \(percent)%" : "\(percent)%" }
            return "处理中"
        }
    }

    private func focusPanel(_ group: StageGroup) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(focusLabel).font(.caption).foregroundStyle(focusColor)
                    Text(focusTitle(group)).font(.title3.weight(.semibold))
                }
                Spacer(minLength: 8)
                if isLive, let percent = percent(group) {
                    VStack(alignment: .trailing, spacing: 0) {
                        Text("\(percent)%").font(.title2.weight(.semibold).monospacedDigit())
                        Text(group == .download ? "当前轨道" : "当前阶段").font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }
            if isLive, let fraction = TaskPresentationPolicy.progressValue(stageStatus: job.groupStatus(group).rawValue,
                fraction: job.groupFraction(group), indeterminate: job.groupIsIndeterminate(group)) {
                ProgressView(value: fraction).progressViewStyle(.linear).tint(focusColor)
                    .accessibilityIdentifier("job.phaseProgress")
                    .accessibilityLabel(group == .download ? "当前下载轨道进度" : "\(title(group))阶段进度")
                    .accessibilityValue("\(percent(group) ?? 0)%")
            }
            Text(focusDetail(group)).font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if isLive && job.groupIsIndeterminate(group) {
                HStack(spacing: 7) {
                    ProgressView().controlSize(.small)
                    Text("正在处理，完成量尚未确定").font(.caption).foregroundStyle(.secondary)
                }
            }
            if let next = nextAction {
                Label(next, systemImage: "arrow.right").font(.caption).foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(16)
        .background(focusColor.opacity(0.07), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityIdentifier("job.workflowCurrent")
    }

    private var focusLabel: String {
        if job.status.state == .awaitingReview { return "需要你的确认" }
        if job.status.runtimeWait != nil { return "等待资源" }
        switch job.status.state {
        case .done: return "流程完成"
        case .failed, .unknown: return "需要处理"
        case .paused: return "已暂停"
        case .canceled: return "已取消"
        case .queued: return "排队中"
        case .running: return job.isStreamConnected ? "当前步骤" : "连接恢复中"
        case .awaitingReview: return "需要你的确认"
        }
    }
    private func focusTitle(_ group: StageGroup) -> String {
        if job.status.runtimeWait != nil { return "等待资源可用后继续" }
        switch job.status.state {
        case .awaitingReview: return job.isAwaitingSourceReview ? "等待确认原文" : "等待校对译文"
        case .done: return "处理流程已完成"
        case .failed: return hasUnknownResult ? "请求结果待核对" : "\(title(group))未完成"
        case .canceled: return "处理已取消"
        case .paused: return "处理已暂停"
        case .unknown: return "任务状态待核对"
        case .queued: return "等待开始处理"
        case .running:
            if !job.isStreamConnected { return "正在重新连接任务" }
            if let current = job.status.currentStage, group.stages.contains(current) { return "正在\(job.stageTitle(current))" }
            return "正在\(title(group))"
        }
    }
    private var hasUnknownResult: Bool {
        ["REQUEST_REPLAY_BLOCKED", "REQUEST_RESULT_UNKNOWN"].contains(job.status.error?.code ?? "")
    }
    private func focusDetail(_ group: StageGroup) -> String {
        if let wait = job.status.runtimeWait { return wait.reason }
        switch job.status.state {
        case .awaitingReview:
            return job.isAwaitingSourceReview ? "原文已就绪；请回听校订、核对术语，确认后再开始翻译。"
                : (job.subtitleOnly ? "译文已就绪；请校对并保存，再确认生成字幕。" : "译文已就绪；请校对并保存，再确认开始配音。")
        case .done: return "请检查字幕与成品；流程完成并不代替实际效果核对。"
        case .failed: return hasUnknownResult ? "上一次请求的结果尚未确认。先核对结果，再决定是否重新执行。" : "已保留任务和已有结果，请查看原因及下方可用的继续方式。"
        case .canceled, .paused: return "请在下方核对任务状态和可用操作。"
        case .unknown: return "恢复连接后核对任务状态，不会自动重复执行请求。"
        case .queued: return "任务尚未开始执行。"
        case .running:
            if !job.isStreamConnected { return "当前显示最近收到的阶段状态，连接恢复后更新进度。" }
            if let detail = job.groupProgressText(group), !detail.isEmpty { return detail }
            return "正在处理当前阶段。"
        }
    }
    private var nextAction: String? {
        if job.status.state == .awaitingReview {
            return job.isAwaitingSourceReview ? "在下方打开原文校订，并明确确认继续" : "在下方打开译文校对，并明确确认继续"
        }
        if job.status.state == .failed { return hasUnknownResult ? "查看诊断后，再决定是否重新执行" : "在下方查看错误与继续方式" }
        return nil
    }
}
