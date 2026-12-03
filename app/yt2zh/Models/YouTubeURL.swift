//
//  YouTubeURL.swift
//  yt2zh
//
//  YouTube 链接识别与规范化（拖拽导入 / Dock 拖入 / 剪贴板预填共用）。
//  支持三种形态：
//    https://www.youtube.com/watch?v=VIDEO_ID   （含 m./music. 子域、带额外参数）
//    https://youtu.be/VIDEO_ID                  （含 ?t= 等额外参数）
//    https://www.youtube.com/shorts/VIDEO_ID
//  统一规范化为 https://www.youtube.com/watch?v=VIDEO_ID。
//

import Foundation

enum YouTubeURL {

    /// 校验并规范化单个 URL 字符串；非 YouTube 链接或形态不合法时返回 nil。
    static func normalize(_ raw: String) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let comps = URLComponents(string: trimmed),
              let scheme = comps.scheme?.lowercased(),
              ["http", "https"].contains(scheme),
              let host = comps.host?.lowercased() else { return nil }

        // youtu.be/<id>
        if host == "youtu.be" {
            let segments = comps.path.split(separator: "/", omittingEmptySubsequences: true)
            if let first = segments.first, isValidVideoID(String(first)) {
                return canonical(String(first))
            }
            return nil
        }

        // *.youtube.com
        let youtubeHosts: Set<String> = [
            "youtube.com", "www.youtube.com", "m.youtube.com",
            "music.youtube.com", "www.youtube-nocookie.com",
        ]
        guard youtubeHosts.contains(host) else { return nil }

        // /watch?v=<id>
        if comps.path == "/watch",
           let v = comps.queryItems?.first(where: { $0.name == "v" })?.value,
           isValidVideoID(v) {
            return canonical(v)
        }
        // /shorts/<id>、/live/<id>、/embed/<id>
        for prefix in ["/shorts/", "/live/", "/embed/"] {
            if comps.path.hasPrefix(prefix) {
                let rest = String(comps.path.dropFirst(prefix.count))
                let id = rest.split(separator: "/", omittingEmptySubsequences: true).first.map(String.init) ?? ""
                if isValidVideoID(id) { return canonical(id) }
            }
        }
        return nil
    }

    /// 从一段任意文本（如拖入的富文本/纯文本）中提取第一个合法 YouTube 链接。
    static func extract(from text: String) -> String? {
        // 按空白与常见分隔符粗切，逐 token 尝试规范化
        let separators = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "<>\"'"))
        for token in text.components(separatedBy: separators) {
            if let normalized = normalize(token) { return normalized }
        }
        return nil
    }

    /// 是否为合法 YouTube 链接（供 UI 校验提示）
    static func isYouTube(_ raw: String) -> Bool {
        normalize(raw) != nil
    }

    // MARK: - 内部

    private static func canonical(_ videoID: String) -> String {
        "https://www.youtube.com/watch?v=\(videoID)"
    }

    /// 当前 YouTube video id 固定 11 位，字符集 [A-Za-z0-9_-]
    private static func isValidVideoID(_ id: String) -> Bool {
        guard id.count == 11 else { return false }
        return id.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_") }
    }
}
