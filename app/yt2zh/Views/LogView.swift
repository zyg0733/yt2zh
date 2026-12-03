//
//  LogView.swift
//  yt2zh
//
//  可折叠结构化日志面板（历史落盘日志 + SSE "log" 事件 + 本地事件），
//  自动滚底、可复制、可导出 .log（v2 §2）。
//

import SwiftUI
import AppKit // NSPasteboard

struct LogView: View {
    @ObservedObject var job: JobViewModel
    @Binding var isExpanded: Bool

    /// Date.FormatStyle 是值类型且 Sendable（Swift 6 严格并发安全），
    /// 取代非 Sendable 的静态 DateFormatter
    private static let timeStyle: Date.FormatStyle = .dateTime
        .hour(.twoDigits(amPM: .omitted))
        .minute(.twoDigits)
        .second(.twoDigits)

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            if isExpanded {
                logList
                    .frame(minHeight: 160, maxHeight: 260)
            }
        }
        .background(.quaternary.opacity(0.4), in: RoundedRectangle(cornerRadius: 8))
        // 打开日志面板时先拉取 job.log 落盘历史日志（幂等，拼接在实时日志之前）
        .task { await job.loadHistoricalLogs() }
    }

    private var header: some View {
        HStack {
            Button {
                withAnimation { isExpanded.toggle() }
            } label: {
                Label("日志（\(job.logs.count)）",
                      systemImage: isExpanded ? "chevron.down" : "chevron.right")
                    .font(.headline)
            }
            .buttonStyle(.borderless)

            Spacer()

            Button {
                copyAll()
            } label: {
                Image(systemName: "doc.on.doc")
            }
            .buttonStyle(.borderless)
            .help("复制全部日志")

            Button {
                exportAll()
            } label: {
                Image(systemName: "square.and.arrow.up")
            }
            .buttonStyle(.borderless)
            .help("导出日志为 .log 文件…")
        }
        .padding(10)
    }

    private var logList: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 2) {
                    ForEach(job.logs) { entry in
                        logLine(entry)
                            .id(entry.id)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.bottom, 8)
            }
            .onChange(of: job.logs.count) { _, _ in
                if let last = job.logs.last {
                    withAnimation(.linear(duration: 0.1)) {
                        proxy.scrollTo(last.id, anchor: .bottom)
                    }
                }
            }
        }
    }

    private func logLine(_ entry: LogEntry) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(entry.timestamp.formatted(Self.timeStyle))
                .foregroundStyle(.tertiary)
            Text(levelTag(entry.level))
                .foregroundStyle(levelColor(entry.level))
                .frame(width: 44, alignment: .leading)
            Text(entry.message)
                .foregroundStyle(.primary)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .font(.caption.monospaced())
    }

    private func levelTag(_ level: LogLevel) -> String {
        switch level {
        case .info: return "INFO"
        case .warn: return "WARN"
        case .error: return "ERROR"
        }
    }

    private func levelColor(_ level: LogLevel) -> Color {
        switch level {
        case .info: return .secondary
        case .warn: return .orange
        case .error: return .red
        }
    }

    private func allLogsText() -> String {
        job.logs.map { entry in
            "[\(entry.timestamp.formatted(Self.timeStyle))] \(levelTag(entry.level)) \(entry.message)"
        }.joined(separator: "\n")
    }

    private func copyAll() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(allLogsText(), forType: .string)
    }

    /// NSSavePanel 导出为 .log（UTF-8 文本；与 JobDetailView 产物导出同一模式）
    private func exportAll() {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "yt2zh-\(job.id).log"
        panel.canCreateDirectories = true
        guard panel.runModal() == .OK, let dest = panel.url else { return }
        do {
            try allLogsText().write(to: dest, atomically: true, encoding: .utf8)
        } catch {
            let alert = NSAlert()
            alert.messageText = "日志导出失败"
            alert.informativeText = error.localizedDescription
            alert.runModal()
        }
    }
}
