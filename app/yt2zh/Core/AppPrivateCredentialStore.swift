import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// User-selected local plaintext storage. It never reads Keychain, migrates
/// credentials, or repairs permissions on an existing filesystem object.
struct AppPrivateCredentialStore: Sendable {
    enum StoreError: Error, LocalizedError {
        case invalidService, invalidOrigin, invalidKey, unsafePath, invalidRecord, unavailable, persistenceUncertain
        var errorDescription: String? {
            switch self {
            case .invalidService: return "私有凭据的服务标识无效。"
            case .invalidOrigin: return "私有凭据需要有效的服务来源地址。"
            case .invalidKey: return "API Key 无效，请重新输入。"
            case .unsafePath: return "App 私有凭据目录或文件的类型、所有者或权限不安全，未继续操作。"
            case .invalidRecord: return "App 私有凭据文件无效，请先删除当前方式的密钥，再重新保存。"
            case .unavailable: return "无法安全读写 App 私有凭据，请稍后重试。"
            case .persistenceUncertain: return "凭据文件操作已提交，但无法确认持久化；请重新读取后检查。"
            }
        }
    }

    private static let maximumRecordBytes = 16 * 1024
    private let directory: URL

    init(directory: URL) { self.directory = directory }

    func load(service: String, origin: String) throws -> String? {
        let name = try filename(service)
        let requestedOrigin = try canonicalOrigin(origin)
        guard let handle = try openDirectory(create: false) else { return nil }
        defer { handle.close() }
        try lock(handle, exclusive: false)
        guard let saved = try readRecord(handle, name: name, service: service) else { return nil }
        return saved.record.origin == requestedOrigin ? saved.record.key : nil
    }

    func save(_ key: String, service: String, origin: String) throws {
        let name = try filename(service)
        let requestedOrigin = try canonicalOrigin(origin)
        let value = try normalizedKey(key)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let data = try encoder.encode(Record(schema: 1, service: service, origin: requestedOrigin, key: value))
        guard data.count <= Self.maximumRecordBytes else { throw StoreError.invalidKey }
        guard let handle = try openDirectory(create: true) else { throw StoreError.unavailable }
        defer { handle.close() }
        try lock(handle, exclusive: true)
        let previous = try readRecord(handle, name: name, service: service)
        let temporary = ".\(service)-\(UUID().uuidString.lowercased()).tmp"
        let fd = openat(handle.fd, temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, mode_t(0o600))
        guard fd >= 0 else { throw StoreError.unavailable }
        var published = false
        var created = stat()
        let identified = fstat(fd, &created) == 0
        defer {
            if !published, identified, let current = try? fileStat(handle.fd, name: temporary),
               current.st_dev == created.st_dev, current.st_ino == created.st_ino {
                _ = unlinkat(handle.fd, temporary, 0)
            }
            _ = systemClose(fd)
        }
        guard identified, isRegular(created), created.st_uid == getuid(), created.st_nlink == 1,
              fchmod(fd, mode_t(0o600)) == 0 else { throw StoreError.unsafePath }
        try validateACL(fd)
        try writeAll(data, to: fd)
        guard fsync(fd) == 0 else { throw StoreError.unavailable }
        try validateACL(fd)
        var complete = stat()
        guard fstat(fd, &complete) == 0 else { throw StoreError.unavailable }
        try validatePrivateFile(complete)
        guard complete.st_size == data.count else { throw StoreError.unavailable }
        try validateDirectory(handle)
        try validatePublished(handle, name: temporary, expected: Stamp(complete))
        try validatePublished(handle, name: name, expected: previous?.stamp)
        guard renameat(handle.fd, temporary, handle.fd, name) == 0 else { throw StoreError.unavailable }
        published = true
        guard fsync(handle.fd) == 0 else { throw StoreError.persistenceUncertain }
        do { try validateDirectory(handle) }
        catch { throw StoreError.persistenceUncertain }
    }

