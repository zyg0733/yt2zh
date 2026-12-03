import Foundation

/// Dedicated temporary filesystem for native tests running a REAL Mock sidecar.
/// Not an HTTP fixture server and not a release feature. No production data is
/// scanned. Activation is compiled out in Release; malformed opt-in fails closed.
struct DevelopmentTestSession: Equatable, Sendable {
    let root: URL
    var jobs: URL { root.appendingPathComponent("jobs", isDirectory: true) }
    var drafts: URL { root.appendingPathComponent("drafts", isDirectory: true) }
    var home: URL { root.appendingPathComponent("home", isDirectory: true) }
    var source: URL { root.appendingPathComponent("source.wav") }

    enum SessionError: Error { case unsafeRoot, invalidMarker, invalidSource }
    static func resolve(environment: [String:String], temporaryDirectory: URL,
                        development: Bool) throws -> DevelopmentTestSession? {
        guard development, environment["YT2ZH_UI_TESTING"] == "1" else { return nil }
        guard let path = environment["YT2ZH_UI_ROOT"], path.hasPrefix("/"), !path.contains("\0") else { throw SessionError.unsafeRoot }
        let root = URL(fileURLWithPath: path).standardizedFileURL
        let canonical = root.resolvingSymlinksInPath()
        let parent = temporaryDirectory.resolvingSymlinksInPath()
        guard root.path == canonical.path, canonical.path.hasPrefix(parent.path + "/"),
              root.lastPathComponent.hasPrefix("yt2zh-ui-"),
              UUID(uuidString: String(root.lastPathComponent.dropFirst("yt2zh-ui-".count))) != nil
        else { throw SessionError.unsafeRoot }
        let marker = root.appendingPathComponent(".synthetic-test-session")
        let props = try? marker.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey])
        guard props?.isRegularFile == true, props?.isSymbolicLink != true, props?.fileSize == "yt2zh-synthetic-v1\n".utf8.count,
              (try? String(contentsOf: marker, encoding: .utf8)) == "yt2zh-synthetic-v1\n"
        else { throw SessionError.invalidMarker }
        let session = DevelopmentTestSession(root: root)
        let sourceProps = try? session.source.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
        guard sourceProps?.isRegularFile == true, sourceProps?.isSymbolicLink != true else { throw SessionError.invalidSource }
        // Reject pre-existing directory links before creating any test storage.
        for directory in [session.jobs, session.drafts, session.home] {
            if let props = try? directory.resourceValues(forKeys: [.isSymbolicLinkKey]), props.isSymbolicLink == true { throw SessionError.unsafeRoot }
        }
        return session
    }
    static var isRequested: Bool {
        #if DEBUG
        return ProcessInfo.processInfo.environment["YT2ZH_UI_TESTING"] == "1"
        #else
        return false
        #endif
    }
    static func current() throws -> DevelopmentTestSession? {
        #if DEBUG
        let environment = ProcessInfo.processInfo.environment
        let temporary = FileManager.default.temporaryDirectory
        do {
            return try resolve(environment: environment, temporaryDirectory: temporary, development: true)
        } catch {
            // Only the explicitly requested synthetic session gets filesystem
            // diagnostics. Release neither activates nor reads this override.
            let root = String((environment["YT2ZH_UI_ROOT"] ?? "missing").prefix(1024))
            let message = "隔离测试目录校验失败：\(error)；root=\(root)；temp=\(temporary.resolvingSymlinksInPath().path)"
            NSLog("%@", message)
            throw NSError(domain: "yt2zh.DevelopmentTestSession", code: 1,
                userInfo: [NSLocalizedDescriptionKey: message])
        }
        #else
        return nil
        #endif
    }
}
