//
//  SidecarManager.swift
//  yt2zh
//
//  管理内嵌 Python sidecar（FastAPI）的完整生命周期：
//  定位 Bundle Resources 内的 python-runtime → spawn `python3 -m yt2zh.cli serve --port 0`
//  → 读 stdout 首行 {"port": N, "token": "..."} 握手（60s 看门狗超时强杀重启）
//  → /health 轮询就绪 → 崩溃自动重启（指数退避）→ App 退出时终止整棵进程树。
//
//  线程模型：内部状态由 NSLock 保护，回调统一标 @Sendable 并交由调用方
//  决定调度队列（JobStore 会切到 MainActor）。
//

import Foundation
import Darwin

/// Each pipe owns a nonblocking descriptor and its own event queue. A silent
/// stderr stream cannot occupy the reader serving stdout's handshake.
final class SidecarPipeReader: @unchecked Sendable {
    enum ReaderError: Error { case descriptor(Int32), framing(SidecarLineBuffer.BufferError) }
    private let descriptor: Int32
    private let source: DispatchSourceRead
    private let lock = NSLock()
    private var cancelled = false
    private var buffer: SidecarLineBuffer
    private let onLine: @Sendable (String) -> Void
    private let onEOF: @Sendable () -> Void
    private let onFailure: @Sendable (ReaderError) -> Void

    init(handle: FileHandle, maxLineBytes: Int = 256 * 1024,
         onLine: @escaping @Sendable (String) -> Void,
         onEOF: @escaping @Sendable () -> Void = {},
         onFailure: @escaping @Sendable (ReaderError) -> Void) throws {
        let fd = dup(handle.fileDescriptor)
        guard fd >= 0 else { throw ReaderError.descriptor(errno) }
        let flags = fcntl(fd, F_GETFL)
        guard flags >= 0, fcntl(fd, F_SETFL, flags | O_NONBLOCK) >= 0,
              fcntl(fd, F_SETFD, FD_CLOEXEC) >= 0 else {
            let code = errno; close(fd); throw ReaderError.descriptor(code)
        }
        descriptor = fd
        source = DispatchSource.makeReadSource(fileDescriptor: fd,
            queue: DispatchQueue(label: "ai.yt2zh.sidecar.pipe.\(UUID().uuidString)"))
        buffer = SidecarLineBuffer(maxLineBytes: maxLineBytes)
        self.onLine = onLine; self.onEOF = onEOF; self.onFailure = onFailure
        try? handle.close()
        source.setEventHandler { [weak self] in self?.drain() }
        source.setCancelHandler { close(fd) }
        source.resume()
    }

    func cancel() {
        let shouldCancel = lock.withLock { () -> Bool in
            guard !cancelled else { return false }; cancelled = true; return true
        }
        if shouldCancel { source.cancel() }
    }
    deinit { cancel() }
    private var isCancelled: Bool { lock.withLock { cancelled } }
    private func drain() {
        var bytes = [UInt8](repeating: 0, count: 16 * 1024)
        while !isCancelled {
            let count = read(descriptor, &bytes, bytes.count)
            do {
                if count > 0 {
                    for line in try buffer.append(Data(bytes.prefix(count))) {
                        guard !isCancelled else { return }; onLine(line)
                    }
                } else if count == 0 {
                    for line in try buffer.finish() {
                        guard !isCancelled else { return }; onLine(line)
                    }
                    guard !isCancelled else { return }; onEOF(); cancel(); return
                } else if errno == EINTR { continue
                } else if errno == EAGAIN || errno == EWOULDBLOCK { return
                } else {
                    onFailure(.descriptor(errno)); cancel(); return
                }
            } catch let error as SidecarLineBuffer.BufferError {
                onFailure(.framing(error)); cancel(); return
            } catch { cancel(); return }
        }
    }
}

/// Runtime 资源预算。值保存在 UserDefaults；sidecar 启动时转成环境变量。
enum RuntimeSettings {
    static let inferenceSlotsKey = "yt2zh.runtime.inferenceSlots"
    static let mediaCPUSlotsKey = "yt2zh.runtime.mediaCPUSlots"
    static let downloadSlotsKey = "yt2zh.runtime.downloadSlots"
    static let maxMemoryPercentKey = "yt2zh.runtime.maxMemoryPercent"
    static let memoryReserveGBKey = "yt2zh.runtime.memoryReserveGB"

