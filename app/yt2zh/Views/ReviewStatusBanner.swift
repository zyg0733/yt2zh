import SwiftUI
import AppKit

@MainActor
struct ReviewStatusBanner: View {
    @ObservedObject var job: JobViewModel
    @EnvironmentObject private var store: JobStore

    private struct RefreshRequest: Equatable {
        let jobID: String
        let state: String
        let connection: UUID
    }
    private var refreshRequest: RefreshRequest? {
        guard job.fileOperation == nil, !job.isActionInProgress, job.status.state.isIdle,
              !job.isAwaitingSourceReview, let connection = store.connectionIdentity else { return nil }
        return RefreshRequest(jobID: job.id, state: job.status.state.rawValue, connection: connection)
    }
    var body: some View {
        Group {
            if !job.isAwaitingSourceReview && job.status.state.isIdle && job.status.stageStatus(.translate) == .done {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(alignment: .firstTextBaseline) {
                        if let doc = job.reviewDocument {
                            Label(doc.sourceIsCurrent ? doc.result.label : "原文已修订，需重新翻译并生成成品",
                                  systemImage: doc.canExportLatest ? "checkmark.seal" : "exclamationmark.circle")
                                .foregroundStyle(doc.canExportLatest ? Color.primary : Color.orange)
                                .accessibilityIdentifier("review.result.\(doc.result.state)")
                        } else {
                            Label("修订状态尚未读取，最新版导出暂不可用", systemImage: "info.circle")
                        }
                        Spacer(minLength: 4)
                        Button { Task { await job.refreshReview() } } label: { Image(systemName: "arrow.clockwise") }
                            .buttonStyle(.borderless)
                            .help("刷新修订状态")
                            .accessibilityLabel("刷新修订状态")
                            .disabled(job.fileOperation != nil)
                    }.font(.callout.weight(.medium))
                    if let doc = job.reviewDocument {
                        Text("已保存译文 · 修订 \(doc.revisionNumber) · \(doc.revision.prefix(8))")
                            .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                        if !doc.canExportLatest {
                            Text("可预览已有结果，重新生成并通过检查后可导出最新版。")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        if let previous = doc.result.previous {
                            Button("在 Finder 查看历史备份 · 修订 \(previous.revisionNumber)") {
                                let urls = previous.outputs.values.compactMap {
                                    ReviewMediaLocation.url(jobDirectory: job.status.jobDir, relative: $0)
                                }
                                NSWorkspace.shared.activateFileViewerSelecting(urls)
                            }
                            .buttonStyle(.link).font(.caption)
                            .help("修订 \(previous.revisionNumber) · \(previous.revision.prefix(8))")
                        }
                    } else if let error = job.reviewStatusError {
                        Text(error).font(.caption).foregroundStyle(.secondary)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("review.resultStatus")
            }
        }
        .task(id: refreshRequest) {
            if refreshRequest != nil { await job.refreshReview() }
        }
    }
}
