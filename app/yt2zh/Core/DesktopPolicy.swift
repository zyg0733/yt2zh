import Foundation

/// Shared by native menus and controls. UI policy is NOT server authorization.
enum DesktopCommand: String, CaseIterable, Sendable {
    case newJob, importMedia, review, sourceReview, referenceSettings, glossaryLibrary, taskGlossary, storage, storageLibrary, cancel, reveal, refresh, setup
}
struct DesktopContext: Equatable, Sendable {
    var serviceReady = false
    var hasSelection = false
    var selectionTerminal = false
    var selectionAwaitingReview = false
    var selectionBusy = false
    var reviewAvailable = false
    var hasDirectory = false
    var modalPresented = false
    var sourceReviewAvailable = false
    var selectionSubtitleOnly = false

    func permits(_ command: DesktopCommand) -> Bool {
        guard !modalPresented else { return false }
        switch command {
        case .setup: return true
        case .newJob, .importMedia, .refresh, .glossaryLibrary, .storageLibrary: return serviceReady
        case .reveal: return hasSelection && hasDirectory && !selectionBusy
        case .cancel: return serviceReady && hasSelection && !selectionTerminal && !selectionBusy
        case .referenceSettings: return serviceReady && hasSelection && hasDirectory && !selectionSubtitleOnly && (selectionTerminal || selectionAwaitingReview) && !selectionBusy
        case .taskGlossary: return serviceReady && hasSelection && hasDirectory && (selectionTerminal || selectionAwaitingReview) && !selectionBusy
        case .storage: return serviceReady && hasSelection && (selectionTerminal || selectionAwaitingReview) && !selectionBusy
        case .sourceReview: return serviceReady && hasSelection && (selectionTerminal || selectionAwaitingReview) && !selectionBusy && sourceReviewAvailable
        case .review: return serviceReady && hasSelection && (selectionTerminal || selectionAwaitingReview) && !selectionBusy && reviewAvailable
        }
    }
}

enum QuitDisposition: String, Equatable, Sendable {
    case allow, confirmRunningJobs, finishFileOperation, closeReview, closeDialog
    static func resolve(runningJobs: Int, fileOperations: Int, reviewOpen: Bool, dialogOpen: Bool) -> Self {
        if fileOperations > 0 { return .finishFileOperation }
        if reviewOpen { return .closeReview }
        if dialogOpen { return .closeDialog }
        return runningJobs > 0 ? .confirmRunningJobs : .allow
    }
    var explanation: String {
        switch self {
        case .allow: return ""
        case .confirmRunningJobs: return "退出会中断正在处理的任务；中间结果会保留。"
        case .finishFileOperation: return "请等待导出或存储操作完成，再退出。"
        case .closeReview: return "请先在校对工作区保存或处理本地草稿，并关闭校对窗口。"
        case .closeDialog: return "请先完成或关闭当前对话框，再退出。"
        }
    }
}

enum MediaImportPolicy {
    static let audioExtensions: Set<String> = ["wav", "mp3", "m4a", "aac", "flac", "ogg", "opus"]
    static let extensions = audioExtensions.union(["mp4", "mov", "mkv", "webm", "avi", "srt"])
    static func accepts(_ url: URL, isDirectory: Bool = false) -> Bool {
        url.isFileURL && !isDirectory && extensions.contains(url.pathExtension.lowercased())
    }
    static func isAudio(_ url: URL) -> Bool {
        url.isFileURL && audioExtensions.contains(url.pathExtension.lowercased())
    }
    static func isSubtitle(_ url: URL) -> Bool {
        url.isFileURL && url.pathExtension.lowercased() == "srt"
    }
}

struct EnvironmentTool: Decodable, Equatable, Sendable, Identifiable {
    let id: String
    let status: String
    let requiredForLocalMedia: Bool
    let executionVerified: Bool
    enum CodingKeys: String, CodingKey {
        case id, status
        case requiredForLocalMedia = "required_for_local_media"
        case executionVerified = "execution_verified"
    }
    var label: String {
        switch status {
        case "found": return "已找到（未执行验证）"
        case "missing": return "未找到"
        default: return "未知"
        }
    }
}
struct EnvironmentReport: Decodable, Sendable {
    let schemaVersion: Int
    let scope: String
    let pythonSupported: Bool
    let pythonVersion: String
    let tools: [EnvironmentTool]
    let modelsVerified: Bool
    let automaticInstall: Bool
    enum CodingKeys: String, CodingKey {
        case scope, tools
        case schemaVersion = "schema_version", pythonSupported = "python_supported"
        case pythonVersion = "python_version", modelsVerified = "models_verified", automaticInstall = "automatic_install"
    }
    /// Ignore unsupported or inconsistent reports instead of manufacturing a green badge.
    var localPrerequisitesFound: Bool {
        schemaVersion == 1 && scope == "local_discovery_not_execution" && pythonSupported
            && !automaticInstall && !modelsVerified
            && Set(tools.map(\.id)).count == tools.count
            && ["ffmpeg", "ffprobe"].allSatisfy { id in
                tools.contains { $0.id == id && $0.status == "found" && $0.requiredForLocalMedia && !$0.executionVerified }
            }
    }
}