    static func clamped(_ value: Int, fallback: Int) -> Int {
        let resolved = value == 0 ? fallback : value
        return min(max(resolved, 1), 16)
    }

    static func clampedPercent(_ value: Int, fallback: Int) -> Int {
        let resolved = value == 0 ? fallback : value
        return min(max(resolved, 30), 95)
    }

    static func clampedReserve(_ value: Int, fallback: Int) -> Int {
        let resolved = value == 0 ? fallback : value
        return min(max(resolved, 1), 64)
    }

    static func environment(defaults: UserDefaults = .standard) -> [String: String] {
        [
            "YT2ZH_RUNTIME_INFERENCE_SLOTS": String(clamped(defaults.integer(forKey: inferenceSlotsKey), fallback: 1)),
            "YT2ZH_RUNTIME_MEDIA_CPU_SLOTS": String(clamped(defaults.integer(forKey: mediaCPUSlotsKey), fallback: 2)),
            "YT2ZH_RUNTIME_DOWNLOAD_SLOTS": String(clamped(defaults.integer(forKey: downloadSlotsKey), fallback: 2)),
            "YT2ZH_RUNTIME_MAX_MEMORY_FRACTION": String(Double(clampedPercent(defaults.integer(forKey: maxMemoryPercentKey), fallback: 78)) / 100.0),
            "YT2ZH_RUNTIME_MEMORY_RESERVE_GB": String(clampedReserve(defaults.integer(forKey: memoryReserveGBKey), fallback: 4)),
        ]
    }
}

/// Sidecar 生命周期状态
enum SidecarState: Sendable, Equatable {
    case stopped
    case starting
    /// 已握手并通过健康检查；携带 baseURL 与 token
    case running(port: Int)
    /// 崩溃后等待重启（第几次尝试，下次重试延迟秒数）
    case restarting(attempt: Int, nextDelay: TimeInterval)
    /// 连续重启失败，放弃（用户可手动重试）
    case failed(String)

    var isRunning: Bool {
        if case .running = self { return true }
        return false
    }
}

final class SidecarManager: @unchecked Sendable {

    /// 握手首行 JSON：{"port": N, "token": "..."}（API_CONTRACT 开头约定）
    struct Handshake: Decodable, Sendable {
        let port: Int
        let token: String
    }

    // MARK: - 回调（由 JobStore 设置；实现方需自行切到 MainActor）

    /// 状态变化回调
    var onStateChange: (@Sendable (SidecarState) -> Void)?
    /// sidecar 的 stdout/stderr 日志行回调（握手首行除外）
    var onLogLine: (@Sendable (String) -> Void)?
    /// 握手成功回调（拿到新的 endpoint 与 token；重启后端口/token 可能变化）
    var onHandshake: (@Sendable (URL, String) -> Void)?

    // MARK: - 内部状态

    private let lock = NSLock()
    private var process: Process?
    private var stdoutReader: SidecarPipeReader?
    private var stderrReader: SidecarPipeReader?
    private var processGeneration = UUID()
    // Protocol work becomes stale immediately on EOF/failure. Diagnostics for
    // that same child must still drain stderr until replacement or explicit stop.
    private var diagnosticGeneration = UUID()
    private var healthTask: Task<Void, Never>?
    private var restartTask: Task<Void, Never>?
    /// 握手看门狗：spawn 后 60s 未收到握手首行则强杀走重启流程
    private var handshakeWatchdog: Task<Void, Never>?
    /// 用户/系统主动停止标志（主动停止不触发自动重启）
    private var intentionalStop = false
    /// 设置页显式请求的单次重启；与崩溃自动重启分开，防止退出 App 时误拉起新进程。
    private var restartRequested = false
    /// applicationWillTerminate 后永久禁止本 manager 再 spawn。
    private var shuttingDown = false
    private var restartAttempt = 0
    private var _state: SidecarState = .stopped
    private let runtimeProvider: @Sendable () throws -> RuntimeLocation
    private let testSessionProvider: @Sendable () throws -> DevelopmentTestSession?
    private let environmentProvider: @Sendable () -> [String: String]
    private let healthTransport: (@Sendable (URLRequest) async throws -> (Data, URLResponse))?
    private let diagnostics: StartupDiagnosticsLog?

