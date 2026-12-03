//
//  OmlxMonitor.swift
//  yt2zh
//
//  oMLX 服务联动：轮询 <effectiveBaseURL>/models 判定服务状态，
//  未运行时可一键 `omlx start`（定位 ~/.omlx/bin/omlx 或 PATH 中的 omlx；
//  未安装则打开 https://omlx.ai 安装页），或打开 Web 管理面板。
//
//  生命周期：由 JobStore 持有并在 bootstrap 时 start()；轮询间隔 pollInterval。
//  oMLX 默认免密；若用户在设置中保存了 API Key，则探测请求同样携带
//  Authorization: Bearer（仅直连 oMLX 探测使用）。
//

import Foundation
import AppKit
import Combine

final class OmlxProbeRedirectPolicy: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

/// oMLX 端点设置的 UserDefaults 存取约定（v2 §1）：
/// SettingsView 写入；NewJobView 创建任务时读取并填入 JobOptions.omlxBaseURL；
/// OmlxMonitor 探测同一端点（S10：不再硬编码 localhost:8000）。
/// 定义在 Service 层而非 SettingsView，避免 Service → View 的反向依赖。
/// Base URL is nonsecret; credential storage is selected per service.
enum OmlxSettings {
    static let baseURLDefaultsKey = "omlx_base_url"
    static let defaultBaseURL = OmlxEndpointPolicy.defaultBaseURL

    /// 当前生效的 base URL（未设置/留空时回退默认端点）
    static var effectiveBaseURL: String {
        let stored = UserDefaults.standard.string(forKey: baseURLDefaultsKey)?
            .trimmingCharacters(in: .whitespaces) ?? ""
        return stored.isEmpty ? defaultBaseURL : stored
    }
}

enum LmstudioSettings {
    static let baseURLDefaultsKey = ModelService.lmstudio.baseURLDefaultsKey
    static let defaultBaseURL = ModelService.lmstudio.defaultBaseURL
    static var effectiveBaseURL: String { ModelService.lmstudio.effectiveBaseURL }
}

@MainActor
final class OmlxMonitor: ObservableObject {
    let service: ModelService

    enum State: Equatable, Sendable {
        /// 尚未完成首次探测
        case checking
        /// 服务运行中（当前模型清单数；不推断驻留）
        case running(modelCount: Int)
        /// 探测失败（服务未运行或端口被非 oMLX 服务占用）
        case stopped
        /// 已发出 `omlx start`，等待服务起来
        case starting
    }

    enum ProbeIntent: Equatable, Sendable { case manual, background }
    enum ProbeOutcome: Equatable, Sendable {
        case connected(endpoint: String, modelCount: Int)
        case failed(message: String)
        case superseded, canceled, isolated
    }

    @Published private(set) var state: State = .checking
    /// 最近一次操作或探测错误（UI 提示用）
    @Published private(set) var lastError: String?
    @Published private var observedModelIDs: [String] = []
    private var inventoryEndpoint: String?
    var modelIDs: [String] {
        guard !isolated() else { return [] }
        guard inventoryEndpoint == (try? service.resolve(endpointProvider()).canonicalBaseURL) else { return [] }
        return observedModelIDs
    }
    var effectiveBaseURL: String { isolated() ? service.defaultBaseURL : endpointProvider() }

    /// 探测目标：设置页配置的 oMLX base URL（UserDefaults，OmlxSettings.effectiveBaseURL，
    /// 形如 "http://localhost:8000/v1"）；硬编码 localhost:8000 仅作为缺省默认值
    static var baseURL: URL? { try? OmlxEndpointPolicy.resolve(OmlxSettings.effectiveBaseURL).baseURL }
    /// 管理面板地址保持代理挂载路径，剥掉最后的 /v1 再补 /admin。
    static var adminURL: URL? { try? OmlxEndpointPolicy.resolve(OmlxSettings.effectiveBaseURL).adminURL }
    static let installURL = URL(string: "https://omlx.ai")!

