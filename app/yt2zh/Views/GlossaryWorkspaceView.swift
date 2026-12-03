import AppKit
import SwiftUI
import UniformTypeIdentifiers

@MainActor
struct GlossaryWorkspaceView: View {
    @ObservedObject var store: JobStore
    let job: JobViewModel?
    @Environment(\.dismiss) private var dismiss
    @State private var pane: Pane
    @State private var library: GlossaryLibrary?
    @State private var taskGlossary: TaskGlossary?
    @State private var draft: [EditableEntry] = []
    @State private var dismissedTerms: [GlossaryEntry] = []
    @State private var selectedTerms: Set<GlossaryEntry> = []
    @State private var connection: UUID?
    @State private var needsReload = false
    @State private var isWorking = false
    @State private var error: String?
    @State private var note: String?
    @State private var confirmation: Confirmation?

    init(store: JobStore, job: JobViewModel? = nil) {
        self.store = store
        self.job = job
        _pane = State(initialValue: job == nil ? .library : .task)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label(job == nil ? "术语库" : "术语库与本任务", systemImage: "books.vertical")
                .font(.title2.bold())
            if job != nil {
                Picker("显示", selection: $pane) {
                    Text("本任务").tag(Pane.task)
                    Text("术语库").tag(Pane.library)
                }.pickerStyle(.segmented).labelsHidden().frame(maxWidth: 300)
            }
            if let library {
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        if pane == .library { libraryPane }
                        else { taskPane(library: library) }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.trailing, 3)
                }
                .disabled(isWorking)
            } else if isWorking {
                ProgressView("正在载入术语…").frame(maxHeight: .infinity)
            } else {
                ContentUnavailableView("术语库未载入", systemImage: "books.vertical")
            }
            if let error { Text(error).font(.callout).foregroundStyle(.red).textSelection(.enabled) }
            if let note { Text(note).font(.callout).foregroundStyle(.secondary).textSelection(.enabled) }
            Divider()
            HStack {
                Button("重新载入") {
                    if libraryModified || taskModified { confirmation = .reload }
                    else { Task { await reload() } }
                }.disabled(isWorking)
                Spacer()
                Button("关闭") {
                    if libraryModified || taskModified { confirmation = .close }
                    else { dismiss() }
                }.keyboardShortcut(.cancelAction).disabled(isWorking)
                if pane == .library {
                    Button("保存术语库") { Task { await saveLibrary() } }
                        .buttonStyle(.borderedProminent)
                        .disabled(!canWrite || !libraryModified || !exchange.isSupported)
                } else {
                    Button("应用到本任务…") { confirmation = .apply }
                        .buttonStyle(.borderedProminent)
                        .disabled(!canApply)
                }
            }
        }
        .padding(24)
        .frame(minWidth: 640, idealWidth: 720, minHeight: 480, idealHeight: 560)
        .task { await reload() }
        .interactiveDismissDisabled(isWorking || libraryModified || taskModified)
        .onChange(of: store.connectionIdentity) { _, newValue in
            if library != nil, newValue != connection {
                needsReload = true
                error = "本机服务连接已更换，请重新载入术语后再保存。"
            }
        }
        .alert(confirmation?.title ?? "", isPresented: confirmationPresented, presenting: confirmation) { action in
            Button(action.label, role: action.role) { confirm(action) }
            Button("取消", role: .cancel) {}
        } message: { action in
            Text(action.message)
        }
    }

    private var libraryPane: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("已保存的固定译法可在新任务或已有任务中选用。").foregroundStyle(.secondary)
            HStack {
                Button("导入 JSON…") { importLibrary() }.disabled(!canWrite)
                Button("导出已保存的 JSON…") { exportLibrary() }.disabled(library == nil)
                Spacer()
                Button("添加术语", systemImage: "plus") { draft.insert(EditableEntry(), at: 0) }
                    .disabled(draft.count >= 200)
            }
            if draft.isEmpty {
                Text("术语库为空。").foregroundStyle(.secondary).padding(.vertical, 10)
            } else {
                HStack {
                    Text("原词").frame(maxWidth: .infinity, alignment: .leading)
                    Text("固定译法").frame(maxWidth: .infinity, alignment: .leading)
                    Color.clear.frame(width: 28, height: 1)
                }.font(.caption).foregroundStyle(.secondary)
                LazyVStack(spacing: 8) {
                    ForEach($draft) { $row in
                        HStack {
                            TextField("原词", text: $row.value.en).labelsHidden()
                            TextField("固定译法", text: $row.value.zh).labelsHidden()
                            Button { draft.removeAll { $0.id == row.id } } label: {
                                Image(systemName: "minus.circle").accessibilityLabel("从草稿删除术语")
                            }.buttonStyle(.borderless).frame(width: 28)
                        }
                    }
                }
                if !exchange.isSupported {
                    Text("填写原词和固定译法，每项最多 256 个字符。原词不可重复。")
                        .font(.caption).foregroundStyle(.orange)
                }
            }
            if !dismissedTerms.isEmpty {
                DisclosureGroup("已忽略的候选（\(dismissedTerms.count)）") {
                    LazyVStack(alignment: .leading, spacing: 6) {
                        ForEach(dismissedTerms, id: \.self) { term in
                            HStack {
                                termLabel(term)
                                Spacer()
                                Button("恢复候选") { dismissedTerms.removeAll { $0 == term } }
                                    .buttonStyle(.borderless)
                            }
                        }
                    }.padding(.top, 6)
                }
            }
        }
    }

    @ViewBuilder
    private func taskPane(library: GlossaryLibrary) -> some View {
        if let taskGlossary {
            Text("选择要用于本任务的固定译法。应用后可从翻译阶段重新生成。")
                .foregroundStyle(.secondary)
            if !taskGlossary.canEdit {
                Text("本任务当前无法修改术语。").foregroundStyle(.orange)
            }
            if libraryModified {
                Text("请先保存或放弃术语库草稿，再应用到本任务。").foregroundStyle(.orange)
            }
            GroupBox("固定译法") {
                VStack(alignment: .leading, spacing: 8) {
                    if library.entries.isEmpty {
                        Text("没有可选术语。可添加术语，或从下方候选收入术语库。")
                            .foregroundStyle(.secondary)
                    }
                    ForEach(library.entries, id: \.self) { term in
                        Toggle(isOn: termSelection(term)) { termLabel(term) }
                            .disabled(!taskGlossary.canEdit)
                    }
                    let absent = taskGlossary.entries.filter { !library.entries.contains($0) }
                    if !absent.isEmpty {
                        Text("以下固定译法仍保存在本任务中，应用新选择后会移除。")
                            .font(.caption).foregroundStyle(.secondary)
                        ForEach(absent, id: \.self) { termLabel($0) }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
            }
            GroupBox("自动候选") {
                let terms = visibleCandidates(taskGlossary.candidates)
                VStack(alignment: .leading, spacing: 8) {
                    if terms.isEmpty {
                        Text("没有尚待处理的候选。").foregroundStyle(.secondary)
                    }
                    ForEach(terms, id: \.self) { term in
                        HStack {
                            termLabel(term)
                            Spacer()
                            Button("收入术语库…") { adopt(term) }.disabled(draft.count >= 200)
                            Button("忽略…") { ignore(term) }.disabled(dismissedTerms.count >= 500)
                        }.padding(.vertical, 2)
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
            }.disabled(!canWrite)
        } else {
            Text("无法载入本任务术语。术语库仍可使用。").foregroundStyle(.secondary)
        }
    }

    private func termLabel(_ term: GlossaryEntry) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(term.en)
            Image(systemName: "arrow.right").font(.caption).foregroundStyle(.secondary)
                .accessibilityHidden(true)
            Text(term.zh)
        }.textSelection(.enabled)
    }

    private func termSelection(_ term: GlossaryEntry) -> Binding<Bool> {
        Binding(get: { selectedTerms.contains(term) }, set: { selected in
            if selected { selectedTerms.insert(term) }
            else { selectedTerms.remove(term) }
        })
    }

    private func visibleCandidates(_ candidates: [GlossaryEntry]) -> [GlossaryEntry] {
        let adopted = Set(draft.map { $0.value.sourceKey })
        var excluded = Set(dismissedTerms.map(\.pairKey))
        return candidates.filter { !adopted.contains($0.sourceKey) && excluded.insert($0.pairKey).inserted }
    }

    private func adopt(_ term: GlossaryEntry) {
        draft.insert(EditableEntry(value: term), at: 0)
        dismissedTerms.removeAll { $0.pairKey == term.pairKey }
        pane = .library
        note = "请核对候选译法，再保存术语库。"
    }

    private func ignore(_ term: GlossaryEntry) {
        dismissedTerms.append(term)
        pane = .library
        note = "忽略候选将在保存术语库后生效。"
    }

    private var exchange: GlossaryExchange { GlossaryExchange(entries: draft.map(\.value), dismissed: dismissedTerms) }
    private var libraryModified: Bool { library.map { $0.exchange != exchange } ?? false }
    private var taskModified: Bool {
        guard let library, let taskGlossary else { return false }
        return Set(taskGlossary.entries.filter { library.entries.contains($0) }) != selectedTerms
    }
    private var taskSelectionDiffers: Bool { taskGlossary.map { Set($0.entries) != selectedTerms } ?? false }
    private var canWrite: Bool {
        library != nil && !isWorking && !needsReload && connection != nil && connection == store.connectionIdentity
    }
    private var canApply: Bool {
        canWrite && taskGlossary?.canEdit == true && !libraryModified && taskSelectionDiffers
    }

    private func reload() async {
        guard !isWorking else { return }
        isWorking = true
        defer { isWorking = false }
        error = nil; note = nil
        let identity = store.connectionIdentity
        do {
            let saved = try await store.glossaryLibrary()
            guard identity == store.connectionIdentity else { throw CancellationError() }
            setLibrary(saved)
            connection = identity
            needsReload = false
        } catch {
            needsReload = true
            self.error = "术语库载入失败。\(error.localizedDescription)"
            return
        }
        taskGlossary = nil; selectedTerms = []
        guard let job else { return }
        do {
            let value = try await job.loadTaskGlossary()
            guard identity == store.connectionIdentity else { throw CancellationError() }
            taskGlossary = value
            selectedTerms = Set(value.entries.filter { library?.entries.contains($0) == true })
        } catch { self.error = "本任务术语载入失败。\(error.localizedDescription)" }
    }

    private func setLibrary(_ value: GlossaryLibrary) {
        library = value
        draft = value.entries.map { EditableEntry(value: $0) }
        dismissedTerms = value.dismissed
    }

    private func saveLibrary() async {
        guard canWrite, let library, exchange.isSupported, libraryModified else { return }
        isWorking = true
        defer { isWorking = false }
        error = nil; note = nil
        let previouslySaved = Set(library.entries)
        let request = GlossarySaveRequest(expectedRevision: library.revision, entries: exchange.entries, dismissed: exchange.dismissed)
        do {
            let updated = try await store.saveGlossaryLibrary(request)
            // Keep existing selection, including a task's originals returned to the library.
            let baseline = Set(taskGlossary?.entries ?? [])
            let knownUnselected = previouslySaved.subtracting(selectedTerms)
            selectedTerms = Set(updated.entries).intersection(selectedTerms.union(baseline.subtracting(knownUnselected)))
            setLibrary(updated)
            note = "术语库已保存。"
        } catch {
            needsReload = true
            self.error = "未能确认术语库保存。请重新载入核对。\(error.localizedDescription)"
        }
    }

    private func applyToTask() async {
        guard canApply, let job, let library, let taskGlossary else { return }
        isWorking = true
        defer { isWorking = false }
        error = nil; note = nil
        guard await PlaybackSession.shared.stopAndRelease() else {
            error = "无法结束当前媒体预览，请停止播放后再试。"
            return
        }
        guard connection == store.connectionIdentity else {
            needsReload = true
            error = "本机服务连接已更换，请重新载入术语。"
            return
        }
        let entries = library.entries.filter { selectedTerms.contains($0) }
        let request = TaskGlossarySaveRequest(expectedToken: taskGlossary.token, libraryRevision: library.revision, entries: entries)
        do {
            let saved = try await job.saveTaskGlossary(request)
            self.taskGlossary = saved
            selectedTerms = Set(saved.entries)
            note = "本任务术语已保存。需要重译时，请在任务详情选择“从某阶段重跑”，再选择翻译。"
        } catch {
            needsReload = true
            self.error = "未能确认本任务术语保存。请重新载入核对。\(error.localizedDescription)"
        }
    }

    private func importLibrary() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.json]
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do {
            guard try url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile == true else { throw ExchangeError.invalid }
            let handle = try FileHandle(forReadingFrom: url)
            defer { try? handle.close() }
            let limit = 2 * 1024 * 1024
            let data = try handle.read(upToCount: limit + 1) ?? Data()
            guard data.count <= limit,
                  let fields = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  Set(fields.keys) == ["version", "entries", "dismissed"] else { throw ExchangeError.invalid }
            let value = try JSONDecoder().decode(GlossaryExchange.self, from: data)
            guard value.isSupported else { throw ExchangeError.invalid }
            confirmation = .importDraft(value)
        } catch { self.error = "导入失败。请选择本应用导出的有效术语库 JSON（最多 2 MB）。" }
    }

    private func exportLibrary() {
        guard let library else { return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "yt2zh-术语库.json"
        panel.allowedContentTypes = [.json]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
            try encoder.encode(library.exchange).write(to: url, options: .atomic)
            error = nil; note = "已导出保存的术语库。"
        } catch { self.error = "术语库导出失败。\(error.localizedDescription)" }
    }

    private var confirmationPresented: Binding<Bool> {
        Binding(get: { confirmation != nil }, set: { if !$0 { confirmation = nil } })
    }
    private func confirm(_ action: Confirmation) {
        switch action {
        case .reload: Task { await reload() }
        case .close: dismiss()
        case .apply: Task { await applyToTask() }
        case .importDraft(let value):
            draft = value.entries.map { EditableEntry(value: $0) }
            dismissedTerms = value.dismissed
            error = nil; note = "已导入预览。点击“保存术语库”后生效。"
        }
    }

    private enum Pane { case task, library }
    private enum ExchangeError: Error { case invalid }
    private struct EditableEntry: Identifiable {
        let id = UUID()
        var value = GlossaryEntry(en: "", zh: "")
    }
    private enum Confirmation {
        case reload, close, apply, importDraft(GlossaryExchange)
        var title: String {
            switch self {
            case .reload: "重新载入术语？"
            case .close: "放弃未保存的更改？"
            case .apply: "应用固定译法到本任务？"
            case .importDraft: "载入导入预览？"
            }
        }
        var label: String {
            switch self {
            case .reload: "重新载入"
            case .close: "放弃并关闭"
            case .apply: "应用"
            case .importDraft: "替换草稿"
            }
        }
        var role: ButtonRole? {
            switch self {
            case .reload, .close: .destructive
            default: nil
            }
        }
        var message: String {
            switch self {
            case .reload, .close: "术语库草稿和本任务尚未应用的选择会丢失。"
            case .apply: "这会替换本任务的固定译法。已有成品会保留，翻译和下游产物需要重新生成。"
            case .importDraft: "导入内容会替换术语库草稿。可以先核对条目，再保存。"
            }
        }
    }
}
