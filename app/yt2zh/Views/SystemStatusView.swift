import Darwin
import Foundation
import Metal
import SwiftUI

struct SystemResourceSample: Sendable {
    struct Usage: Sendable {
        let total: UInt64
        let available: UInt64
        var used: UInt64 { total - available }
        var fraction: Double { Double(used) / Double(total) }

        init?(total: UInt64, available: UInt64) {
            guard total > 0, available <= total else { return nil }
            self.total = total
            self.available = available
        }
    }

    let date: Date
    let cpuTicks: [UInt32]?
    let memory: Usage?
    let disk: Usage?
    let appFootprint: UInt64?

    static func read() -> Self {
        let host = mach_host_self()
        defer { mach_port_deallocate(mach_task_self_, host) }

        var cpu = host_cpu_load_info()
        var count = mach_msg_type_number_t(MemoryLayout.size(ofValue: cpu) / MemoryLayout<integer_t>.size)
        let cpuStatus = withUnsafeMutablePointer(to: &cpu) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics(host, HOST_CPU_LOAD_INFO, $0, &count)
            }
        }
        let ticks = cpu.cpu_ticks
        var vm = vm_statistics64()
        count = mach_msg_type_number_t(MemoryLayout.size(ofValue: vm) / MemoryLayout<integer_t>.size)
        let memoryStatus = withUnsafeMutablePointer(to: &vm) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics64(host, HOST_VM_INFO64, $0, &count)
            }
        }
        var pageSize: vm_size_t = 0
        var memory: Usage?
        if memoryStatus == KERN_SUCCESS, host_page_size(host, &pageSize) == KERN_SUCCESS {
            // XNU includes speculative pages in free_count. Inactive pages are reclaimable estimates.
            let reclaimable = UInt64(vm.free_count) + UInt64(vm.inactive_count)
            memory = Usage(total: ProcessInfo.processInfo.physicalMemory, available: reclaimable * UInt64(pageSize))
        }
        var footprint = task_vm_info_data_t()
        count = mach_msg_type_number_t(MemoryLayout.size(ofValue: footprint) / MemoryLayout<integer_t>.size)
        let taskStatus = withUnsafeMutablePointer(to: &footprint) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                task_info(mach_task_self_, task_flavor_t(TASK_VM_INFO), $0, &count)
            }
        }
        let volume = try? FileManager.default.homeDirectoryForCurrentUser.resourceValues(
            forKeys: [.volumeTotalCapacityKey, .volumeAvailableCapacityKey])
        var disk: Usage?
        if let total = volume?.volumeTotalCapacity, let available = volume?.volumeAvailableCapacity,
           total > 0, available >= 0 {
            disk = Usage(total: UInt64(total), available: UInt64(available))
        }
        return Self(date: Date(), cpuTicks: cpuStatus == KERN_SUCCESS ? [ticks.0, ticks.1, ticks.2, ticks.3] : nil,
                    memory: memory, disk: disk, appFootprint: taskStatus == KERN_SUCCESS ? footprint.phys_footprint : nil)
    }

    func cpuFraction(since earlier: Self?) -> Double? {
        guard let before = earlier?.cpuTicks, let after = cpuTicks else { return nil }
        let deltas = zip(after, before).map { UInt64($0 &- $1) }
        let total = deltas.reduce(0, +)
        guard total > 0 else { return nil }
        return 1 - Double(deltas[Int(CPU_STATE_IDLE)]) / Double(total)
    }
}

struct SystemStatusView: View {
    @Environment(\.dismiss) private var dismiss
    @State private var panelVisible = false
    @State private var live = true
    @State private var sample: SystemResourceSample?
    @State private var cpu: Double?
    @State private var refreshID = 0
    @State private var lastManualRefresh = 0

    private static let gpu: (name: String, unified: Bool, recommended: UInt64)? = {
        guard let device = MTLCreateSystemDefaultDevice() else { return nil }
        return (device.name, device.hasUnifiedMemory, device.recommendedMaxWorkingSetSize)
    }()
    private func gib(_ bytes: UInt64) -> String { String(format: "%.1f GiB", Double(bytes) / 1_073_741_824) }
    private func percent(_ fraction: Double) -> String { fraction.formatted(.percent.precision(.fractionLength(0))) }
    private var running: Bool { live && panelVisible }