    init(runtimeProvider: @escaping @Sendable () throws -> RuntimeLocation = { try SidecarManager.runtimeLocation() },
         testSessionProvider: @escaping @Sendable () throws -> DevelopmentTestSession? = { try DevelopmentTestSession.current() },
         environmentProvider: @escaping @Sendable () -> [String: String] = { ProcessInfo.processInfo.environment },
         healthTransport: (@Sendable (URLRequest) async throws -> (Data, URLResponse))? = nil,
         diagnostics: StartupDiagnosticsLog? = nil) {
        self.runtimeProvider = runtimeProvider; self.testSessionProvider = testSessionProvider
        self.environmentProvider = environmentProvider; self.healthTransport = healthTransport
        self.diagnostics = diagnostics
    }
    /// 当前握手结果
    private(set) var endpoint: URL?
    private(set) var token: String?

    private static let maxRestartAttempts = 5
    /// 健康检查最长等待（模型首启加载可能很慢；这里只等 HTTP 服务起来，模型按需加载）
    private static let healthTimeout: TimeInterval = 120
    /// 握手看门狗超时：spawn 后 60s 未收到握手首行即判定卡死
    private static let handshakeTimeout: TimeInterval = 60

    var state: SidecarState {
        lock.lock(); defer { lock.unlock() }
        return _state
    }

    /// Recheck after an asynchronous UI hop: an IO callback can already have
    /// been queued when its originating process exits or is replaced.
    func isCurrentHandshake(baseURL: URL, token: String) -> Bool {
        lock.withLock {
            !shuttingDown && !intentionalStop && process?.isRunning == true
                && endpoint == baseURL && self.token == token
        }
    }

    // MARK: - 启动

    /// 启动 sidecar（幂等：运行中/启动中直接返回）
    func start() {
        lock.lock()
        switch _state {
        case .running, .starting:
            lock.unlock()
            return
        default:
            shuttingDown = false
            intentionalStop = false
            restartRequested = false
            restartAttempt = 0
            lock.unlock()
        }
        spawn()
    }

    /// 停止 sidecar 并禁止自动重启（App 退出路径）
    func terminateSync() {
        diagnostics?.record(event: "sidecar_stop_requested", fields: ["reason": "app_exit"])
        lock.lock()
        shuttingDown = true
        intentionalStop = true
        restartRequested = false
        restartTask?.cancel()
        healthTask?.cancel()
        handshakeWatchdog?.cancel()
        let proc = process
        process = nil
        processGeneration = UUID()
        diagnosticGeneration = UUID()
        endpoint = nil; token = nil
        let readers = [stdoutReader, stderrReader]
        stdoutReader = nil; stderrReader = nil
        lock.unlock()

        for reader in readers { reader?.cancel() }
        if let proc, proc.isRunning {
            let pid = proc.processIdentifier
            // 进程树清理：必须先在父进程存活时收集子孙 PID（ffmpeg / yt-dlp / deno 等），
            // 父进程一死子孙即被 launchd 收养，pgrep -P 就再找不到它们 → 孤儿泄漏。
            let descendants = descendantPIDs(of: pid)
            // SIGTERM 父进程：python 侧 atexit/信号处理有机会做协作式清理
            proc.terminate()
            for child in descendants where kill(child, 0) == 0 { kill(child, SIGTERM) }
            // 2s 优雅退出窗口后强杀兜底。闭包只捕获 Sendable 的 pid / [pid_t]，
            // 不捕获非 Sendable 的 Process（Swift 6 严格并发）。
            // atexit 级别说明：若 App 在 2s 内已完全退出，此闭包不会执行（宿主进程已消亡），
            // 此时兜底依赖 SIGTERM 已生效 + sidecar 自身 atexit 清理；这是 atexit 级别
            // 能给出的最强保证（更强需要 launchd 托管或 SMJobBless helper，超出本方案范围）。
            DispatchQueue.global().asyncAfter(deadline: .now() + 2) { [descendants] in
                if kill(pid, 0) == 0 { kill(pid, SIGKILL) }
                for child in descendants where kill(child, 0) == 0 { kill(child, SIGKILL) }
            }
        }
        setState(.stopped)
    }

