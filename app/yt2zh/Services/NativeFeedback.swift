//
//  NativeFeedback.swift
//  yt2zh
//
//  macOS 原生反馈通道：
//  1. UserNotifications —— 任务进入 done/failed 终态时发系统通知；
//     点击通知激活 App 并选中对应任务（userInfo 携带 jobId，经
//     UNUserNotificationCenterDelegate 转发给 JobStore.selectJobRequest）。
//  2. Dock 徽标 —— 有任务运行时 badgeLabel 显示聚合进度百分比，全部终态后清除。
//
//  授权策略：只在引导按钮明确点击时请求；用户拒绝时
//  add(request:) 静默失败，不弹错、不影响主流程（降级为纯 Dock 徽标反馈）。
//  非沙盒独立分发：UserNotifications 不需要任何 entitlement。
//

import Foundation
import AppKit
@preconcurrency import UserNotifications

@MainActor
enum NativeFeedback {

    /// 通知 userInfo 中携带任务 id 的 key（点击通知时回读）。
    /// nonisolated：delegate 回调在非隔离上下文读取该常量。
    nonisolated static let jobIdUserInfoKey = "jobId"

    /// UNUserNotificationCenter.delegate 是弱引用，必须长期持有实例
    private static let delegate = NotificationDelegate()

    /// App 启动时调用一次（AppDelegate.applicationDidFinishLaunching 转发）：
    /// 仅挂 delegate，不在启动时请求通知授权
    static func setup() {
        guard !DevelopmentTestSession.isRequested else { return }
        let center = UNUserNotificationCenter.current()
        center.delegate = delegate
    }

    /// Only the explicit setup button asks for notification permission.
    static func requestPermission() async -> String {
        guard !DevelopmentTestSession.isRequested else { return "原生测试不申请通知权限。" }
        let center = UNUserNotificationCenter.current()
        let settings = await center.notificationSettings()
        if settings.authorizationStatus == .denied { return "通知已被拒绝，可到系统设置调整；不影响处理任务。" }
        do {
            let granted = try await center.requestAuthorization(options: [.alert, .sound])
            return granted ? "通知已允许。" : "未启用通知，应用内进度仍可使用。"
        } catch { return "通知授权未完成，请在系统设置检查。" }
    }

    // MARK: - 系统通知

    /// 任务到达 done/failed 终态时发系统通知（canceled 不打扰用户）。
    /// 未授权时系统静默丢弃，无需特判。
    static func notifyJobFinished(jobId: String, title: String?, state: JobState, errorMessage: String?) {
        guard !DevelopmentTestSession.isRequested else { return }
        let body: String
        switch state {
        case .done:
            body = "处理已结束，请打开应用查看版本与输出质量检查。"
        case .failed:
            body = "任务未完成，请打开应用查看错误；通知不包含媒体或错误详情。"
        default:
            return
        }
        let content = UNMutableNotificationContent()
        content.title = "yt2zh 任务状态"
        content.body = body
        content.sound = .default
        content.userInfo = [jobIdUserInfoKey: jobId]
        // identifier 带状态后缀：重跑后再次终态时仍能触发新通知
        let request = UNNotificationRequest(
            identifier: "yt2zh.job.\(jobId).\(state.rawValue).\(Date().timeIntervalSince1970)",
            content: content,
            trigger: nil)
        UNUserNotificationCenter.current().add(request) { _ in }
    }

    /// 引擎（yt-dlp）更新到达终态时发系统通知（v2 §4：设置页/错误引导触发，
    /// 经 JobStore.publishEngineUpdateOutcome 统一调用；未授权时系统静默丢弃）
    static func notifyEngineUpdate(outcome: EngineUpdateOutcome) {
        guard !DevelopmentTestSession.isRequested else { return }
        let content = UNMutableNotificationContent()
        content.title = "yt-dlp 引擎更新"
        if outcome.ok {
            content.body = "已更新：\(outcome.from ?? "?") → \(outcome.to ?? "?")"
        } else {
            content.body = "更新失败，请打开应用查看详情。"
        }
        content.sound = .default
        let request = UNNotificationRequest(
            identifier: "yt2zh.engine.\(Date().timeIntervalSince1970)",
            content: content,
            trigger: nil)
        UNUserNotificationCenter.current().add(request) { _ in }
    }

    // MARK: - Dock 进度徽标

    /// 聚合进度更新：非空（有任务在跑）显示平均百分比，空（全部终态）清除徽标。
    static func updateDockBadge(runningFractions: [Double]) {
        guard !runningFractions.isEmpty else {
            NSApp.dockTile.badgeLabel = nil
            return
        }
        let avg = runningFractions.reduce(0, +) / Double(runningFractions.count)
        NSApp.dockTile.badgeLabel = "\(min(100, max(0, Int(avg * 100))))%"
    }

    /// 显式清除（App 退出前兜底，避免残留徽标）
    static func clearDockBadge() {
        NSApp.dockTile.badgeLabel = nil
    }
}

// MARK: - 通知点击回调

/// 点击系统通知 → 激活 App + 选中对应任务（经 JobStore.selectJobRequest 桥接）。
/// delegate 方法由系统在任意线程调用，标注 nonisolated 后切回 MainActor。
final class NotificationDelegate: NSObject, UNUserNotificationCenterDelegate {

    /// App 在前台时也展示横幅（用户可能在别的界面等待长任务结果）
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let userInfo = response.notification.request.content.userInfo
        guard let jobId = userInfo[NativeFeedback.jobIdUserInfoKey] as? String else { return }
        await MainActor.run {
            // macOS 14+：activate() 取代废弃的 activate(ignoringOtherApps:)
            NSApp.activate()
            JobStore.selectJobRequest?(jobId)
        }
    }
}