    private static let pollInterval: Duration = .seconds(10)
    private static let probeTimeout: TimeInterval = 3

    private var pollTask: Task<Void, Never>?
    private var bootWatchTask: Task<Void, Never>?
    private var probeTask: Task<ProbeOutcome, Never>?
    private var probeTaskEndpoint: String?
    private var probeTaskSettings: Int?
    private var probeGeneration = 0
    private var settingsGeneration = 0
    private var bootGeneration = 0
    private let endpointProvider: @MainActor () -> String
    private let credentialProvider: @MainActor (String) throws -> String?
    private let transport: @MainActor (URLRequest) async throws -> (Data, URLResponse)
    private let isolated: @MainActor () -> Bool
    private let launchServer: @MainActor () throws -> Bool
    private let openURL: @MainActor (URL) -> Void

    /// Defaults use the real service. Behavior tests inject only dependencies,
    /// and compile this production monitor unchanged against synthetic replies.
    init(service: ModelService = .omlx,
         endpointProvider: (@MainActor () -> String)? = nil,
         credentialProvider: (@MainActor (String) throws -> String?)? = nil,
         credentialStore: ServiceCredentialStore = .shared,
         transport: (@MainActor (URLRequest) async throws -> (Data, URLResponse))? = nil,
         isolated: @escaping @MainActor () -> Bool = { DevelopmentTestSession.isRequested },
         launchServer: (@MainActor () throws -> Bool)? = nil,
         openURL: @escaping @MainActor (URL) -> Void = { NSWorkspace.shared.open($0) }) {
        self.service = service
        self.endpointProvider = endpointProvider ?? { service.effectiveBaseURL }
        self.credentialProvider = credentialProvider ?? { try credentialStore.cachedAPIKey(for: service, endpoint: $0) }
        self.isolated = isolated
        self.openURL = openURL
        self.transport = transport ?? { request in
            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = Self.probeTimeout
            cfg.timeoutIntervalForResource = Self.probeTimeout
            let session = URLSession(configuration: cfg, delegate: OmlxProbeRedirectPolicy(), delegateQueue: nil)
            defer { session.invalidateAndCancel() }
            return try await session.data(for: request)
        }
        self.launchServer = launchServer ?? {
            guard let binary = Self.resolveOmlxBinary() else { return false }
            let proc = Process()
            proc.executableURL = binary
            proc.arguments = ["start"]
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
            try proc.run()
            return true
        }
    }

    // MARK: - 生命周期

    /// 开始轮询（幂等）
    func start() {
        guard !isolated(), pollTask == nil else { return }
        pollTask = Task { [weak self] in
            await self?.pollLoop()
        }
    }

    func stop() {
        pollTask?.cancel()
        pollTask = nil
        bootWatchTask?.cancel()
        bootWatchTask = nil
        invalidateProbe()
        bootGeneration += 1
        state = .checking
        lastError = nil
    }

    /// Called after an explicit endpoint or credential apply. Old work must not
    /// describe the new settings, even when the endpoint string did not change.
    func settingsDidChange() {
        settingsGeneration += 1
        bootGeneration += 1
        bootWatchTask?.cancel(); bootWatchTask = nil
        invalidateProbe()
        state = .checking; lastError = nil
        if pollTask != nil, !isolated() {
            pollTask?.cancel()
            pollTask = Task { [weak self] in await self?.pollLoop() }
        }
    }

    private func invalidateProbe() {
        probeGeneration += 1
        probeTask?.cancel(); probeTask = nil
        probeTaskEndpoint = nil; probeTaskSettings = nil
        observedModelIDs = []; inventoryEndpoint = nil
    }

    private func pollLoop() async {
        while !Task.isCancelled {
            await probe(intent: .background)
            try? await Task.sleep(for: Self.pollInterval)
        }
    }

    // MARK: - 探测