    /// 手动重试（failed 状态）
    func retry() {
        diagnostics?.record(event: "sidecar_start_requested", fields: ["reason": "user_retry"])
        lock.lock()
        shuttingDown = false
        restartAttempt = 0
        intentionalStop = false
        restartRequested = false
        lock.unlock()
        spawn()
    }

    /// 应用新 Runtime 配额等环境配置：协作式终止当前 sidecar，退出回调中只重启一次。
    /// 若 App 随即退出，terminateSync() 会把 shuttingDown=true 并清掉 restartRequested，
    /// terminationHandler 因而绝不会在退出路径上重新拉起 sidecar。
    func restart() {
        diagnostics?.record(event: "sidecar_start_requested", fields: ["reason": "configuration_restart"])
        lock.lock()
        guard !shuttingDown else { lock.unlock(); return }
        restartTask?.cancel()
        healthTask?.cancel()
        handshakeWatchdog?.cancel()
        restartRequested = true
        intentionalStop = true
        restartAttempt = 0
        processGeneration = UUID()
        diagnosticGeneration = UUID()
        endpoint = nil; token = nil
        let readers = [stdoutReader, stderrReader]
        stdoutReader = nil; stderrReader = nil
        let proc = process
        if proc == nil {
            restartRequested = false
            intentionalStop = false
            lock.unlock()
            for reader in readers { reader?.cancel() }
            spawn()
            return
        }
        lock.unlock()
        for reader in readers { reader?.cancel() }
        if let proc { terminateProcessTree(proc) }
    }

    // MARK: - 运行时定位

    /// Debug permits explicit development overrides; Release is bundle-only.
    static func runtimeLocation() throws -> RuntimeLocation {
        #if DEBUG
        let development = true
        // Explicit, validated synthetic UI sessions can exercise the failure
        // screen without touching real services, settings, or user files.
        if ProcessInfo.processInfo.environment["YT2ZH_UI_STARTUP_FAILURE"] == "1",
           let _ = try DevelopmentTestSession.current() {
            throw NSError(domain: "yt2zh.SyntheticStartupFailure", code: 42,
                          userInfo: [NSLocalizedDescriptionKey: "隔离测试：应用内运行环境不可用"])
        }
        #else
        let development = false
        #endif
        return try RuntimeLocator.resolve(resources: Bundle.main.resourceURL,
            environment: ProcessInfo.processInfo.environment, development: development)
    }

    // MARK: - spawn / 握手 / 健康检查

