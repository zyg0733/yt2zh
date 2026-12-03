import Foundation
import Darwin

/// oMLX credentials live only in the App's private file. LM Studio is always
/// unauthenticated. Old credential preferences and Keychain are never consulted.
final class ServiceCredentialStore: @unchecked Sendable {
    static let shared = ServiceCredentialStore()
    static let omlxCredentialErrorEnvironmentKey = "YT2ZH_CREDENTIAL_ERROR_OMLX"

    enum State: Equatable, Sendable {
        case notLoaded, ready, missing, loading, unavailable, notRequired
    }
    enum AccessError: Error, LocalizedError {
        case isolated, notRequired, fileUnavailable, loading, superseded
        var errorDescription: String? {
            switch self {
            case .isolated: return "隔离开发会话不能访问真实密钥设置。"
            case .notRequired: return "LM Studio 无需 API Key，不能为其保存或删除密钥。"
            case .fileUnavailable: return "App 密钥文件不可用或上次保存未确认；请删除已保存密钥后重新保存。"
            case .loading: return "正在读取或保存 oMLX 密钥，请稍后再试。"
            case .superseded: return "服务地址或密钥设置已变更，本次结果未应用。"
            }
        }
    }
    private struct Context {
        let service: ModelService
        let endpoint: OmlxEndpoint
        let revision: Int
    }
    private let preferences: UserDefaults?
    private let session: CredentialSessionCache
    private let privateStoreFactory: (() throws -> AppPrivateCredentialStore)?
    private let isolated: @Sendable () -> Bool
    private let lock = NSRecursiveLock()
    private let fileLock = NSLock()
    private var revisions: [ModelService: Int] = [:]

    init(preferences: UserDefaults? = .standard, session: CredentialSessionCache = CredentialSessionCache(),
         privateStoreFactory: (() throws -> AppPrivateCredentialStore)? = nil,
         isolated: @escaping @Sendable () -> Bool = { DevelopmentTestSession.isRequested }) {
        self.preferences = preferences; self.session = session
        self.privateStoreFactory = privateStoreFactory; self.isolated = isolated
    }

    private func checkIsolation() throws { if isolated() { throw AccessError.isolated } }
    func revision(for service: ModelService) throws -> Int {
        try checkIsolation()
        lock.lock(); defer { lock.unlock() }
        return revisions[service, default: 0]
    }
    private func context(for service: ModelService, endpoint: String?) throws -> Context {
        try checkIsolation()
        lock.lock(); defer { lock.unlock() }
        let raw = endpoint ?? preferences?.string(forKey: service.baseURLDefaultsKey) ?? service.defaultBaseURL
        return Context(service: service, endpoint: try service.resolve(raw), revision: revisions[service, default: 0])
    }
    private func requireCurrent(_ context: Context) throws {
        lock.lock(); defer { lock.unlock() }
        guard revisions[context.service, default: 0] == context.revision else { throw AccessError.superseded }
    }
    private func invalidateLocked(_ service: ModelService) -> Int {
        revisions[service, default: 0] += 1
        if service == .omlx { session.invalidate(service: service.rawValue) }
        return revisions[service, default: 0]
    }
    @discardableResult func invalidate(for service: ModelService) throws -> Int {
        try checkIsolation()
        lock.lock(); defer { lock.unlock() }
        return invalidateLocked(service)
    }
    private func beginAction(for service: ModelService, endpoint: String) throws -> Context {
        guard service == .omlx else { throw AccessError.notRequired }
        try checkIsolation()
        lock.lock(); defer { lock.unlock() }
        let validated = try service.resolve(endpoint)
        return Context(service: service, endpoint: validated, revision: invalidateLocked(service))
    }

    func state(for service: ModelService, endpoint: String) throws -> State {
        guard service == .omlx else { return .notRequired }
        let context = try context(for: service, endpoint: endpoint)
        switch session.state(service: service.rawValue, origin: context.endpoint.origin) {
        case .notLoaded: return .notLoaded
        case .authorized: return .ready
        case .missing: return .missing
        case .authorizing: return .loading
        case .authorizationRequired: return .unavailable
        }
    }

