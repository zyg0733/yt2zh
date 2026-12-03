import Foundation

struct SourceReviewWindow: Codable, Sendable, Equatable {
    let index: Int
    let start: Double
    let end: Double
    let method: String
    var isSupported: Bool { index >= 0 && start.isFinite && end.isFinite && start >= 0 && end > start && method == "pcm_energy_v1" }
}
struct SourceOriginalSegment: Codable, Sendable, Equatable {
    let id: Int
    let start: Double
    let end: Double
    let text: String
    let speaker: String?
    var sourceWindow: SourceReviewWindow? = nil
    enum CodingKeys: String, CodingKey { case id, start, end, text, speaker, sourceWindow = "source_window" }
}

struct SourceReviewSegment: Codable, Sendable, Equatable, Identifiable {
    let id: Int
    var start: Double
    var end: Double
    let originalText: String
    var text: String
    let speaker: String?
    var changed: Bool
    var timingStatus: String
    var position: Int? = nil
    var originIDs: [Int]? = nil
    var parentIDs: [Int]? = nil
    var originalStart: Double? = nil
    var originalEnd: Double? = nil
    var structureKind: String? = nil
    var timingKind: String? = nil
    var layoutChanged: Bool? = nil
    var sourceWindow: SourceReviewWindow? = nil
    enum CodingKeys: String, CodingKey {
        case id, start, end, text, speaker, changed
        case originalText = "original_text", timingStatus = "timing_status"
        case position, originIDs = "origin_ids", parentIDs = "parent_ids", originalStart = "original_start", originalEnd = "original_end"
        case structureKind = "structure_kind", timingKind = "timing_kind", layoutChanged = "layout_changed", sourceWindow = "source_window"
    }
    func sameOriginal(as other: Self) -> Bool {
        sameLayout(as: other)
    }
    func sameLayout(as other: Self) -> Bool {
        var left = self, right = other
        left.text = ""; right.text = ""; left.changed = false; right.changed = false
        left.timingStatus = ""; right.timingStatus = ""
        return left == right && Self.sameText(originalText, other.originalText)
    }
    static func sameText(_ left: String, _ right: String) -> Bool { left.utf8.elementsEqual(right.utf8) }
    static func validText(_ value: String) -> Bool {
        !SourceStructurePolicy.trim(value).isEmpty && value.unicodeScalars.count <= 20_000 && !value.contains("\0")
    }
}
struct SourceReviewDocument: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let revision: String
    let revisionNumber: Int
    let transcriptSHA256: String
    let sourceAudioSHA256: String?
    let segments: [SourceReviewSegment]
    let translationRevision: String?
    let translationState: String
    let canRetranslate: Bool
    var sourceSubtitleSHA256: String? = nil
    var structureVersion: Int? = nil
    var maxSegmentID: Int? = nil
    var editStart: Double? = nil
    var editEnd: Double? = nil
    var editBoundKind: String? = nil
    var canEditStructure: Bool? = nil
    var originalSegments: [SourceOriginalSegment]? = nil
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", revision, revisionNumber = "revision_number", segments
        case transcriptSHA256 = "transcript_sha256", sourceAudioSHA256 = "source_audio_sha256"
        case sourceSubtitleSHA256 = "source_subtitle_sha256"
        case translationRevision = "translation_revision", translationState = "translation_state", canRetranslate = "can_retranslate"
        case structureVersion = "structure_version", maxSegmentID = "max_segment_id", editStart = "edit_start", editEnd = "edit_end"
        case editBoundKind = "edit_bound_kind", canEditStructure = "can_edit_structure", originalSegments = "original_segments"
    }
    var isSupported: Bool {
        guard schemaVersion == 1, revisionNumber >= 0, ReviewDocument.validToken(revision),
              ReviewDocument.validToken(transcriptSHA256),
              sourceAudioSHA256 != nil || sourceSubtitleSHA256 != nil,
              sourceAudioSHA256.map(ReviewDocument.validToken) ?? true,
              sourceSubtitleSHA256.map(ReviewDocument.validToken) ?? true,
              translationRevision.map(ReviewDocument.validToken) ?? true,
              ["missing", "current", "stale"].contains(translationState),
              (translationState == "missing") == (translationRevision == nil),
              !segments.isEmpty, segments.count <= 50_000 else { return false }
        var identities: Set<Int> = []
        let originalTiming = sourceSubtitleSHA256 == nil ? "asr_original" : "imported_subtitle"
        for (index, row) in segments.enumerated() {
            guard row.id > 0, row.id <= 2_147_483_647, identities.insert(row.id).inserted,
                  row.start.isFinite, row.end.isFinite, row.start >= 0, row.end > row.start, row.end <= 604_800,
                  SourceReviewSegment.validText(row.originalText), SourceReviewSegment.validText(row.text),
                  row.changed == !SourceReviewSegment.sameText(row.originalText, row.text),
                  row.timingStatus == (row.changed || row.layoutChanged == true ? "revised_segment_only" : originalTiming),
                  row.position.map({ $0 == index + 1 }) ?? true, row.sourceWindow?.isSupported != false else { return false }
        }
        if let structureVersion {
            guard structureVersion == 1, let maxSegmentID, maxSegmentID >= (segments.map(\.id).max() ?? 0),
                  maxSegmentID <= 2_147_483_647, let canEditStructure,
                  ["pcm", "subtitle", "unavailable"].contains(editBoundKind ?? "") else { return false }
            if canEditStructure {
                guard let editStart, let editEnd, editStart.isFinite, editEnd.isFinite, editStart >= 0, editEnd > editStart,
                      editBoundKind != "unavailable", let originalSegments, !originalSegments.isEmpty else { return false }
            }
            if let originalSegments {
                let ids = Set(originalSegments.map(\.id))
                guard ids.count == originalSegments.count, originalSegments.allSatisfy({ $0.id > 0 && $0.id <= maxSegmentID
                    && $0.start.isFinite && $0.end.isFinite && $0.start >= 0 && $0.end > $0.start
                    && SourceReviewSegment.validText($0.text) && $0.sourceWindow?.isSupported != false }) else { return false }
                for row in segments {
                    guard let origins = row.originIDs, !origins.isEmpty, Set(origins).count == origins.count,
                          Set(origins).isSubset(of: ids), let parents = row.parentIDs, parents.allSatisfy({ $0 > 0 && $0 <= maxSegmentID }),
                          let start = row.originalStart, let end = row.originalEnd, start.isFinite, end.isFinite, start >= 0, end > start,
                          ["original", "split", "merge"].contains(row.structureKind ?? ""),
                          ["original", "manual", "split", "merge"].contains(row.timingKind ?? ""), row.layoutChanged != nil else { return false }
                }
            }
        }
        return true
    }
    var edits: [SourceReviewEdit] { segments.map { SourceReviewEdit(id: $0.id, text: $0.text) } }
    func sameSourceMedia(as other: Self) -> Bool {
        transcriptSHA256 == other.transcriptSHA256 && sourceAudioSHA256 == other.sourceAudioSHA256
            && sourceSubtitleSHA256 == other.sourceSubtitleSHA256
    }
    func sameOriginal(as other: Self) -> Bool {
        transcriptSHA256 == other.transcriptSHA256 && sourceAudioSHA256 == other.sourceAudioSHA256
            && sourceSubtitleSHA256 == other.sourceSubtitleSHA256
            && segments.count == other.segments.count && zip(segments, other.segments).allSatisfy { $0.sameOriginal(as: $1) }
    }
}
struct SourceReviewEdit: Codable, Sendable, Equatable {
    let id: Int
    let text: String
    static func == (left: Self, right: Self) -> Bool { left.id == right.id && SourceReviewSegment.sameText(left.text, right.text) }
}
struct SourceReviewBase: Encodable, Sendable {
    let baseRevision: String
    let baseTranslationRevision: String?
    enum CodingKeys: String, CodingKey { case baseRevision = "base_revision", baseTranslationRevision = "base_translation_revision" }
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(baseRevision, forKey: .baseRevision)
        try c.encode(baseTranslationRevision, forKey: .baseTranslationRevision)
    }
}
struct SourceReviewSaveRequest: Encodable, Sendable {
    let baseRevision: String
    let baseTranslationRevision: String?
    let edits: [SourceReviewEdit]
    enum CodingKeys: String, CodingKey { case baseRevision = "base_revision", baseTranslationRevision = "base_translation_revision", edits }
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(baseRevision, forKey: .baseRevision)
        try c.encode(baseTranslationRevision, forKey: .baseTranslationRevision)
        try c.encode(edits, forKey: .edits)
    }
}
struct SourceReviewDraft: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let identity: String
    let baseline: SourceReviewDocument
    let edits: [SourceReviewEdit]
    let unresolvedIDs: [Int]
    var operations: [SourceStructureOperation]? = nil
    var expectedSegments: [SourceReviewSegment]? = nil
    var baseMaxSegmentID: Int? = nil
}
struct SourceReviewEditorState: Sendable {
    private(set) var document: SourceReviewDocument?
    private(set) var segments: [SourceReviewSegment] = []
    private(set) var conflicts: Set<Int> = []
    private(set) var incompatibleDraft: SourceReviewDraft?
    private(set) var isSaving = false
    private(set) var needsRefresh = false
    private(set) var error: String?
    private(set) var pendingOperations: [SourceStructureOperation] = []
    var hasPendingStructure: Bool { !pendingOperations.isEmpty }
    var edits: [SourceReviewEdit] { segments.map { SourceReviewEdit(id: $0.id, text: $0.text) } }
    var isDirty: Bool { hasPendingStructure || incompatibleDraft != nil || !conflicts.isEmpty || document.map { edits != $0.edits } == true }
    var canSave: Bool { document != nil && isDirty && !isSaving && !needsRefresh && conflicts.isEmpty && incompatibleDraft == nil && segments.allSatisfy { SourceReviewSegment.validText($0.text) } }
    var canRetranslate: Bool { document?.canRetranslate == true && !isDirty && !isSaving && !needsRefresh }
    var canEditStructure: Bool { document?.canEditStructure == true && !isSaving && !needsRefresh && conflicts.isEmpty && incompatibleDraft == nil }
    mutating func install(_ fresh: SourceReviewDocument, draft: SourceReviewDraft? = nil) throws {
        guard fresh.isSupported else { throw ReviewEditingError.unsupportedDocument }
        if let draft {
            guard [1, 2].contains(draft.schemaVersion), draft.baseline.isSupported,
                  (draft.schemaVersion == 2 || draft.edits.map(\.id) == draft.baseline.segments.map(\.id)),
                  Set(draft.unresolvedIDs).isSubset(of: Set(draft.edits.map(\.id))) else { throw ReviewEditingError.invalidDraft }
        }
        document = fresh; segments = fresh.segments; conflicts = []; incompatibleDraft = nil; pendingOperations = []; isSaving = false; needsRefresh = false; error = nil
        guard let draft else { return }
        if draft.schemaVersion == 2 {
            guard let operations = draft.operations, !operations.isEmpty, operations.count <= 1000,
                  draft.baseMaxSegmentID == draft.baseline.maxSegmentID, let expected = draft.expectedSegments else { throw ReviewEditingError.invalidDraft }
            let projected = try SourceStructurePolicy.applying(operations, to: draft.baseline)
            guard expected.count == projected.segments.count,
                  zip(expected, projected.segments).allSatisfy({ $0.sameLayout(as: $1) }),
                  draft.edits == expected.map({ SourceReviewEdit(id: $0.id, text: $0.text) }) else { throw ReviewEditingError.invalidDraft }
            // A lost mutation response can be reconciled only against the full
            // expected layout; text equality alone cannot establish this.
            if fresh.sameSourceMedia(as: draft.baseline), SourceStructurePolicy.sameRows(fresh.segments, expected) { return }
            guard fresh.revision == draft.baseline.revision, fresh.maxSegmentID == draft.baseMaxSegmentID,
                  fresh.sameOriginal(as: draft.baseline) else {
                incompatibleDraft = draft; error = "原文结构、时间或标识分配已变化；结构草稿保留，请导出或放弃后重新操作。"; return
            }
            pendingOperations = operations; segments = expected
            return
        }
        guard fresh.sameOriginal(as: draft.baseline) else {
            incompatibleDraft = draft; error = "原始识别或来源已变化；旧原文草稿保留，请导出或明确放弃后再编辑。"; return
        }
        if draft.edits == fresh.edits && draft.unresolvedIDs.isEmpty { return }
        for index in segments.indices {
            let base = draft.baseline.segments[index].text, local = draft.edits[index].text, remote = fresh.segments[index].text
            if SourceReviewSegment.sameText(local, base) { continue }
            segments[index].text = local
            if !SourceReviewSegment.sameText(remote, base) && !SourceReviewSegment.sameText(remote, local) { conflicts.insert(segments[index].id) }
        }
        if draft.baseline.revision == fresh.revision { conflicts.formUnion(draft.unresolvedIDs) }
        if !conflicts.isEmpty { error = "原文存在冲突，请逐句选择后再保存。" }
    }
    mutating func update(id: Int, text: String) {
        guard !isSaving, incompatibleDraft == nil, let index = segments.firstIndex(where: { $0.id == id }) else { return }
        segments[index].text = text
    }
    mutating func resolve(id: Int, useServer: Bool) {
        guard !isSaving, conflicts.contains(id), let index = segments.firstIndex(where: { $0.id == id }) else { return }
        if useServer { segments[index].text = document!.segments[index].text }
        conflicts.remove(id); if conflicts.isEmpty { error = nil }
    }
    mutating func beginSave() -> SourceReviewSaveRequest? {
        guard canSave, !hasPendingStructure, let document else { return nil }; isSaving = true; error = nil
        return SourceReviewSaveRequest(baseRevision: document.revision, baseTranslationRevision: document.translationRevision, edits: edits)
    }
    mutating func saved(_ fresh: SourceReviewDocument) throws {
        if hasPendingStructure, let document {
            let expected = try SourceStructurePolicy.applying(operationsIncludingText(), to: document)
            guard fresh.isSupported, fresh.sameSourceMedia(as: document), SourceStructurePolicy.sameRows(fresh.segments, expected.segments),
                  (fresh.maxSegmentID ?? -1) >= expected.maxSegmentID else {
                failed("结构保存响应与提交布局不一致，请重新载入核对。", refresh: true)
                throw ReviewEditingError.unsupportedDocument
            }
            try install(fresh); return
        }
        guard fresh.isSupported, let document, fresh.sameOriginal(as: document), fresh.edits == edits else {
            failed("保存响应与提交原文不一致，请重新载入核对。", refresh: true); throw ReviewEditingError.unsupportedDocument
        }
        try install(fresh)
    }
    mutating func failed(_ message: String, refresh: Bool = false) { isSaving = false; needsRefresh = refresh; error = message }
    func draft(identity: String) -> SourceReviewDraft? {
        if let incompatibleDraft { return incompatibleDraft }
        guard isDirty, let document else { return nil }
        if hasPendingStructure {
            var expected = segments
            for i in expected.indices {
                expected[i].changed = !SourceReviewSegment.sameText(expected[i].text, expected[i].originalText)
                expected[i].timingStatus = expected[i].changed || expected[i].layoutChanged == true ? "revised_segment_only"
                    : document.sourceSubtitleSHA256 == nil ? "asr_original" : "imported_subtitle"
            }
            return SourceReviewDraft(schemaVersion: 2, identity: identity, baseline: document,
                edits: expected.map { SourceReviewEdit(id: $0.id, text: $0.text) }, unresolvedIDs: conflicts.sorted(),
                operations: pendingOperations, expectedSegments: expected, baseMaxSegmentID: document.maxSegmentID)
        }
        return SourceReviewDraft(schemaVersion: 1, identity: identity, baseline: document, edits: edits, unresolvedIDs: conflicts.sorted())
    }
    mutating func discard() { if let document { try? install(document) } }
    var exportText: String {
        if let expected = incompatibleDraft?.expectedSegments ?? (hasPendingStructure ? segments : nil) {
            return expected.map { "#\($0.id) [\($0.start)–\($0.end)]\n\($0.text)" }.joined(separator: "\n\n")
        }
        return (incompatibleDraft?.edits ?? edits).map { "#\($0.id)\n\($0.text)" }.joined(separator: "\n\n")
    }
    private func operationsIncludingText() throws -> [SourceStructureOperation] {
        guard let document else { throw ReviewEditingError.unsupportedDocument }
        let projected = try SourceStructurePolicy.applying(pendingOperations, to: document)
        guard segments.count == projected.segments.count,
              zip(segments, projected.segments).allSatisfy({ $0.id == $1.id }) else { throw ReviewEditingError.invalidDraft }
        var result = pendingOperations
        for (draft, base) in zip(segments, projected.segments) where !SourceReviewSegment.sameText(draft.text, base.text) {
            result.append(.text(id: draft.id, text: draft.text))
        }
        return result
    }
    mutating func applyStructure(_ operation: SourceStructureOperation) throws {
        guard canEditStructure, let document else { throw ReviewEditingError.unsupportedDocument }
        var operations = try operationsIncludingText(); operations.append(operation)
        let layout = try SourceStructurePolicy.applying(operations, to: document)
        guard !SourceStructurePolicy.sameRows(layout.segments, segments) else { return }
        pendingOperations = operations; segments = layout.segments; error = nil
    }
    mutating func beginStructureSave() -> SourceStructureSaveRequest? {
        guard canSave, hasPendingStructure, let document, let maximum = document.maxSegmentID else { return nil }
        do {
            let operations = try operationsIncludingText()
            let layout = try SourceStructurePolicy.applying(operations, to: document)
            pendingOperations = operations; segments = layout.segments; isSaving = true; error = nil
            return SourceStructureSaveRequest(baseRevision: document.revision, baseTranslationRevision: document.translationRevision,
                baseMaxSegmentID: maximum, operations: operations)
        } catch { self.error = error.localizedDescription; return nil }
    }
}