    private func spawn() {
        lock.lock()
        let blocked = shuttingDown
        lock.unlock()
        guard !blocked else { return }
        diagnostics?.record(event: "sidecar_start_requested")
        setState(.starting)
        let runtime: RuntimeLocation
        let testSession: DevelopmentTestSession?
        do {
            runtime = try runtimeProvider()
            diagnostics?.record(event: "runtime_check", fields: ["status": "pass", "runtime_mode": runtime.bundled ? "bundled" : "development"])
        } catch {
            diagnostics?.record(event: "sidecar_start_failed", fields: ["phase": "runtime", "reason": "runtime_unavailable", "error_code": String((error as NSError).code)])
            setState(.failed(error.localizedDescription))
            return
        }
        do {
            testSession = try testSessionProvider()
        } catch {
            diagnostics?.record(event: "sidecar_start_failed", fields: ["phase": "test_session", "reason": "test_session_invalid", "error_code": String((error as NSError).code)])
            setState(.failed(error.localizedDescription))
            return
        }

        let proc = Process()
        proc.executableURL = runtime.python
        // 契约：`python3 -m yt2zh.cli serve --port 0`（绑定 0 由系统分配端口）。
        // yt2zh 包以 pip 方式装进 venv site-packages，模块入口自带 __main__ 流程。
        proc.arguments = runtime.arguments + (testSession.map { ["--out", $0.jobs.path] } ?? [])

        var env = RuntimeLocator.childEnvironment(environmentProvider(),
            runtime: runtime, resources: Bundle.main.resourceURL, home: testSession?.home.path ?? NSHomeDirectory())
        onLogLine?(runtime.bundled ? "[app] 使用应用内运行环境" : "[app] 使用显式开发运行环境（不是独立发布包）")
        // Snapshot the configured endpoint and its scoped credential together.
        // Never inherit a shell credential after the user deletes the saved key.
        do {
            if testSession != nil {
                for service in ModelService.allCases {
                    env.removeValue(forKey: service.apiKeyEnvironmentKey)
                    env.removeValue(forKey: service.baseURLEnvironmentKey)
                }
                env.removeValue(forKey: ServiceCredentialStore.omlxCredentialErrorEnvironmentKey)
            } else {
                env = try ServiceCredentialStore.shared.childEnvironment(env)
            }
            if env[ServiceCredentialStore.omlxCredentialErrorEnvironmentKey] == "unavailable" {
                onLogLine?("[app] 外部 oMLX 凭据不可用；内置能力可继续，引用该凭据的外部请求将被阻止。")
                diagnostics?.record(event: "credentials_check", fields: ["status": "external_credentials_unavailable"])
            } else {
                diagnostics?.record(event: "credentials_check", fields: ["status": "pass"])
            }
        } catch {
            diagnostics?.record(event: "sidecar_start_failed", fields: ["phase": "credentials", "reason": "credentials_unavailable", "error_code": String((error as NSError).code)])
            setState(.failed(error.localizedDescription))
            return
        }
        // Runtime 资源预算由设置页写入 UserDefaults；每次 spawn 都重新读取，
        // 因此「应用并重启」无需修改命令行参数或持久化 sidecar 私有配置。
        if testSession == nil {
            for (key, value) in RuntimeSettings.environment() { env[key] = value }
        }
        if let session = testSession {
            do { try FileManager.default.createDirectory(at: session.home, withIntermediateDirectories: true) }
            catch {
                diagnostics?.record(event: "sidecar_start_failed", fields: ["phase": "test_session", "reason": "test_session_invalid", "error_code": String((error as NSError).code)])
                setState(.failed("无法创建隔离测试目录")); return
            }
            env["HOME"] = session.home.path
            env["YT2ZH_MOCK"] = "1"
            env.removeValue(forKey: "OMLX_API_KEY")
            env.removeValue(forKey: "OMLX_BASE_URL")
            env.removeValue(forKey: "LMSTUDIO_API_KEY")
            env.removeValue(forKey: "LMSTUDIO_BASE_URL")
            env.removeValue(forKey: ServiceCredentialStore.omlxCredentialErrorEnvironmentKey)
        }
        proc.environment = env

        let stdout = Pipe()
        let stderr = Pipe()
        proc.standardOutput = stdout
        proc.standardError = stderr

        lock.lock()
        guard !shuttingDown else { lock.unlock(); return }
        let oldReaders = [stdoutReader, stderrReader]
        stdoutReader = nil; stderrReader = nil
        let generation = UUID()
        processGeneration = generation
        diagnosticGeneration = generation
        endpoint = nil; token = nil
        process = proc
        lock.unlock()
        for reader in oldReaders { reader?.cancel() }

        proc.terminationHandler = { [weak self] p in
            self?.handleTermination(p)
        }

        do {
            try proc.run()
            diagnostics?.record(event: "sidecar_process_started", fields: ["phase": "spawn"])
        } catch {
            diagnostics?.record(event: "sidecar_spawn_failed", fields: ["phase": "spawn", "reason": "spawn_error", "error_code": String((error as NSError).code)])
            lock.lock(); process = nil; lock.unlock()
            scheduleRestart(reason: "spawn 失败: \(error.localizedDescription)")
            return
        }

        // Only the child owns the write ends after spawning. EOF must not wait
        // for the parent's retained Pipe/Process objects to be deallocated.
        try? stdout.fileHandleForWriting.close()
        try? stderr.fileHandleForWriting.close()

        // 握手看门狗：handshakeTimeout 秒内未收到握手首行 → 判定启动卡死，
        // 终止进程树，由 terminationHandler 统一走重启流程
        handshakeWatchdog?.cancel()
        let watchdog = Task.detached { [weak self] in
            try? await Task.sleep(for: .seconds(Self.handshakeTimeout))
            guard !Task.isCancelled, let self else { return }
            self.handleHandshakeTimeout(generation: generation)
        }
        lock.lock()
        let installWatchdog = processGeneration == generation && process === proc && !shuttingDown
        if installWatchdog { handshakeWatchdog = watchdog }
        lock.unlock()
        if !installWatchdog { watchdog.cancel() }
        // Install the watchdog before enabling reads so a fast handshake
        // cannot race its installation and leave an uncancelled timer behind.
        do {
            let out = try SidecarPipeReader(handle: stdout.fileHandleForReading,
                onLine: { [weak self] in self?.consumeStdoutLine($0, generation: generation) },
                onEOF: { [weak self] in self?.stdoutEnded(generation: generation) },
                onFailure: { [weak self] _ in self?.streamFailed(generation: generation, reason: "stdout 行读取失败或超出安全长度") })
            let err = try SidecarPipeReader(handle: stderr.fileHandleForReading,
                onLine: { [weak self] line in
                    guard let self else { return }
                    if self.acceptsProcessDiagnostics(generation) {
                        self.diagnostics?.recordProcessOutput(line, stream: "stderr")
                    }
                    guard self.isCurrent(generation) else { return }
                    self.onLogLine?("[sidecar:err] \(line)")
                }, onFailure: { [weak self] _ in self?.streamFailed(generation: generation, reason: "stderr 行读取失败或超出安全长度") })
            let accepted = lock.withLock { () -> Bool in
                guard processGeneration == generation, !shuttingDown, process === proc else { return false }
                stdoutReader = out; stderrReader = err; return true
            }
            if !accepted { out.cancel(); err.cancel() }
        } catch {
            streamFailed(generation: generation, reason: "无法建立 sidecar 管道读取器")
        }
    }

