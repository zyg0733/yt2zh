import SwiftUI

enum MediaPreviewView {
    static func isSubtitle(_ path: String) -> Bool {
        URL(fileURLWithPath: path).pathExtension.lowercased() == "srt"
    }
}

struct SRTPreviewView: View {
    let url: URL
    @State private var content: String?
    @State private var loadError: String?

    /// 上限 256KB：长字幕也只预览开头，避免主线程卡死
    private static let maxBytes = 256 * 1024

    var body: some View {
        Group {
            if let content {
                ScrollView {
                    Text(content)
                        .font(.system(.body, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding()
                }
            } else if let loadError {
                ContentUnavailableView {
                    Label("无法读取字幕文件", systemImage: "exclamationmark.triangle")
                } description: {
                    Text(loadError)
                }
            } else {
                ProgressView("加载字幕…")
            }
        }
        .frame(minWidth: 480, minHeight: 360)
        .task(id: url) { await load() }
    }

    /// 文件 IO 放后台线程（@Sendable 闭包只捕获 Sendable 的 url），结果回 MainActor 写 @State
    private func load() async {
        let url = url
        let maxBytes = Self.maxBytes
        content = nil; loadError = nil
        let result = await Task.detached(priority: .userInitiated) { () -> Result<String, Error> in
            do {
                let handle = try FileHandle(forReadingFrom: url)
                defer { try? handle.close() }
                let data = try handle.read(upToCount: maxBytes) ?? Data()
                var text = String(data: data, encoding: .utf8)
                    ?? String(decoding: data, as: UTF8.self) // 容错非 UTF-8 片段
                let fileSize = (try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? Int) ?? data.count
                if fileSize > maxBytes {
                    text += "\n\n…（文件过大，仅显示前 256KB，完整内容请在 Finder 中打开）"
                }
                return .success(text)
            } catch {
                return .failure(error)
            }
        }.value
        guard !Task.isCancelled else { return }
        switch result {
        case .success(let text): content = text
        case .failure(let error): loadError = error.localizedDescription
        }
    }
}
