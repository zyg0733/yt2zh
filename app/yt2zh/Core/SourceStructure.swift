import Foundation

enum SourceStructureOperation: Codable, Sendable, Equatable {
    case text(id: Int, text: String)
    case split(id: Int, splitAt: Int, at: Double)
    case merge(ids: [Int])
    case retime(id: Int, start: Double, end: Double)
    var isSyntacticallyValid: Bool {
        func valid(_ id: Int) -> Bool { id > 0 && id <= 2_147_483_647 }
        switch self {
        case .text(let id, let text): return valid(id) && SourceReviewSegment.validText(text)
        case .split(let id, let position, let at): return valid(id) && position > 0 && at.isFinite && at >= 0
        case .merge(let ids): return ids.count == 2 && ids[0] != ids[1] && ids.allSatisfy(valid)
        case .retime(let id, let start, let end): return valid(id) && start.isFinite && end.isFinite && start >= 0 && end > start
        }
    }
    private enum Keys: String, CodingKey { case kind, id, text, splitAt = "split_at", at, ids, start, end }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        switch try c.decode(String.self, forKey: .kind) {
        case "text": self = .text(id: try c.decode(Int.self, forKey: .id), text: try c.decode(String.self, forKey: .text))
        case "split": self = .split(id: try c.decode(Int.self, forKey: .id), splitAt: try c.decode(Int.self, forKey: .splitAt), at: try c.decode(Double.self, forKey: .at))
        case "merge": self = .merge(ids: try c.decode([Int].self, forKey: .ids))
        case "retime": self = .retime(id: try c.decode(Int.self, forKey: .id), start: try c.decode(Double.self, forKey: .start), end: try c.decode(Double.self, forKey: .end))
        default: throw ReviewEditingError.unsupportedDocument
        }
    }
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: Keys.self)
        switch self {
        case .text(let id, let text): try c.encode("text", forKey: .kind); try c.encode(id, forKey: .id); try c.encode(text, forKey: .text)
        case .split(let id, let splitAt, let at): try c.encode("split", forKey: .kind); try c.encode(id, forKey: .id); try c.encode(splitAt, forKey: .splitAt); try c.encode(at, forKey: .at)
        case .merge(let ids): try c.encode("merge", forKey: .kind); try c.encode(ids, forKey: .ids)
        case .retime(let id, let start, let end): try c.encode("retime", forKey: .kind); try c.encode(id, forKey: .id); try c.encode(start, forKey: .start); try c.encode(end, forKey: .end)
        }
    }
}

struct SourceStructureSaveRequest: Encodable, Sendable {
    let baseRevision: String
    let baseTranslationRevision: String?
    let baseMaxSegmentID: Int
    let operations: [SourceStructureOperation]
    enum CodingKeys: String, CodingKey {
        case baseRevision = "base_revision", baseTranslationRevision = "base_translation_revision"
        case baseMaxSegmentID = "base_max_segment_id", operations
    }
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(baseRevision, forKey: .baseRevision); try c.encode(baseTranslationRevision, forKey: .baseTranslationRevision)
        try c.encode(baseMaxSegmentID, forKey: .baseMaxSegmentID); try c.encode(operations, forKey: .operations)
    }
}

struct SourceStructureLayout: Sendable, Equatable {
    var segments: [SourceReviewSegment]
    let maxSegmentID: Int
}

enum SourceStructureError: LocalizedError {
    case invalid(String)
    var errorDescription: String? { if case .invalid(let message) = self { return message }; return nil }
}