    /// A manual check starts its own request and awaits that request's outcome.
    /// Background polls may join current work but never interrupt a manual check.
    /// Connected means a valid model inventory, not successful inference.
    @discardableResult func probe(intent: ProbeIntent = .manual) async -> ProbeOutcome {
        guard !Task.isCancelled else { return .canceled }
        guard !isolated() else { stop(); return .isolated }
        let endpoint: OmlxEndpoint
        do { endpoint = try service.resolve(endpointProvider()) }
        catch {
            guard !isolated() else { stop(); return .isolated }
            guard !Task.isCancelled else { return .canceled }
            invalidateProbe()
            let message = error.localizedDescription
            probeFailed(message)
            return .failed(message: message)
        }
        if intent == .background, let current = probeTask,
           probeTaskSettings == settingsGeneration, probeTaskEndpoint == endpoint.canonicalBaseURL {
            let generation = probeGeneration, settings = settingsGeneration
            let outcome = await current.value
            if let invalidated = invalidatedOutcome(generation: generation, settings: settings, endpoint: endpoint) { return invalidated }
            return outcome
        }
        invalidateProbe()
        let generation = probeGeneration
        let settings = settingsGeneration
        var request: URLRequest
        do {
            request = URLRequest(url: endpoint.baseURL.appendingPathComponent("models"))
            request.timeoutInterval = Self.probeTimeout
            request.setValue("application/json", forHTTPHeaderField: "Accept")
            if service == .omlx, let key = try credentialProvider(endpoint.canonicalBaseURL) {
                request.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
            }
        } catch {
            if let outcome = invalidatedOutcome(generation: generation, settings: settings, endpoint: endpoint) { return outcome }
            let message = error.localizedDescription
            probeFailed(message)
            return .failed(message: message)
        }
        if let outcome = invalidatedOutcome(generation: generation, settings: settings, endpoint: endpoint) { return outcome }
        let work = Task { @MainActor [weak self] () -> ProbeOutcome in
            guard let self else { return .canceled }
            do {
                let (data, response) = try await self.transport(request)
                if let outcome = self.invalidatedOutcome(generation: generation, settings: settings, endpoint: endpoint) { return outcome }
                guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
                    let status = (response as? HTTPURLResponse)?.statusCode
                    let message = status == 401 || status == 403
                        ? (self.service == .lmstudio
                            ? "LM Studio 鉴权失败；此连接不发送 API Key，请检查服务的访问设置。"
                            : "oMLX 鉴权失败，请在设置中保存该服务的 API Key。")
                        : "\(self.service.displayName) 未返回成功响应。"
                    self.probeFailed(message)
                    return .failed(message: message)
                }
                guard data.count <= 2 * 1024 * 1024 else { throw URLError(.dataLengthExceedsMaximum) }
                let inventory = try JSONDecoder().decode(OmlxModelInventory.self, from: data)
                guard inventory.isSupported else { throw URLError(.cannotParseResponse) }
                self.observedModelIDs = Array(Set(inventory.data.map(\.id))).sorted()
                self.inventoryEndpoint = endpoint.canonicalBaseURL
                self.state = .running(modelCount: inventory.modelCount)
                self.lastError = nil
                return .connected(endpoint: endpoint.canonicalBaseURL, modelCount: inventory.modelCount)
            } catch {
                if let outcome = self.invalidatedOutcome(generation: generation, settings: settings, endpoint: endpoint) { return outcome }
                if RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) { return .canceled }
                let message = (error as? URLError)?.code == .timedOut
                    ? "\(self.service.displayName) 连接检查超时，请确认服务地址及运行状态后重试。"
                    : "\(self.service.displayName) 连接检查失败：\(error.localizedDescription)"
                self.probeFailed(message)
                return .failed(message: message)
            }
        }
        probeTask = work
        probeTaskEndpoint = endpoint.canonicalBaseURL; probeTaskSettings = settings
        let outcome: ProbeOutcome
        if intent == .manual {
            outcome = await withTaskCancellationHandler(operation: { await work.value }, onCancel: { work.cancel() })
        } else { outcome = await work.value }
        if probeGeneration == generation {
            probeTask = nil; probeTaskEndpoint = nil; probeTaskSettings = nil
        }
        if let invalidated = invalidatedOutcome(generation: generation, settings: settings, endpoint: endpoint) { return invalidated }
        return outcome
    }

    private func invalidatedOutcome(generation: Int, settings: Int, endpoint: OmlxEndpoint) -> ProbeOutcome? {
        if isolated() { return .isolated }
        guard generation == probeGeneration, settings == settingsGeneration,
              (try? service.resolve(endpointProvider()).canonicalBaseURL) == endpoint.canonicalBaseURL else { return .superseded }
        return Task.isCancelled ? .canceled : nil
    }

    private func probeFailed(_ message: String) {
        if state != .starting { state = .stopped }
        lastError = message
    }

    // MARK: - 操作

    /// 「启动 oMLX」：定位可执行文件并跑 `omlx start`；未安装则打开安装页。
    func startServer() {
        guard !isolated(), state != .starting else { return }
        guard service == .omlx else {
            lastError = "请在 LM Studio 中手动启动文本服务。"
            return
        }
        if case .running = state { return }
        do {
            let endpoint = try OmlxEndpointPolicy.resolve(endpointProvider())
            guard endpoint.canStartLocalServer else {
                lastError = "当前端点不是本机默认安装，请检查连接或打开该服务面板。"
                return
            }
            guard try launchServer() else {
                openURL(Self.installURL)
                lastError = "未检测到 oMLX，已打开安装页（装好后回来点「启动」）"
                return
            }
        } catch {
            lastError = "omlx start 启动失败：\(error.localizedDescription)"
            return
        }
        invalidateProbe()
        lastError = nil
        state = .starting
        // 服务起來可能需要加载模型，启动后 30s 内每 2s 探测一次收敛状态
        bootWatchTask?.cancel()
        bootGeneration += 1
        let boot = bootGeneration
        bootWatchTask = Task { [weak self] in
            for _ in 0..<15 {
                try? await Task.sleep(for: .seconds(2))
                guard !Task.isCancelled, let self, self.bootGeneration == boot else { return }
                await self.probe(intent: .background)
                guard !Task.isCancelled, self.bootGeneration == boot else { return }
                if case .running = self.state { return }
            }
            guard let self, !Task.isCancelled, self.bootGeneration == boot else { return }
            self.state = .stopped
            self.lastError = "启动后仍未在 30 秒内连接到 oMLX，请检查服务日志后重试。"
            self.bootWatchTask = nil
        }
    }

    /// 「打开 oMLX 面板」
    func openAdmin() {
        guard !isolated() else { return }
        guard service == .omlx else { return }
        do { openURL(try OmlxEndpointPolicy.resolve(endpointProvider()).adminURL) }
        catch { lastError = error.localizedDescription }
    }

    // MARK: - 可执行文件定位

    /// 搜索顺序：~/.omlx/bin/omlx → `which omlx`（PATH 回退）
    private static func resolveOmlxBinary() -> URL? {
        let fm = FileManager.default
        let homeBin = NSHomeDirectory() + "/.omlx/bin/omlx"
        if fm.isExecutableFile(atPath: homeBin) {
            return URL(fileURLWithPath: homeBin)
        }
        // PATH 回退：GUI App 的 PATH 通常不含 Homebrew 路径，补常见前缀
        let which = Process()
        which.executableURL = URL(fileURLWithPath: "/usr/bin/which")
        which.arguments = ["omlx"]
        let pipe = Pipe()
        which.standardOutput = pipe
        which.standardError = FileHandle.nullDevice
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = (env["PATH"] ?? "") + ":/opt/homebrew/bin:/usr/local/bin"
        which.environment = env
        do {
            try which.run()
        } catch {
            return nil
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        which.waitUntilExit()
        guard which.terminationStatus == 0,
              let output = String(data: data, encoding: .utf8),
              let path = output.split(separator: "\n").first.map({ String($0).trimmingCharacters(in: .whitespaces) }),
              fm.isExecutableFile(atPath: path) else { return nil }
        return URL(fileURLWithPath: path)
    }
}
