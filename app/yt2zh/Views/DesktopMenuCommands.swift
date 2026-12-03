import SwiftUI

@MainActor
struct DesktopActions {
    let enabled: Set<DesktopCommand>
    let perform: (DesktopCommand) -> Void
}
struct DesktopActionsKey: FocusedValueKey { typealias Value = DesktopActions }
struct ReviewActionsKey: FocusedValueKey { typealias Value = ReviewActions }
@MainActor
struct ReviewActions {
    var saveTitle = "保存译文"
    let canSave: Bool
    let canPlay: Bool
    let save: () -> Void
    let search: () -> Void
    let togglePlayback: () -> Void
}
extension FocusedValues {
    var desktopActions: DesktopActions? {
        get { self[DesktopActionsKey.self] }
        set { self[DesktopActionsKey.self] = newValue }
    }
    var reviewActions: ReviewActions? {
        get { self[ReviewActionsKey.self] }
        set { self[ReviewActionsKey.self] = newValue }
    }
}

@MainActor
struct DesktopMenuCommands: Commands {
    @Environment(\.openWindow) private var openWindow
    @FocusedValue(\.desktopActions) private var desktop
    @FocusedValue(\.reviewActions) private var review
    var body: some Commands {
        CommandGroup(replacing: .newItem) {
            Button("新建任务…") { desktop?.perform(.newJob) }
                .keyboardShortcut("n", modifiers: .command).disabled(!allows(.newJob))
            Button("导入音视频或 SRT…") { desktop?.perform(.importMedia) }
                .keyboardShortcut("o", modifiers: .command).disabled(!allows(.importMedia))
        }
        CommandGroup(replacing: .saveItem) {
            Button(review?.saveTitle ?? "保存译文") { review?.save() }
                .keyboardShortcut("s", modifiers: .command).disabled(review?.canSave != true)
        }
        CommandMenu("任务") {
            Button("素材与任务恢复…") { desktop?.perform(.storageLibrary) }.disabled(!allows(.storageLibrary))
            Button("术语库…") { desktop?.perform(.glossaryLibrary) }.disabled(!allows(.glossaryLibrary))
            Button("本任务术语…") { desktop?.perform(.taskGlossary) }.disabled(!allows(.taskGlossary))
            Divider()
            Button("更换参考音频…") { desktop?.perform(.referenceSettings) }.disabled(!allows(.referenceSettings))
            Button("修订原文…") { desktop?.perform(.sourceReview) }.disabled(!allows(.sourceReview))
            Button("打开校对工作区…") { desktop?.perform(.review) }
                .keyboardShortcut("e", modifiers: [.command, .shift]).disabled(!allows(.review))
            Button("管理存储…") { desktop?.perform(.storage) }.disabled(!allows(.storage))
            Button("打开任务目录") { desktop?.perform(.reveal) }
                .keyboardShortcut("r", modifiers: [.command, .shift]).disabled(!allows(.reveal))
            Divider()
            Button("取消任务…") { desktop?.perform(.cancel) }.disabled(!allows(.cancel))
            Button("刷新任务列表") { desktop?.perform(.refresh) }.disabled(!allows(.refresh))
        }
        CommandMenu("校对") {
            Button("搜索原文或译文") { review?.search() }
                .keyboardShortcut("f", modifiers: .command).disabled(review == nil)
            // Do not steal unmodified Space from TextEditor, buttons or IME.
            Button("播放或暂停原声") { review?.togglePlayback() }
                .keyboardShortcut("p", modifiers: [.command, .option]).disabled(review?.canPlay != true)
        }
        CommandGroup(replacing: .help) {
            Button("启动日志…") { openWindow(id: "startup-diagnostics") }
            Divider()
            Button("使用引导与环境检查…") { desktop?.perform(.setup) }.disabled(!allows(.setup))
        }
    }
    private func allows(_ command: DesktopCommand) -> Bool { desktop?.enabled.contains(command) == true }
}
