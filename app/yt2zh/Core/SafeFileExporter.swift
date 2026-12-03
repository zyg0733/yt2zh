import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

public enum SafeExportError: Error, LocalizedError, Sendable {
    case invalidURL, sourceNotRegular, sameFile, unsafeDestination
    case destinationExists, destinationChanged, sourceChanged, incompleteCopy

    public var errorDescription: String? {
        switch self {
        case .invalidURL: "请选择有效的本地文件路径。"
        case .sourceNotRegular: "只能导出已生成的普通文件。"
        case .sameFile: "导出位置不能是原文件本身，请选择其他文件名或目录。"
        case .unsafeDestination: "目标不是普通文件，或是符号链接；请选择其他位置。"
        case .destinationExists: "目标文件已存在；请确认覆盖或更换文件名。"
        case .destinationChanged: "导出期间目标文件发生变化，已停止覆盖；请重新选择目标。"
        case .sourceChanged: "导出期间原文件发生变化，请等待处理结束后重试。"
        case .incompleteCopy: "临时副本不完整，未替换目标文件。"
        }
    }
}

/// Export a regular file without deleting the source or pre-deleting a target.
/// Copy is staged in a private sibling directory, then published on the same
/// filesystem. Existing files require explicit overwrite authorization.
///
/// This protects ordinary desktop operations, not malicious concurrent edits to
/// ancestor directories, power loss, or non-POSIX/network filesystem semantics.
/// Metadata rechecks detect common concurrent modifications, not every possible
/// same-size/in-place rewrite. The caller must only export stable job artifacts.
public struct SafeFileExporter: Sendable {
    typealias CopyOperation = @Sendable (URL, URL) throws -> Void
    typealias PublishOperation = @Sendable (URL, URL, Bool) throws -> Void
    private var copyOperation: CopyOperation
    private var publishOperation: PublishOperation

    public init() {
        copyOperation = { try FileManager.default.copyItem(at: $0, to: $1) }
        publishOperation = Self.publish
    }

    // Seams for deterministic fault injection; production uses init().
    init(copy: @escaping CopyOperation) {
        self.init(); copyOperation = copy
    }
    init(publish: @escaping PublishOperation) {
        self.init(); publishOperation = publish
    }

    public func export(source: URL, destination: URL, overwrite: Bool = false) throws {
        guard source.isFileURL, destination.isFileURL,
              !source.path.contains("\0"), !destination.path.contains("\0") else {
            throw SafeExportError.invalidURL
        }
        let input = source.resolvingSymlinksInPath().standardizedFileURL
        // Resolve only the parent: a destination symlink must be rejected, not
        // followed to an unrelated file. Parent aliases still compare correctly.
        let output = destination.deletingLastPathComponent()
            .resolvingSymlinksInPath().standardizedFileURL
            .appendingPathComponent(destination.lastPathComponent)
        guard input.path != output.standardizedFileURL.path else { throw SafeExportError.sameFile }
        guard let original = try stamp(input), original.kind == .typeRegular else {
            throw SafeExportError.sourceNotRegular
        }
        let oldTarget = try checkedTarget(output, source: original)
        if oldTarget != nil && !overwrite { throw SafeExportError.destinationExists }

        let staging = output.deletingLastPathComponent().appendingPathComponent(
            ".yt2zh-export-\(UUID().uuidString)", isDirectory: true)
        let fm = FileManager.default
        try fm.createDirectory(at: staging, withIntermediateDirectories: false,
                               attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: staging) }
        let stagedFile = staging.appendingPathComponent("payload")
        try copyOperation(input, stagedFile)
        guard let copy = try stamp(stagedFile), copy.kind == .typeRegular,
              copy.size == original.size else { throw SafeExportError.incompleteCopy }
        guard try stamp(input) == original else { throw SafeExportError.sourceChanged }
        guard try checkedTarget(output, source: original) == oldTarget else {
            throw SafeExportError.destinationChanged
        }
        try publishOperation(stagedFile, output, oldTarget != nil)
    }

    private struct Stamp: Equatable {
        let device: UInt64
        let inode: UInt64
        let size: UInt64
        let modified: Date
        let kind: FileAttributeType
        func hasSameIdentity(as other: Stamp) -> Bool {
            device == other.device && inode == other.inode
        }
    }

    private func stamp(_ url: URL) throws -> Stamp? {
        let attributes: [FileAttributeKey: Any]
        do { attributes = try FileManager.default.attributesOfItem(atPath: url.path) }
        catch {
            let nsError = error as NSError
            if nsError.domain == NSCocoaErrorDomain &&
                [NSFileNoSuchFileError, NSFileReadNoSuchFileError].contains(nsError.code) {
                return nil
            }
            throw error
        }
        guard let device = attributes[.systemNumber] as? NSNumber,
              let inode = attributes[.systemFileNumber] as? NSNumber,
              let size = attributes[.size] as? NSNumber,
              let modified = attributes[.modificationDate] as? Date,
              let kind = attributes[.type] as? FileAttributeType else {
            throw SafeExportError.unsafeDestination
        }
        return Stamp(device: device.uint64Value, inode: inode.uint64Value,
                     size: size.uint64Value, modified: modified, kind: kind)
    }

    private func checkedTarget(_ url: URL, source: Stamp) throws -> Stamp? {
        guard let target = try stamp(url) else { return nil }
        guard target.kind == .typeRegular else { throw SafeExportError.unsafeDestination }
        guard !target.hasSameIdentity(as: source) else { throw SafeExportError.sameFile }
        return target
    }

    private static func publish(_ staged: URL, _ destination: URL, _ replacing: Bool) throws {
        if !replacing {
            // FileManager refuses an already existing destination. Staging is
            // beside the destination, avoiding the ordinary cross-volume copy.
            try FileManager.default.moveItem(at: staged, to: destination)
            return
        }
        // A successful same-filesystem rename publishes the complete staged file;
        // a failing rename leaves the old destination intact. Never delete first.
        let result = staged.path.withCString { from in
            destination.path.withCString { to in rename(from, to) }
        }
        if result != 0 { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    }
}