    /// 握手看门狗触发：超时未收到握手首行
    private func handleHandshakeTimeout(generation: UUID) {
        let proc = lock.withLock { () -> Process? in
            guard processGeneration == generation, endpoint == nil, !shuttingDown, let current = process else { return nil }
            processGeneration = UUID()
            return current
        }
        guard let proc else { return }
        diagnostics?.record(event: "sidecar_handshake_failed", fields: ["phase": "handshake", "reason": "timeout"])
        onLogLine?("[sidecar] \(Int(Self.handshakeTimeout))s 未收到握手首行，判定启动卡死，终止并重启")
        terminateProcessTree(proc)
    }

    private func isCurrent(_ generation: UUID, requiresProcess: Bool = false) -> Bool {
        lock.withLock {
            processGeneration == generation && !shuttingDown && (!requiresProcess || process != nil)
        }
    }

    private func acceptsProcessDiagnostics(_ generation: UUID) -> Bool {
        lock.withLock { diagnosticGeneration == generation && !shuttingDown }
    }

    private func streamFailed(generation: UUID, reason: String) {
        let proc = lock.withLock { () -> Process? in
            guard processGeneration == generation, !shuttingDown, let current = process else { return nil }
            processGeneration = UUID() // Reject queued lines/health before terminating.
            handshakeWatchdog?.cancel(); handshakeWatchdog = nil
            return current
        }
        guard let proc else { return }
        let failure: String
        switch reason {
        case "首行不是合法握手 JSON": failure = "invalid_handshake"
        case "stdout 已结束，但没有有效握手": failure = "eof_before_handshake"
        case "无法建立 sidecar 管道读取器": failure = "reader_setup_failed"
        default: failure = "line_read_failed"
        }
        diagnostics?.record(event: "sidecar_pipe_failed", fields: ["reason": failure])
        onLogLine?("[sidecar] \(reason)")
        terminateProcessTree(proc)
    }

    private func stdoutEnded(generation: UUID) {
        let incomplete = lock.withLock { processGeneration == generation && endpoint == nil && process != nil }
        if incomplete { streamFailed(generation: generation, reason: "stdout 已结束，但没有有效握手") }
    }