    func cachedAPIKey(for service: ModelService, endpoint: String? = nil) throws -> String? {
        // No credential preferences, cache or file access for LM Studio.
        guard service == .omlx else { return nil }
        let context = try context(for: service, endpoint: endpoint)
        fileLock.lock(); defer { fileLock.unlock() }
        if session.state(service: service.rawValue, origin: context.endpoint.origin) == .notLoaded {
            do {
                _ = try session.authorize(service: service.rawValue, origin: context.endpoint.origin) {
                    try requireCurrent(context)
                    let store = try privateStore(forWrite: false)
                    try requireCurrent(context)
                    return try store.load(service: service.rawValue, origin: context.endpoint.origin)
                }
            } catch CredentialSessionCache.SessionError.authorizationInProgress { throw AccessError.loading
            } catch CredentialSessionCache.SessionError.superseded { throw AccessError.superseded
            } catch AccessError.superseded { throw AccessError.superseded
            } catch { throw AccessError.fileUnavailable }
        }
        try requireCurrent(context)
        switch session.state(service: service.rawValue, origin: context.endpoint.origin) {
        case .authorized, .missing:
            return try session.cachedKey(service: service.rawValue, origin: context.endpoint.origin)
        case .authorizing: throw AccessError.loading
        case .authorizationRequired, .notLoaded: throw AccessError.fileUnavailable
        }
    }

    @discardableResult func save(_ raw: String, for service: ModelService, endpoint: String) throws -> Int {
        guard service == .omlx else { throw AccessError.notRequired }
        try checkIsolation()
        let key = try OmlxCredentialPolicy.normalizedKey(raw)
        let context = try beginAction(for: service, endpoint: endpoint)
        _ = try session.authorize(service: service.rawValue, origin: context.endpoint.origin) {
            fileLock.lock(); defer { fileLock.unlock() }
            try requireCurrent(context)
            do {
                let store = try privateStore(forWrite: true)
                try requireCurrent(context)
                try store.save(key, service: service.rawValue, origin: context.endpoint.origin)
            } catch AccessError.superseded { throw AccessError.superseded
            } catch { throw AccessError.fileUnavailable }
            try requireCurrent(context)
            return key
        }
        try requireCurrent(context)
        return context.revision
    }

    @discardableResult func delete(for service: ModelService, endpoint: String) throws -> Int {
        let context = try beginAction(for: service, endpoint: endpoint)
        _ = try session.authorize(service: service.rawValue, origin: context.endpoint.origin) {
            fileLock.lock(); defer { fileLock.unlock() }
            try requireCurrent(context)
            do {
                let store = try privateStore(forWrite: false)
                try requireCurrent(context)
                try store.delete(service: service.rawValue)
            } catch AccessError.superseded { throw AccessError.superseded
            } catch { throw AccessError.fileUnavailable }
            try requireCurrent(context)
            return nil
        }
        try requireCurrent(context)
        return context.revision
    }

    func childEnvironment(_ inherited: [String: String], omlxEndpoint: String? = nil,
                          lmstudioEndpoint: String? = nil) throws -> [String: String] {
        var environment = inherited
        environment.removeValue(forKey: Self.omlxCredentialErrorEnvironmentKey)
        for service in ModelService.allCases {
            environment.removeValue(forKey: service.apiKeyEnvironmentKey)
            environment.removeValue(forKey: service.baseURLEnvironmentKey)
        }
        guard !isolated() else { return environment }
        let contexts = try [context(for: .omlx, endpoint: omlxEndpoint), context(for: .lmstudio, endpoint: lmstudioEndpoint)]
        for context in contexts {
            environment[context.service.baseURLEnvironmentKey] = context.endpoint.canonicalBaseURL
            if context.service == .omlx {
                do {
                    if let key = try cachedAPIKey(for: .omlx, endpoint: context.endpoint.canonicalBaseURL) {
                        environment[context.service.apiKeyEnvironmentKey] = key
                    }
                } catch AccessError.fileUnavailable {
                    // Native audio does not depend on this external secret.
                    // External requests referencing it must explicitly fail.
                    environment[Self.omlxCredentialErrorEnvironmentKey] = "unavailable"
                }
            }
        }
        // Security errors do not downgrade to anonymous inference. Reject mixed
        // snapshots if either service changed while the file was being read.
        lock.lock(); defer { lock.unlock() }
        for context in contexts { try requireCurrent(context) }
        return environment
    }

    private func privateStore(forWrite: Bool) throws -> AppPrivateCredentialStore {
        try checkIsolation()
        if let privateStoreFactory { return try privateStoreFactory() }
        guard let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {
            throw AccessError.fileUnavailable
        }
        if forWrite {
            let parent = open(support.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
            guard parent >= 0 else { throw AccessError.fileUnavailable }
            defer { close(parent) }
            if mkdirat(parent, "yt2zh", 0o700) != 0, errno != EEXIST { throw AccessError.fileUnavailable }
            let app = openat(parent, "yt2zh", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
            guard app >= 0 else { throw AccessError.fileUnavailable }
            defer { close(app) }
            var info = stat()
            guard fstat(app, &info) == 0, info.st_uid == getuid(), (info.st_mode & S_IFMT) == S_IFDIR else {
                throw AccessError.fileUnavailable
            }
        }
        return AppPrivateCredentialStore(directory: support.appendingPathComponent("yt2zh/credentials", isDirectory: true))
    }
}
