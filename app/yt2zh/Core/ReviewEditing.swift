import Foundation

struct ReviewDraft: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let identity: String
    let baseRevision: String
    let baseline: [ReviewSegment]
    let edits: [ReviewEdit]
    let unresolvedIDs: [Int]
    let savedAt: Date
}

enum ReviewEditingError: Error, LocalizedError {
    case unsupportedDocument, invalidDraft, identityMismatch
    var errorDescription: String? {
        switch self {
        case .unsupportedDocument: return "校对响应版本或时间轴不受支持，未覆盖本地草稿。"
        case .invalidDraft: return "本地草稿损坏或版本不支持，未覆盖原文件。请先备份草稿再处理。"
        case .identityMismatch: return "草稿与当前任务身份不一致，拒绝恢复或覆盖。"
        }
    }
}

/// UI and tests share exactly this state machine. No network or file IO in it.
struct ReviewEditorState: Sendable {
    private(set) var document: ReviewDocument?
    private(set) var segments: [ReviewSegment] = []
    private(set) var conflicts: Set<Int> = []
    private(set) var incompatibleDraft: ReviewDraft?
    private(set) var isSaving = false
    private(set) var needsRefresh = false
    private(set) var error: String?
    var isDirty: Bool {
        guard let document else { return incompatibleDraft != nil }
        return incompatibleDraft != nil || !conflicts.isEmpty || segments.map { ReviewEdit(id:$0.id,textZH:$0.textZH) } != document.edits
    }
    var canSave: Bool {
        document?.sourceIsCurrent == true && isDirty && !isSaving && !needsRefresh && conflicts.isEmpty && incompatibleDraft == nil
            && segments.allSatisfy { !$0.textZH.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty
                && $0.textZH.unicodeScalars.count <= 20_000 && !$0.textZH.contains("\0") }
    }
    var canRegenerate: Bool { document?.sourceIsCurrent == true && !isDirty && !isSaving && !needsRefresh }
    /// The normal CAS contract sends every segment. A sentence action may use
    /// it only when every other sentence still matches the saved baseline.
    var dirtySegmentIDs: Set<Int> {
        guard let document else { return [] }
        let baseline = Dictionary(uniqueKeysWithValues: document.segments.map { ($0.id, $0.textZH) })
        return Set(segments.compactMap { baseline[$0.id] == $0.textZH ? nil : $0.id })
    }

    /// Three-way merge is explicit (load/reload action). Source/time changes are
    /// not silently matched by position. Unresolved decisions survive restart.
    mutating func install(_ new: ReviewDocument, recovering draft: ReviewDraft? = nil) throws {
        guard new.isSupported else { throw ReviewEditingError.unsupportedDocument }
        if let draft {
            guard draft.schemaVersion == 1, ReviewDocument.validToken(draft.baseRevision),
                  draft.baseline.map(\.id) == draft.edits.map(\.id),
                  Set(draft.edits.map(\.id)).count == draft.edits.count,
                  Set(draft.unresolvedIDs).isSubset(of: Set(draft.edits.map(\.id))) else { throw ReviewEditingError.invalidDraft }
        }
        document = new; segments = new.segments; conflicts = []; incompatibleDraft = nil
        isSaving = false; needsRefresh = false; error = nil
        guard let draft else { return }
        guard draft.baseline.count == new.segments.count,
              zip(draft.baseline,new.segments).allSatisfy({ $0.hasSameSource(as:$1) }) else {
            incompatibleDraft = draft
            error = "服务端句段或时间轴已变化。旧草稿已保留；先导出草稿，或明确放弃后再编辑。"
            return
        }
        // Lost HTTP response: if the server already has exactly our text, do
        // not manufacture an unsaved revision or replay a duplicate mutation.
        if draft.edits == new.edits && draft.unresolvedIDs.isEmpty { return }
        for index in segments.indices {
            let base = draft.baseline[index].textZH
            let local = draft.edits[index].textZH
            let remote = new.segments[index].textZH
            if local == base { continue }  // keep remote change
            segments[index].textZH = local
            if remote != base && remote != local { conflicts.insert(segments[index].id) }
        }
        if draft.baseRevision == new.revision { conflicts.formUnion(draft.unresolvedIDs) }
        if !conflicts.isEmpty { error = "发现 \(conflicts.count) 句冲突，逐句选择后才能保存。" }
    }
    mutating func update(id: Int, text: String) {
        guard !isSaving, incompatibleDraft == nil, let index = segments.firstIndex(where:{$0.id == id}) else { return }
        segments[index].textZH = text
    }
    mutating func resolve(id: Int, useServer: Bool) {
        guard !isSaving, conflicts.contains(id), let index=segments.firstIndex(where:{$0.id == id}) else { return }
        if useServer { segments[index].textZH = document!.segments[index].textZH }
        conflicts.remove(id)
        if conflicts.isEmpty { error = nil }
    }
    mutating func beginSave() -> ReviewSaveRequest? {
        guard canSave, let document else { return nil }
        isSaving = true; error = nil
        return ReviewSaveRequest(baseRevision:document.revision, edits:segments.map { ReviewEdit(id:$0.id,textZH:$0.textZH) })
    }
    mutating func saved(_ response: ReviewDocument) throws {
        guard response.isSupported, response.segments.count == segments.count,
              zip(response.segments,segments).allSatisfy({ $0.hasSameSource(as:$1) }),
              response.edits == segments.map({ ReviewEdit(id:$0.id,textZH:$0.textZH) }) else {
            failed("保存响应与本次文本不一致，请重新载入核对。", conflict:true)
            throw ReviewEditingError.unsupportedDocument
        }
        try install(response)
    }
    mutating func failed(_ message: String, conflict: Bool = false) {
        isSaving = false; error = message; needsRefresh = conflict
    }
    mutating func discard() {
        guard !isSaving else { return }
        segments = document?.segments ?? []; conflicts = []; incompatibleDraft = nil
        needsRefresh = false; error = nil
    }
    func draft(identity: String, date: Date = Date()) -> ReviewDraft? {
        if let incompatibleDraft { return incompatibleDraft }
        guard let document, isDirty else { return nil }
        return ReviewDraft(schemaVersion:1, identity:identity, baseRevision:document.revision,
                           baseline:document.segments, edits:segments.map { ReviewEdit(id:$0.id,textZH:$0.textZH) },
                           unresolvedIDs:conflicts.sorted(), savedAt:date)
    }
    func textForExport(identity: String) -> String {
        guard let draft=draft(identity:identity) else { return "没有未提交草稿。" }
        return "本地未提交草稿 · 基准 \(draft.baseRevision)\n\n" + zip(draft.baseline,draft.edits).map {
            "#\($0.id) [\($0.start) → \($0.end)]\n\($0.text)\n\($1.textZH)"
        }.joined(separator:"\n\n")
    }
}