    /// stdout decoding is confined to its independent pipe queue; accepting a
    /// handshake additionally requires the originating process to remain current.
    private func consumeStdoutLine(_ line: String, generation: UUID) {
        let awaiting = lock.withLock { () -> Bool? in
            guard processGeneration == generation, !shuttingDown, process != nil else { return nil }
            return endpoint == nil
        }
        guard let awaiting else { return }
        if !awaiting {
            guard isCurrent(generation, requiresProcess: true) else { return }
            diagnostics?.recordProcessOutput(line, stream: "stdout")
            onLogLine?("[sidecar] \(line)"); return
        }
        guard let data = line.data(using: .utf8),
              let handshake = try? JSONDecoder().decode(Handshake.self, from: data),
              (1...65535).contains(handshake.port), !handshake.token.isEmpty,
              handshake.token.utf8.count <= 1024,
              !handshake.token.unicodeScalars.contains(where: { $0.value < 33 || $0.value == 127 }),
              let base = URL(string: "http://127.0.0.1:\(handshake.port)") else {
            streamFailed(generation: generation, reason: "首行不是合法握手 JSON"); return
        }
        let accepted = lock.withLock { () -> Bool in
            guard processGeneration == generation, !shuttingDown, process != nil, endpoint == nil else { return false }
            handshakeWatchdog?.cancel(); handshakeWatchdog = nil
            endpoint = base; token = handshake.token
            return true
        }
        guard accepted, isCurrent(generation, requiresProcess: true) else { return }
        diagnostics?.record(event: "sidecar_handshake_received", fields: ["phase": "handshake"])
        onHandshake?(base, handshake.token)
        let work = Task.detached { [weak self] in
            guard let self else { return }
            await self.pollHealth(baseURL: base, token: handshake.token, generation: generation)
        }
        let installed = lock.withLock { () -> Bool in
            guard processGeneration == generation, !shuttingDown, process != nil else { return false }
            healthTask = work; return true
        }
        if !installed { work.cancel() }
    }

    /// /health 轮询：握手后 HTTP 服务可能还要初始化，最多等 healthTimeout 秒
    private func pollHealth(baseURL: URL, token: String, generation: UUID) async {
        let deadline = Date().addingTimeInterval(Self.healthTimeout)
        diagnostics?.record(event: "sidecar_health_check", fields: ["phase": "health"])
        let session = URLSession(configuration: {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = 5
            return cfg
        }())
        defer { session.invalidateAndCancel() }

        while !Task.isCancelled && isCurrent(generation, requiresProcess: true) {
            var request = URLRequest(url: baseURL.appendingPathComponent("health"))
            request.setValue(token, forHTTPHeaderField: "X-YT2ZH-Token")
            let result: (Data, URLResponse)?
            if let healthTransport { result = try? await healthTransport(request) }
            else { result = try? await session.data(for: request) }
            guard !Task.isCancelled, isCurrent(generation, requiresProcess: true) else { return }
            if let (data, response) = result,
               let http = response as? HTTPURLResponse, http.statusCode == 200,
               let health = try? JSONDecoder().decode(HealthResponse.self, from: data), health.ok {
                // 就绪：重置重启计数，进入 running
                lock.withLock { if processGeneration == generation { restartAttempt = 0 } }
                setState(.running(port: baseURL.port ?? 0), generation: generation)
                return
            }
            if Date() > deadline {
                diagnostics?.record(event: "sidecar_start_failed", fields: ["phase": "health", "reason": "timeout"])
                // 超时：终止进程，由 terminationHandler 统一走重启流程
                onLogLine?("[sidecar] 健康检查超时（\(Int(Self.healthTimeout))s），将重启")
                let proc = lock.withLock { processGeneration == generation && !shuttingDown ? process : nil }
                if let proc { terminateProcessTree(proc) }
                return
            }
            try? await Task.sleep(for: .seconds(1))
        }
    }

    // MARK: - 崩溃自动重启（指数退避）

    private func handleTermination(_ proc: Process) {
        lock.lock()
        // 只处理当前进程的退出事件
        guard proc === process else { lock.unlock(); return }
        process = nil
        let terminating = shuttingDown
        let explicitRestart = restartRequested && !terminating
        let intentional = intentionalStop
        if explicitRestart {
            restartRequested = false
            intentionalStop = false
            restartAttempt = 0
        }
        handshakeWatchdog?.cancel()
        handshakeWatchdog = nil
        let oldHealth = healthTask
        healthTask = nil
        lock.unlock()

        // Readers drain buffered exit diagnostics through EOF. The next spawn
        // cancels them and changes generation before enabling new readers.
        oldHealth?.cancel()
        diagnostics?.record(event: "sidecar_terminated", fields: [proc.terminationReason == .uncaughtSignal ? "signal" : "exit_code": String(proc.terminationStatus)])

        if terminating {
            setState(.stopped)
            return
        }
        if explicitRestart {
            onLogLine?("[sidecar] 应用 Runtime 配置，正在重启")
            spawn()
            return
        }
        if intentional {
            setState(.stopped)
            return
        }
        scheduleRestart(reason: "sidecar 意外退出（code=\(proc.terminationStatus)）")
    }

