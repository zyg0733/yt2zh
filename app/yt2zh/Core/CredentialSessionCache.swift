import Foundation

/// Process-local credential snapshot shared by probes and runtime launches.
/// The file loader runs once per scope; subsequent consumers share its result.
/// Failed reads remain blocked until an explicit settings change invalidates them.
final class CredentialSessionCache: @unchecked Sendable {
    enum State: Equatable, Sendable {
        case notLoaded, authorized, missing, authorizationRequired, authorizing
    }

    enum SessionError: Error, LocalizedError {
        case authorizationRequired, authorizationInProgress, superseded
        var errorDescription: String? {
            switch self {
            case .authorizationRequired:
                return "密钥尚未就绪，请在服务设置中重新保存。"
            case .authorizationInProgress:
                return "正在读取密钥，请等待本次操作结束。"
            case .superseded:
                return "密钥设置已变更，本次读取结果未应用。"
            }
        }
    }

    private struct Scope: Hashable { let service: String; let origin: String }
    private enum Entry {
        case key(String), missing, authorizationRequired, authorizing(UUID)
    }
    private let lock = NSLock()
    private var entries: [Scope: Entry] = [:]
    private var deletedServices: Set<String> = []

    func state(service: String, origin: String) -> State {
        lock.lock(); defer { lock.unlock() }
        switch entries[Scope(service: service, origin: origin)] {
        case .key: return .authorized
        case .missing: return .missing
        case .authorizationRequired: return .authorizationRequired
        case .authorizing: return .authorizing
        case nil: return deletedServices.contains(service) ? .missing : .notLoaded
        }
    }

    func cachedKey(service: String, origin: String) throws -> String? {
        lock.lock(); defer { lock.unlock() }
        switch entries[Scope(service: service, origin: origin)] {
        case .key(let value): return value
        case .missing: return nil
        case .authorizing: throw SessionError.authorizationInProgress
        case .authorizationRequired: throw SessionError.authorizationRequired
        case nil:
            if deletedServices.contains(service) { return nil }
            throw SessionError.authorizationRequired
        }
    }

    /// The loader executes outside the lock. A token prevents a late read from
    /// replacing a concurrent save/delete/endpoint invalidation.
    func authorize(service: String, origin: String, loader: () throws -> String?) throws -> String? {
        let scope = Scope(service: service, origin: origin)
        let token = UUID()
        lock.lock()
        if case .authorizing = entries[scope] {
            lock.unlock(); throw SessionError.authorizationInProgress
        }
        entries[scope] = .authorizing(token)
        lock.unlock()
        do {
            let value = try loader()
            lock.lock()
            guard case .authorizing(let active) = entries[scope], active == token else {
                lock.unlock(); throw SessionError.superseded
            }
            entries[scope] = value.map(Entry.key) ?? .missing
            lock.unlock()
            return value
        } catch {
            lock.lock()
            if case .authorizing(let active) = entries[scope], active == token {
                entries[scope] = .authorizationRequired
            }
            lock.unlock()
            throw error
        }
    }

    func rememberSaved(_ value: String, service: String, origin: String) {
        lock.lock(); defer { lock.unlock() }
        removeEntries(for: service)
        entries[Scope(service: service, origin: origin)] = .key(value)
    }

    func rememberDeleted(service: String) {
        lock.lock(); defer { lock.unlock() }
        removeEntries(for: service)
        deletedServices.insert(service)
    }

    func invalidate(service: String) {
        lock.lock(); defer { lock.unlock() }
        removeEntries(for: service)
    }

    private func removeEntries(for service: String) {
        entries = entries.filter { $0.key.service != service }
        deletedServices.remove(service)
    }
}