/// Serial local-only draft IO. No diagnostic/export bundle includes these files.
/// Hash names are an index, not a security primitive; identity is checked inside.
actor ReviewDraftStore {
    let directory: URL
    init(directory: URL) { self.directory = directory }
    static var defaultDirectory: URL {
        (FileManager.default.urls(for:.applicationSupportDirectory,in:.userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support"))
            .appendingPathComponent("yt2zh/ReviewDrafts",isDirectory:true)
    }
    private func path(for identity: String) -> URL {
        var hash: UInt64 = 14695981039346656037
        for byte in identity.utf8 { hash = (hash ^ UInt64(byte)) &* 1099511628211 }
        return directory.appendingPathComponent(String(hash,radix:16)+".json")
    }
    private func checkedDirectory() throws {
        let fm=FileManager.default
        if fm.fileExists(atPath:directory.path) {
            let attrs=try fm.attributesOfItem(atPath:directory.path)
            guard attrs[.type] as? FileAttributeType == .typeDirectory else { throw ReviewEditingError.invalidDraft }
        } else { try fm.createDirectory(at:directory,withIntermediateDirectories:true,attributes:[.posixPermissions:0o700]) }
    }
    func load(identity: String) throws -> ReviewDraft? {
        let file=path(for:identity)
        let attrs: [FileAttributeKey: Any]
        do { attrs = try FileManager.default.attributesOfItem(atPath:file.path) }
        catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileReadNoSuchFileError { return nil }
        catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileNoSuchFileError { return nil }
        try checkedDirectory()
        guard attrs[.type] as? FileAttributeType == .typeRegular,
              (attrs[.size] as? NSNumber)?.intValue ?? Int.max <= 32*1024*1024 else { throw ReviewEditingError.invalidDraft }
        do {
            let draft=try JSONDecoder().decode(ReviewDraft.self,from:Data(contentsOf:file))
            guard draft.schemaVersion == 1 else { throw ReviewEditingError.invalidDraft }
            guard draft.identity == identity else { throw ReviewEditingError.identityMismatch }
            return draft
        } catch let error as ReviewEditingError { throw error }
        catch { throw ReviewEditingError.invalidDraft }
    }
    func save(_ draft: ReviewDraft) throws {
        try checkedDirectory()
        _ = try load(identity:draft.identity) // malformed/colliding files never overwritten
        let data=try JSONEncoder().encode(draft)
        guard data.count <= 32*1024*1024 else { throw ReviewEditingError.invalidDraft }
        try data.write(to:path(for:draft.identity),options:.atomic)
        try FileManager.default.setAttributes([.posixPermissions:0o600],ofItemAtPath:path(for:draft.identity).path)
    }
    func remove(identity: String) throws {
        guard try load(identity:identity) != nil else { return }
        try FileManager.default.removeItem(at:path(for:identity))
    }
}