    private func scheduleRestart(reason: String) {
        lock.lock()
        let intentional = intentionalStop || shuttingDown
        restartAttempt += 1
        let attempt = restartAttempt
        lock.unlock()

        guard !intentional else { setState(.stopped); return }

        guard attempt <= Self.maxRestartAttempts else {
            setState(.failed("连续 \(Self.maxRestartAttempts) 次重启失败：\(reason)"))
            return
        }

        // 指数退避：2, 4, 8, 16, 32s（封顶 32s）
        let delay = min(pow(2.0, Double(attempt)), 32.0)
        diagnostics?.record(event: "sidecar_retry_scheduled", fields: ["attempt": String(attempt), "duration_ms": String(Int(delay * 1000))])
        onLogLine?("[sidecar] \(reason)，\(Int(delay))s 后第 \(attempt) 次重启")
        setState(.restarting(attempt: attempt, nextDelay: delay))

        restartTask?.cancel()
        restartTask = Task.detached { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            self?.spawn()
        }
    }

    // MARK: - 进程树清理（ffmpeg / yt-dlp / deno 等孙进程）

    /// 递归收集 pid 的全部子孙进程 PID。
    /// 方案权衡：sysctl(KERN_PROC_ALL) 无子进程开销，但需手写 kinfo_proc 内存解析，
    /// 代码量大且结构随 macOS 版本变化；/usr/bin/pgrep 是 macOS 基础系统组件、输出易解析，
    /// 代价只是每次 fork 一个小工具进程（仅在退出/重启路径调用，开销可忽略）。
    /// 注意：pgrep -P 只列直接子进程，必须递归才能覆盖孙进程（如 yt-dlp 再 spawn ffmpeg）。
    private func descendantPIDs(of pid: pid_t) -> [pid_t] {
        let pgrep = Process()
        pgrep.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        pgrep.arguments = ["-P", String(pid)]
        let pipe = Pipe()
        pgrep.standardOutput = pipe
        pgrep.standardError = FileHandle.nullDevice
        do {
            try pgrep.run()
        } catch {
            return []
        }
        // pgrep 无匹配时退出码为 1，输出为空 —— 属正常路径，不视为错误
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        pgrep.waitUntilExit()
        guard let output = String(data: data, encoding: .utf8) else { return [] }
        var result: [pid_t] = []
        for line in output.split(separator: "\n") {
            guard let child = pid_t(line.trimmingCharacters(in: .whitespacesAndNewlines)) else { continue }
            result.append(contentsOf: descendantPIDs(of: child)) // 先递归孙进程
            result.append(child)
        }
        return result
    }

    /// SIGTERM 整棵进程树。顺序约束：必须在父进程存活时先收集子孙 PID
    /// （父进程死后子孙被 launchd 收养，pp 关系断裂，pgrep -P 失效）。
    /// 已知盲区：收集与发信号之间存在新子孙诞生的极小窗口，退出路径可接受。
    private func terminateProcessTree(_ proc: Process) {
        guard proc.isRunning else { return }
        let descendants = descendantPIDs(of: proc.processIdentifier)
        proc.terminate() // 对父进程即 SIGTERM
        for child in descendants where kill(child, 0) == 0 {
            kill(child, SIGTERM)
        }
    }

    private func setState(_ newState: SidecarState, generation: UUID? = nil) {
        lock.lock()
        if let generation, processGeneration != generation || shuttingDown || process == nil { lock.unlock(); return }
        _state = newState
        lock.unlock()
        switch newState {
        case .running: diagnostics?.record(event: "sidecar_ready", fields: ["status": "running"])
        case .failed: diagnostics?.record(event: "sidecar_start_failed", fields: ["status": "failed"])
        case .stopped: diagnostics?.record(event: "sidecar_stopped", fields: ["status": "stopped"])
        default: break
        }
        onStateChange?(newState)
    }
}
