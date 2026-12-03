//
//  yt2zhApp.swift
//  yt2zh
//
//  App 入口：SwiftUI lifecycle，单窗口 + 左侧任务队列 + 右侧详情（R3 §5）。
//

import SwiftUI
import AppKit

@main
struct yt2zhApp: App {
    @StateObject private var store = JobStore()
    /// 桥接 AppKit 生命周期：App 退出时同步终止 sidecar 子进程
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate

    var body: some Scene {
        Window("yt2zh", id: "main") {
            ContentView()
                .environmentObject(store)
                .frame(minWidth: 960, minHeight: 620)
        }
        .windowToolbarStyle(.unified)
        .commands { DesktopMenuCommands() }

        Window("启动日志", id: "startup-diagnostics") {
            StartupDiagnosticsView().environmentObject(store)
        }.defaultSize(width: 760, height: 520)


        // ⌘, 设置窗口（TabView 风格：引擎 / oMLX 服务）
        Settings {
            SettingsView()
                .environmentObject(store)
        }
    }

    /// applicationWillTerminate 中同步终止 sidecar（Process.terminate 本身同步）
    final class AppDelegate: NSObject, NSApplicationDelegate {
        func applicationDidFinishLaunching(_ notification: Notification) {
            // 仅挂通知 delegate；系统授权只由引导中的显式按钮请求。
            Task { @MainActor in NativeFeedback.setup() }
        }

        func applicationWillTerminate(_ notification: Notification) {
            // 经 JobStore 注册的闭包转发到 SidecarManager.terminateSync()；
            // 闭包在 JobStore.bootstrap() 中注册，两者必然都已存在。
            // 只在确认退出后才会走到这里（applicationShouldTerminate 把关）。
            JobStore.terminationRequest?()
        }

        /// S5：存在非终态任务时退出需确认（关窗即退出 + 静默杀长任务不可接受）。
        /// 确认后返回 .terminateNow，随后走 applicationWillTerminate 杀 sidecar；
        /// 取消返回 terminateCancel。文件操作与校对先阻止退出。
        func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
            let decision = JobStore.quitDispositionRequest?() ?? .allow
            if decision == .allow { return .terminateNow }
            let alert = NSAlert()
            alert.messageText = decision == .confirmRunningJobs ? "退出 yt2zh？" : "暂时不能退出"
            alert.informativeText = decision.explanation
            alert.alertStyle = .warning
            if decision != .confirmRunningJobs {
                alert.addButton(withTitle: "返回应用")
                alert.runModal()
                return .terminateCancel
            }
            alert.addButton(withTitle: "继续运行")
            alert.addButton(withTitle: "退出并中断任务").hasDestructiveAction = true
            return alert.runModal() == .alertSecondButtonReturn ? .terminateNow : .terminateCancel

        }

        /// Dock 图标拖入 / 系统「打开方式」导入 YouTube 链接：
        /// 校验规范化后打开「新建任务」sheet 并预填（与窗口内拖拽同一入口）。
        func application(_ application: NSApplication, open urls: [URL]) {
            guard let url = urls.first else { return }
            if let handler = JobStore.openURLRequest { handler(url.absoluteString) }
            else if JobStore.pendingOpenURL == nil { JobStore.pendingOpenURL = url.absoluteString }

        }

        func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
            // Closing the primary window does not silently terminate long work.
            // Reopen via the Window menu or Dock; use Quit for guarded shutdown.
            false
        }

        func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
            if !flag { sender.windows.first(where: { $0.canBecomeMain })?.makeKeyAndOrderFront(nil) }
            return true
        }
    }
}

extension JobStore {
    /// AppDelegate 无法持有 store 实例（adaptor 先行构造），用静态闭包桥接；
    /// JobStore 首次 bootstrap 时注册。仅在 App 退出路径调用一次，无并发写，
    /// 故用 nonisolated(unsafe) 豁免 Swift 6 静态可变状态检查。
    nonisolated(unsafe) static var terminationRequest: (@Sendable () -> Void)?
    /// 退出规则：主线程同步读取共享状态；文件操作、校对与运行任务分别处理。
    nonisolated(unsafe) static var quitDispositionRequest: (@Sendable () -> QuitDisposition)?
    /// 系统通知点击 → 选中任务（NotificationDelegate 转发），内部切 MainActor
    nonisolated(unsafe) static var selectJobRequest: (@Sendable (String) -> Void)?
    /// Dock 拖入 URL → 新建任务预填（AppDelegate.application(_:open:) 转发），内部切 MainActor
    nonisolated(unsafe) static var pendingOpenURL: String?
    nonisolated(unsafe) static var openURLRequest: (@Sendable (String) -> Void)?
}