actor SourceReviewDraftStore {
    let directory: URL
    init(directory: URL) { self.directory = directory }
    static var defaultDirectory: URL { ReviewDraftStore.defaultDirectory.deletingLastPathComponent().appendingPathComponent("SourceReviewDrafts", isDirectory: true) }
    private func file(_ identity: String) -> URL {
        var hash: UInt64 = 14695981039346656037
        for byte in identity.utf8 { hash = (hash ^ UInt64(byte)) &* 1099511628211 }
        return directory.appendingPathComponent(String(hash, radix: 16) + ".json")
    }
    private func checkDirectory() throws {
        let fm = FileManager.default
        if fm.fileExists(atPath: directory.path) {
            guard try fm.attributesOfItem(atPath: directory.path)[.type] as? FileAttributeType == .typeDirectory else { throw ReviewEditingError.invalidDraft }
        } else { try fm.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700]) }
    }
    func load(identity: String) throws -> SourceReviewDraft? {
        let target = file(identity); let attrs: [FileAttributeKey: Any]
        do { attrs = try FileManager.default.attributesOfItem(atPath: target.path) }
        catch let error as NSError where error.domain == NSCocoaErrorDomain && [NSFileReadNoSuchFileError, NSFileNoSuchFileError].contains(error.code) { return nil }
        try checkDirectory()
        guard attrs[.type] as? FileAttributeType == .typeRegular, (attrs[.size] as? NSNumber)?.intValue ?? Int.max <= 32*1024*1024 else { throw ReviewEditingError.invalidDraft }
        let value = try JSONDecoder().decode(SourceReviewDraft.self, from: Data(contentsOf: target))
        guard [1, 2].contains(value.schemaVersion), value.identity == identity else { throw ReviewEditingError.invalidDraft }
        return value
    }
    func save(_ draft: SourceReviewDraft) throws {
        try checkDirectory(); _ = try load(identity: draft.identity)
        let bytes = try JSONEncoder().encode(draft)
        guard bytes.count <= 32*1024*1024 else { throw ReviewEditingError.invalidDraft }
        try bytes.write(to: file(draft.identity), options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file(draft.identity).path)
    }
    func remove(identity: String) throws {
        guard try load(identity: identity) != nil else { return }; try FileManager.default.removeItem(at: file(identity))
    }
}