enum SourceStructurePolicy {
    /// Matches Python str.strip/lstrip/rstrip without normalizing text.
    static func trim(_ text: String, leading: Bool = true, trailing: Bool = true) -> String {
        let scalars = Array(text.unicodeScalars)
        func whitespace(_ scalar: Unicode.Scalar) -> Bool {
            scalar.properties.isWhitespace || (0x1c...0x1f).contains(scalar.value)
        }
        var first = 0, last = scalars.count
        if leading { while first < last && whitespace(scalars[first]) { first += 1 } }
        if trailing { while last > first && whitespace(scalars[last - 1]) { last -= 1 } }
        return String(String.UnicodeScalarView(scalars[first..<last]))
    }
    static func sameRows(_ left: [SourceReviewSegment], _ right: [SourceReviewSegment]) -> Bool {
        left.count == right.count && zip(left, right).allSatisfy {
            $0 == $1 && SourceReviewSegment.sameText($0.text, $1.text) && SourceReviewSegment.sameText($0.originalText, $1.originalText)
        }
    }
    static func applying(_ operations: [SourceStructureOperation], to document: SourceReviewDocument) throws -> SourceStructureLayout {
        func require(_ value: Bool, _ message: String) throws { if !value { throw SourceStructureError.invalid(message) } }
        try require(document.isSupported && document.structureVersion == 1 && document.canEditStructure == true
            && ["pcm", "subtitle"].contains(document.editBoundKind ?? ""), "此任务暂无可验证的结构编辑范围。")
        guard let lower = document.editStart, let upper = document.editEnd, var maxID = document.maxSegmentID,
              let originals = document.originalSegments else { throw SourceStructureError.invalid("缺少结构编辑的来源依据。") }
        try require(operations.count <= 1000 && operations.allSatisfy(\.isSyntacticallyValid), "操作无效或超过1000项，请核对后再保存。")
        var rows = document.segments
        func index(_ id: Int) throws -> Int {
            guard id > 0, id <= 2_147_483_647, let value = rows.firstIndex(where: { $0.id == id }) else { throw SourceStructureError.invalid("句段标识已变化，请重新载入。") }
            return value
        }
        func newRow(id: Int, start: Double, end: Double, text: String, parents: [SourceReviewSegment], kind: String) throws -> SourceReviewSegment {
            let ids = Set(parents.flatMap { $0.originIDs ?? [$0.id] })
            let origin = originals.filter { ids.contains($0.id) }
            try require(origin.count == ids.count && !origin.isEmpty, "无法核对原始来源。")
            let originalText = origin.count == 1 ? origin[0].text
                : origin.map { trim($0.text) }.joined(separator: " ")
            return SourceReviewSegment(id: id, start: start, end: end, originalText: originalText, text: text,
                speaker: parents[0].speaker, changed: !SourceReviewSegment.sameText(text, originalText), timingStatus: "revised_segment_only",
                originIDs: origin.map(\.id), parentIDs: parents.map(\.id), originalStart: origin.map(\.start).min(), originalEnd: origin.map(\.end).max(),
                structureKind: kind, timingKind: kind, layoutChanged: true, sourceWindow: parents[0].sourceWindow)
        }
        func validateRange(_ start: Double, _ end: Double, row: SourceReviewSegment, before: Int, after: Int) throws {
            try require(start.isFinite && end.isFinite && start >= lower && end <= upper && end > start, "时间必须在可编辑范围内且结束晚于开始。")
            if let window = row.sourceWindow { try require(start >= window.start && end <= window.end, "时间不能超出本句原始音频窗口。") }
            if before >= 0 { try require(start >= rows[before].end, "开始时间与上一句重叠。") }
            if after < rows.count { try require(end <= rows[after].start, "结束时间与下一句重叠。") }
        }
        for operation in operations {
            switch operation {
            case .text(let id, let text):
                let i = try index(id)
                try require(SourceReviewSegment.validText(text), "原文不能为空或超出长度限制。")
                rows[i].text = text; rows[i].changed = !SourceReviewSegment.sameText(text, rows[i].originalText)
                rows[i].timingStatus = rows[i].changed || rows[i].layoutChanged == true ? "revised_segment_only"
                    : document.sourceSubtitleSHA256 == nil ? "asr_original" : "imported_subtitle"
            case .split(let id, let splitAt, let at):
                let i = try index(id), row = rows[i], scalars = Array(rows[i].text.unicodeScalars)
                try require(splitAt > 0 && splitAt < scalars.count && at.isFinite && at > row.start && at < row.end, "拆分位置和时间必须在句内。")
                try validateRange(row.start, row.end, row: row, before: i - 1, after: i + 1)
                let left = trim(String(String.UnicodeScalarView(scalars[..<splitAt]))), right = trim(String(String.UnicodeScalarView(scalars[splitAt...])))
                try require(SourceReviewSegment.validText(left) && SourceReviewSegment.validText(right), "拆分后的两句都必须包含原文。")
                try require(maxID <= 2_147_483_645, "句段标识已达上限。")
                let first = try newRow(id: maxID + 1, start: row.start, end: at, text: left, parents: [row], kind: "split")
                let second = try newRow(id: maxID + 2, start: at, end: row.end, text: right, parents: [row], kind: "split")
                rows.replaceSubrange(i...i, with: [first, second]); maxID += 2
            case .merge(let ids):
                try require(ids.count == 2, "每次只能合并相邻两句。")
                let i = try index(ids[0])
                try require(i + 1 < rows.count && rows[i + 1].id == ids[1], "只能合并当前顺序中的相邻两句。")
                let left = rows[i], right = rows[i + 1]
                try require(left.speaker == right.speaker && left.sourceWindow == right.sourceWindow, "不能合并不同说话人或不同音频窗口的句段。")
                try require(left.start <= right.start && left.end <= right.end && maxID < 2_147_483_647, "句段范围逆序或标识已达上限。")
                let text = trim(left.text, leading: false) + " " + trim(right.text, trailing: false)
                try require(SourceReviewSegment.validText(text), "合并后的原文超出长度限制。")
                let merged = try newRow(id: maxID + 1, start: left.start, end: right.end, text: text, parents: [left, right], kind: "merge")
                rows.replaceSubrange(i...(i + 1), with: [merged]); maxID += 1
                try validateRange(merged.start, merged.end, row: merged, before: i - 1, after: i + 1)
            case .retime(let id, let start, let end):
                let i = try index(id)
                try validateRange(start, end, row: rows[i], before: i - 1, after: i + 1)
                if start != rows[i].start || end != rows[i].end {
                    rows[i].start = start; rows[i].end = end; rows[i].timingKind = "manual"
                    rows[i].layoutChanged = true; rows[i].timingStatus = "revised_segment_only"
                }
            }
            try require(rows.count <= 50_000, "布局超出句数限制。")
        }
        for i in rows.indices { rows[i].position = i + 1 }
        return SourceStructureLayout(segments: rows, maxSegmentID: maxID)
    }
}