    var body: some View {
        VStack(alignment: .leading, spacing: 15) {
            HStack {
                Label("系统与引擎", systemImage: "gauge.with.dots.needle.50percent")
                    .font(.title2.weight(.semibold))
                Spacer()
                Toggle("实时更新", isOn: $live).toggleStyle(.switch).controlSize(.small)
                    .accessibilityIdentifier("system.live")
            }
            VStack(alignment: .leading, spacing: 12) {
                resourceRow("CPU", symbol: "cpu", value: cpu.map(percent) ?? (running ? "采样中" : "暂无读数"),
                            detail: "\(ProcessInfo.processInfo.activeProcessorCount) 个可用逻辑核心", fraction: cpu)
                Divider()
                usageRow("系统内存", symbol: "memorychip", usage: sample?.memory, availableLabel: "估算可用")
                if let bytes = sample?.appFootprint {
                    Text("yt2zh 界面进程占用 \(bytes < 1_073_741_824 ? String(format: "%.0f MiB", Double(bytes) / 1_048_576) : gib(bytes))").font(.caption).foregroundStyle(.secondary)
                }
                Divider()
                usageRow("用户目录所在磁盘", symbol: "internaldrive", usage: sample?.disk, availableLabel: "可用")
                Divider()
                if let gpu = Self.gpu {
                    resourceRow("GPU", symbol: "square.stack.3d.up", value: gpu.name,
                                detail: (gpu.unified ? "与系统共享统一内存" : "独立显存")
                                    + (gpu.recommended > 0 ? " · Metal 建议工作集 \(gib(gpu.recommended))" : ""),
                                fraction: nil)
                } else {
                    resourceRow("GPU", symbol: "square.stack.3d.up", value: "未取得设备信息", detail: "", fraction: nil)
                }
            }
            .padding(16)
            .background(.quaternary.opacity(0.55), in: RoundedRectangle(cornerRadius: 10))
            HStack {
                if let date = sample?.date {
                    Text("最近采样 \(date.formatted(date: .omitted, time: .standard))")
                        .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                        .accessibilityIdentifier("system.lastSample")
                }
                Spacer()
                if !live { Button("刷新") { refreshID += 1 }.accessibilityIdentifier("system.refresh") }
                Button("完成") { dismiss() }.keyboardShortcut(.defaultAction)
                    .accessibilityIdentifier("system.done")
            }
        }
        .padding(20)
        .frame(minWidth: 420, idealWidth: 480)
        .background(SystemWindowVisibility { panelVisible = $0 })
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("system.panel")
        .task(id: "\(panelVisible)-\(live)-\(refreshID)") {
            guard panelVisible else { return }
            // Pausing retains the last reading. Manual refresh takes a fresh pair
            // of measurements so CPU always represents a defined interval.
            if !live && lastManualRefresh == refreshID && sample != nil { return }
            lastManualRefresh = refreshID
            var previous = await Task.detached(priority: .utility) { SystemResourceSample.read() }.value
            guard !Task.isCancelled else { return }
            sample = previous
            do {
                try await Task.sleep(for: .milliseconds(300))
                repeat {
                    let latest = await Task.detached(priority: .utility) { SystemResourceSample.read() }.value
                    try Task.checkCancellation()
                    cpu = latest.cpuFraction(since: previous)
                    sample = latest
                    previous = latest
                    if !running { break }
                    try await Task.sleep(for: .seconds(2))
                } while !Task.isCancelled
            } catch {}
        }
    }

    private func usageRow(_ title: String, symbol: String, usage: SystemResourceSample.Usage?,
                          availableLabel: String) -> some View {
        resourceRow(title, symbol: symbol, value: usage.map { "\(gib($0.used)) / \(gib($0.total))" } ?? "暂无读数",
                    detail: usage.map { "\(gib($0.available)) \(availableLabel)" } ?? "", fraction: usage?.fraction)
    }

    private func resourceRow(_ title: String, symbol: String, value: String, detail: String,
                             fraction: Double?) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Label(title, systemImage: symbol).foregroundStyle(.secondary)
                Spacer()
                Text(value).fontWeight(.medium).monospacedDigit()
            }
            if let fraction { ProgressView(value: fraction).controlSize(.small).accessibilityHidden(true) }
            if !detail.isEmpty { Text(detail).font(.caption).foregroundStyle(.secondary) }
        }
        .accessibilityElement(children: .combine)
    }
}

/// A sheet or popover can remain visible while another Mac app owns focus.
private struct SystemWindowVisibility: NSViewRepresentable {
    let changed: (Bool) -> Void
    func makeNSView(context: Context) -> Observer { Observer(changed: changed) }
    func updateNSView(_ view: Observer, context: Context) {}

    final class Observer: NSView {
        let changed: (Bool) -> Void
        init(changed: @escaping (Bool) -> Void) {
            self.changed = changed
            super.init(frame: .zero)
        }
        required init?(coder: NSCoder) { nil }
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            NotificationCenter.default.removeObserver(self)
            if let window {
                NotificationCenter.default.addObserver(self, selector: #selector(reportVisibility),
                    name: NSWindow.didChangeOcclusionStateNotification, object: window)
            }
            reportVisibility()
        }
        @objc private func reportVisibility() {
            // AppKit sends the initial attachment before ordering the window.
            Task { @MainActor [weak self] in
                guard let self else { return }
                changed(window?.occlusionState.contains(.visible) == true)
            }
        }
    }
}
