import SwiftUI

struct OutputQualityView: View {
    @EnvironmentObject private var store: JobStore
    @ObservedObject var job: JobViewModel
    @State private var showDetails = false

    var body: some View {
        if job.status.state.isTerminal {
            VStack(alignment: .leading, spacing: 6) {
                HStack(alignment: .firstTextBaseline) {
                    Text("输出检查").font(.subheadline.weight(.semibold))
                    Spacer()
                    Button { Task { await job.refreshReview() } } label: { Image(systemName: "arrow.clockwise") }
                        .buttonStyle(.borderless).help("刷新报告").accessibilityLabel("刷新报告")
                        .disabled(job.fileOperation != nil).accessibilityIdentifier("quality.refresh")
                }
                if let report = job.outputQuality {
                    let state = report.displayStatus(revision: job.reviewDocument?.revision)
                    let queue = report.reviewQueue(for: job.reviewDocument)
                    Label(state.title, systemImage: state == .pass ? "checkmark.circle" : "exclamationmark.triangle.fill")
                        .font(.callout.weight(.medium))
                        .foregroundStyle(state == .pass ? Color.primary : state == .blocked ? Color.red : Color.orange)
                    if state == .warning {
                        Text(report.onlyEstimatedTimingWarnings(revision: job.reviewDocument?.revision)
                             ? "提示均为句段时间定位记录。可预览配音与字幕，核对后在导出时确认当前报告。"
                             : "请核对检查记录和成品。导出时的确认仅适用于这份报告。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if let queue {
                        Button {
                            store.perform(.review, job: job, qualityQueue: queue)
                        } label: {
                            Label("逐句核对 · \(queue.rows.count) 句", systemImage: "text.magnifyingglass")
                        }
                        .disabled(!store.desktopContext(for: job).permits(.review))
                        .accessibilityIdentifier("quality.reviewSegments")
                    }
                    DisclosureGroup(isExpanded: $showDetails) {
                        if showDetails { details(report, queue: queue) }
                    } label: {
                        Text(report.issueCount == 0 ? "查看检查详情" : "查看检查详情 · \(report.issueCount) 条记录")
                            .font(.caption)
                    }
                } else {
                    Label("报告尚未载入，最新版暂不可导出。", systemImage: "questionmark.circle")
                        .font(.callout).foregroundStyle(.secondary)
                }
                if let error = job.qualityError {
                    Text("输出检查报告读取失败：\(error)").font(.caption).foregroundStyle(.orange)
                }
            }
            .padding(12)
            .background(.quaternary.opacity(0.35), in: RoundedRectangle(cornerRadius: 10))
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("quality.report")
        }
    }

    private func details(_ report: OutputQualityReport, queue: OutputQualityReviewQueue?) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            if let requested = report.media.requestedFormat, let actual = report.media.actualFormat {
                Text("所选格式 \(requested.uppercased()) · 实际格式 \(actual.uppercased())")
            }
            if let mode = report.media.subtitleMode, let label = ["soft": "内嵌中文字幕，可切换", "burned": "中文字幕已烧录至画面"][mode] {
                Text(label)
            }
            if let count = report.summary.segments {
                if job.subtitleOnly {
                    Text("\(report.summary.subtitleCues ?? count) 条字幕")
                } else {
                    Text(["\(count) 个句段", report.summary.silenceFallbacks.map { "\($0) 句静音占位" },
                          report.summary.truncatedSegments.map { "\($0) 句截断" }].compactMap { $0 }.joined(separator: " · "))
                }
            }
            if !report.issues.isEmpty {
                Divider()
                Text("已返回记录涉及 \(report.affectedSegmentCount) 个句段；同一提示可能按句段多次记录。")
                ForEach(report.groupedIssues) { group in
                    VStack(alignment: .leading, spacing: 2) {
                        Text(group.title).font(.callout.weight(.medium)).foregroundStyle(.primary)
                        Text("\(group.recordCount) 条记录" + (group.segmentIDs.isEmpty ? "" : " · \(group.segmentIDs.count) 个句段"))
                        if !group.segmentIDs.isEmpty {
                            if let subset = queue?.filtered(to: group.code) {
                                Button("核对这类提示 · \(subset.rows.count) 句") {
                                    store.perform(.review, job: job, qualityQueue: subset)
                                }
                                .buttonStyle(.link)
                                .disabled(!store.desktopContext(for: job).permits(.review))
                                .accessibilityIdentifier("quality.reviewGroup.\(group.code)")
                            } else {
                                Text("涉及句段 " + group.segmentIDs.prefix(5).map { "#\($0)" }.joined(separator: "、")
                                     + (group.segmentIDs.count > 5 ? "…" : ""))
                            }
                        }
                    }.padding(.vertical, 2)
                }
                if report.issuesTruncated { Text("这里只列出已返回的部分记录。完整报告见任务目录中的 07_quality.json。") }
            }
            Text(job.subtitleOnly ? "检查范围为字幕格式与时间区间，译文可在校对工作区修改。"
                 : "检查范围为文件结构与音频信号。请通过试听核对译义、听感、音色和时间定位。")
        }
        .padding(.top, 5)
        .font(.caption).foregroundStyle(.secondary)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}