    func delete(service: String) throws {
        let name = try filename(service)
        guard let handle = try openDirectory(create: false) else { return }
        defer { handle.close() }
        try lock(handle, exclusive: true)
        let fd = openat(handle.fd, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        if fd < 0 {
            guard errno == ENOENT else { throw StoreError.unsafePath }
            try validateDirectory(handle)
            return
        }
        defer { _ = systemClose(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0 else { throw StoreError.unavailable }
        try validatePrivateFile(info)
        try validateACL(fd)
        try validateDirectory(handle)
        try validatePublished(handle, name: name, expected: Stamp(info))
        guard unlinkat(handle.fd, name, 0) == 0 else { throw StoreError.unavailable }
        guard fsync(handle.fd) == 0 else { throw StoreError.persistenceUncertain }
        do { try validateDirectory(handle) }
        catch { throw StoreError.persistenceUncertain }
    }

    private struct Record: Codable {
        let schema: Int
        let service: String
        let origin: String
        let key: String
    }

    private struct Stamp: Equatable {
        let device: dev_t
        let inode: ino_t
        let mode: mode_t
        let owner: uid_t
        let links: nlink_t
        let size: off_t
        let modifiedSeconds: Int64
        let modifiedNanos: Int64
        let changedSeconds: Int64
        let changedNanos: Int64
        init(_ info: stat) {
            device = info.st_dev; inode = info.st_ino; mode = info.st_mode
            owner = info.st_uid; links = info.st_nlink; size = info.st_size
            #if canImport(Darwin)
            modifiedSeconds = Int64(info.st_mtimespec.tv_sec); modifiedNanos = Int64(info.st_mtimespec.tv_nsec)
            changedSeconds = Int64(info.st_ctimespec.tv_sec); changedNanos = Int64(info.st_ctimespec.tv_nsec)
            #else
            modifiedSeconds = Int64(info.st_mtim.tv_sec); modifiedNanos = Int64(info.st_mtim.tv_nsec)
            changedSeconds = Int64(info.st_ctim.tv_sec); changedNanos = Int64(info.st_ctim.tv_nsec)
            #endif
        }
    }

    private struct DirectoryHandle {
        let parent: Int32
        let fd: Int32
        let name: String
        let parentDevice: dev_t
        let parentInode: ino_t
        let device: dev_t
        let inode: ino_t
        func close() { _ = systemClose(fd); _ = systemClose(parent) }
    }

    private func filename(_ service: String) throws -> String {
        guard ["omlx", "lmstudio"].contains(service) else { throw StoreError.invalidService }
        return service + ".json"
    }

    private func normalizedKey(_ raw: String) throws -> String {
        guard raw.utf8.count <= 4096 else { throw StoreError.invalidKey }
        do { return try OmlxCredentialPolicy.normalizedKey(raw) }
        catch { throw StoreError.invalidKey }
    }

    private func canonicalOrigin(_ raw: String) throws -> String {
        guard !raw.isEmpty, raw.utf8.count <= 2048,
              !raw.unicodeScalars.contains(where: {
                  CharacterSet.whitespacesAndNewlines.contains($0) || CharacterSet.controlCharacters.contains($0)
              }), let parts = URLComponents(string: raw), let scheme = parts.scheme?.lowercased(),
              ["http", "https"].contains(scheme), let rawHost = parts.host, !rawHost.isEmpty,
              parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
              ["", "/"].contains(parts.path), !rawHost.contains("%"), !rawHost.contains("\\"),
              parts.port.map({ (1...65535).contains($0) }) ?? true, parts.url != nil
        else { throw StoreError.invalidOrigin }
        let host = rawHost.lowercased()
        let formattedHost = host.contains(":") && !host.hasPrefix("[") ? "[\(host)]" : host
        return "\(scheme)://\(formattedHost):\(parts.port ?? (scheme == "https" ? 443 : 80))"
    }

    private func directoryComponents() throws -> [String] {
        guard directory.isFileURL, directory.host == nil || directory.host == "localhost",
              directory.query == nil, directory.fragment == nil,
              directory.path.hasPrefix("/"), !directory.path.contains("\0") else { throw StoreError.unsafePath }
        var parts = directory.path.split(separator: "/", omittingEmptySubsequences: true).map(String.init)
        guard !parts.isEmpty, !parts.contains("."), !parts.contains("..") else { throw StoreError.unsafePath }
        #if canImport(Darwin)
        // Darwin's system aliases are not user-controlled intermediate links.
        if let first = parts.first, ["var", "tmp", "etc"].contains(first) {
            let source = "/" + first
            var info = stat()
            guard lstat(source, &info) == 0 else { throw StoreError.unsafePath }
            if info.st_mode & mode_t(S_IFMT) == mode_t(S_IFLNK) {
                var buffer = [UInt8](repeating: 0, count: 1024)
                let count = buffer.withUnsafeMutableBytes { readlink(source, $0.baseAddress!.assumingMemoryBound(to: CChar.self), $0.count) }
                guard count > 0, count < buffer.count, info.st_uid == 0 else { throw StoreError.unsafePath }
                let target = String(decoding: buffer.prefix(count), as: UTF8.self)
                guard target == "private/" + first || target == "/private/" + first else { throw StoreError.unsafePath }
                parts.insert("private", at: 0)
            }
        }
        #endif
        return parts
    }

    private func openParent(_ parts: [String]) throws -> Int32? {
        var fd = open("/", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw StoreError.unavailable }
        do {
            for part in parts.dropLast() {
                let next = openat(fd, part, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
                if next < 0 {
                    if errno == ENOENT { _ = systemClose(fd); return nil }
                    throw StoreError.unsafePath
                }
                _ = systemClose(fd); fd = next
            }
            return fd
        } catch {
            _ = systemClose(fd)
            throw error
        }
    }

    private func openDirectory(create: Bool) throws -> DirectoryHandle? {
        let parts = try directoryComponents()
        guard let parent = try openParent(parts) else {
            if !create { return nil }
            throw StoreError.unavailable
        }
        var fd: Int32 = -1
        var retainDescriptors = false
        defer {
            if !retainDescriptors {
                if fd >= 0 { _ = systemClose(fd) }
                _ = systemClose(parent)
            }
        }
        var parentInfo = stat()
        guard fstat(parent, &parentInfo) == 0, isDirectory(parentInfo), parentInfo.st_uid == getuid(),
              parentInfo.st_mode & mode_t(0o022) == 0 else { throw StoreError.unsafePath }
        try validateACL(parent)
        let name = parts.last!
        fd = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        if fd < 0 {
            guard errno == ENOENT else { throw StoreError.unsafePath }
            if !create { return nil }
            let result = mkdirat(parent, name, mode_t(0o700))
            guard result == 0 || errno == EEXIST else { throw StoreError.unavailable }
            fd = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
            guard fd >= 0 else { throw StoreError.unsafePath }
            guard fsync(parent) == 0 else { throw StoreError.unavailable }
        }
        var info = stat()
        guard fstat(fd, &info) == 0 else { throw StoreError.unavailable }
        try validatePrivateDirectory(info)
        let handle = DirectoryHandle(parent: parent, fd: fd, name: name,
                                     parentDevice: parentInfo.st_dev, parentInode: parentInfo.st_ino,
                                     device: info.st_dev, inode: info.st_ino)
        try validateDirectory(handle)
        retainDescriptors = true
        return handle
    }

    private func lock(_ handle: DirectoryHandle, exclusive: Bool) throws {
        guard flock(handle.fd, (exclusive ? LOCK_EX : LOCK_SH) | LOCK_NB) == 0 else { throw StoreError.unavailable }
        try validateDirectory(handle)
    }

    private func validatePrivateDirectory(_ info: stat) throws {
        guard isDirectory(info), info.st_uid == getuid(), info.st_mode & mode_t(0o7777) == mode_t(0o700)
        else { throw StoreError.unsafePath }
    }

    private func validateDirectory(_ handle: DirectoryHandle) throws {
        guard let parent = try openParent(directoryComponents()) else { throw StoreError.unsafePath }
        defer { _ = systemClose(parent) }
        var parentInfo = stat()
        guard fstat(parent, &parentInfo) == 0, parentInfo.st_dev == handle.parentDevice,
              parentInfo.st_ino == handle.parentInode, parentInfo.st_uid == getuid(),
              parentInfo.st_mode & mode_t(0o022) == 0 else { throw StoreError.unsafePath }
        try validateACL(parent)
        guard let current = try fileStat(parent, name: handle.name), current.st_dev == handle.device,
              current.st_ino == handle.inode else { throw StoreError.unsafePath }
        try validatePrivateDirectory(current)
        var held = stat()
        guard fstat(handle.fd, &held) == 0, held.st_dev == handle.device, held.st_ino == handle.inode
        else { throw StoreError.unsafePath }
        try validatePrivateDirectory(held)
        try validateACL(handle.fd)
    }

    private func validatePrivateFile(_ info: stat) throws {
        guard isRegular(info), info.st_uid == getuid(), info.st_nlink == 1,
              info.st_mode & mode_t(0o7777) == mode_t(0o600) else { throw StoreError.unsafePath }
    }

    private func validatePublished(_ handle: DirectoryHandle, name: String, expected: Stamp?) throws {
        let current = try fileStat(handle.fd, name: name)
        if let current { try validatePrivateFile(current) }
        guard current.map(Stamp.init) == expected else { throw StoreError.unsafePath }
    }

    private func readRecord(_ handle: DirectoryHandle, name: String, service: String) throws -> (record: Record, stamp: Stamp)? {
        let fd = openat(handle.fd, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        if fd < 0 {
            guard errno == ENOENT else { throw StoreError.unsafePath }
            try validateDirectory(handle)
            return nil
        }
        defer { _ = systemClose(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0 else { throw StoreError.unavailable }
        try validatePrivateFile(info)
        try validateACL(fd)
        guard info.st_size > 0, info.st_size <= Self.maximumRecordBytes else { throw StoreError.invalidRecord }
        let stamp = Stamp(info)
        var bytes = Data()
        var buffer = [UInt8](repeating: 0, count: 2048)
        while true {
            let count = buffer.withUnsafeMutableBytes { systemRead(fd, $0.baseAddress, $0.count) }
            if count < 0 {
                if errno == EINTR { continue }
                throw StoreError.unavailable
            }
            if count == 0 { break }
            bytes.append(contentsOf: buffer.prefix(count))
            guard bytes.count <= Self.maximumRecordBytes else { throw StoreError.invalidRecord }
        }
        var after = stat()
        guard fstat(fd, &after) == 0 else { throw StoreError.unavailable }
        try validatePrivateFile(after)
        try validateACL(fd)
        guard after.st_size > 0, after.st_size <= Self.maximumRecordBytes else { throw StoreError.invalidRecord }
        guard stamp == Stamp(after), bytes.count == Int(after.st_size) else { throw StoreError.unsafePath }
        try validatePublished(handle, name: name, expected: stamp)
        try validateDirectory(handle)
        let record: Record
        do {
            guard let object = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                  Set(object.keys) == Set(["schema", "service", "origin", "key"]) else { throw StoreError.invalidRecord }
            record = try JSONDecoder().decode(Record.self, from: bytes)
            guard record.schema == 1, record.service == service,
                  try canonicalOrigin(record.origin) == record.origin,
                  try normalizedKey(record.key) == record.key else { throw StoreError.invalidRecord }
        } catch { throw StoreError.invalidRecord }
        return (record, stamp)
    }

    private func writeAll(_ data: Data, to fd: Int32) throws {
        try data.withUnsafeBytes { buffer in
            var offset = 0
            while offset < buffer.count {
                let count = systemWrite(fd, buffer.baseAddress!.advanced(by: offset), buffer.count - offset)
                if count < 0 {
                    if errno == EINTR { continue }
                    throw StoreError.unavailable
                }
                guard count > 0 else { throw StoreError.unavailable }
                offset += count
            }
        }
    }

    private func validateACL(_ fd: Int32) throws {
        #if canImport(Darwin)
        errno = 0
        guard let acl = acl_get_fd_np(fd, ACL_TYPE_EXTENDED) else {
            // On Darwin a valid open object without an extended ACL reports
            // ENOENT. All other inability to inspect its ACL fails closed.
            if errno == ENOENT { return }
            throw StoreError.unsafePath
        }
        defer { _ = acl_free(UnsafeMutableRawPointer(acl)) }
        var entry: acl_entry_t?
        errno = 0
        // Darwin returns zero for an entry and -1/EINVAL at the end, unlike
        // the POSIX/Linux acl_get_entry convention. Even deny-only entries
        // are refused, so bits never hide a second access policy.
        let result = acl_get_entry(acl, ACL_FIRST_ENTRY.rawValue, &entry)
        guard result == -1, errno == EINVAL else { throw StoreError.unsafePath }
        #endif
    }
}

private func fileStat(_ directory: Int32, name: String) throws -> stat? {
    var info = stat()
    if fstatat(directory, name, &info, AT_SYMLINK_NOFOLLOW) != 0 {
        if errno == ENOENT { return nil }
        throw AppPrivateCredentialStore.StoreError.unsafePath
    }
    return info
}

private func isRegular(_ info: stat) -> Bool { info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG) }
private func isDirectory(_ info: stat) -> Bool { info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR) }
private func systemClose(_ fd: Int32) -> Int32 {
    #if canImport(Darwin)
    Darwin.close(fd)
    #else
    Glibc.close(fd)
    #endif
}
private func systemRead(_ fd: Int32, _ buffer: UnsafeMutableRawPointer?, _ count: Int) -> Int {
    #if canImport(Darwin)
    Darwin.read(fd, buffer, count)
    #else
    Glibc.read(fd, buffer, count)
    #endif
}
private func systemWrite(_ fd: Int32, _ buffer: UnsafeRawPointer?, _ count: Int) -> Int {
    #if canImport(Darwin)
    Darwin.write(fd, buffer, count)
    #else
    Glibc.write(fd, buffer, count)
    #endif
}
