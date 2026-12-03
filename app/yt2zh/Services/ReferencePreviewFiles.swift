import Foundation
import CryptoKit

/// Only owns files created from the bounded, verified preview response. These
/// copies are independent of task media and never acquire a task playback lease.
struct ReferencePreviewFiles: Sendable {
    let directory: URL
    let original: URL
    let processed: URL
    private let originalIdentity: VoiceReferenceFileIdentity
    private let processedIdentity: VoiceReferenceFileIdentity
    private let directoryInode: UInt64
    private let directoryDevice: UInt64
    static func hash(_ bytes: Data) -> String { SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined() }
    static func create(_ preview: ReferenceProcessingPreview, root: URL = FileManager.default.temporaryDirectory) throws -> Self {
        guard preview.isSupported, let first = preview.original.decodedWAV(), let second = preview.processed.decodedWAV(),
              hash(first.wav) == preview.original.wavSHA256, hash(first.pcm) == preview.original.pcmSHA256,
              hash(second.wav) == preview.processed.wavSHA256, hash(second.pcm) == preview.processed.pcmSHA256 else {
            throw SidecarError.underlying("处理试听音频的长度、格式或SHA校验失败。")
        }
        let directory = root.appendingPathComponent("yt2zh-reference-preview-" + UUID().uuidString, isDirectory: true)
        let fm = FileManager.default
        try fm.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        do {
            let original = directory.appendingPathComponent("original.wav"), processed = directory.appendingPathComponent("processed.wav")
            for (url, data) in [(original, first.wav), (processed, second.wav)] {
                try data.write(to: url, options: .withoutOverwriting)
                try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
            }
            guard let a = VoiceReferenceFileIdentity.read(original.path), let b = VoiceReferenceFileIdentity.read(processed.path) else {
                throw SidecarError.underlying("无法核对处理试听副本。")
            }
            let attributes = try fm.attributesOfItem(atPath: directory.path)
            guard attributes[.type] as? FileAttributeType == .typeDirectory,
                  let inode = attributes[.systemFileNumber] as? NSNumber, let device = attributes[.systemNumber] as? NSNumber else {
                throw SidecarError.underlying("无法核对试听目录。")
            }
            return Self(directory: directory, original: original, processed: processed, originalIdentity: a, processedIdentity: b,
                directoryInode: inode.uint64Value, directoryDevice: device.uint64Value)
        } catch {
            // Nothing has been handed to the player yet.
            try? fm.removeItem(at: directory); throw error
        }
    }
    var isCurrent: Bool {
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: directory.path),
              attributes[.type] as? FileAttributeType == .typeDirectory,
              (attributes[.systemFileNumber] as? NSNumber)?.uint64Value == directoryInode,
              (attributes[.systemNumber] as? NSNumber)?.uint64Value == directoryDevice else { return false }
        return VoiceReferenceFileIdentity.read(original.path) == originalIdentity && VoiceReferenceFileIdentity.read(processed.path) == processedIdentity
    }
    func removeAfterRelease() throws {
        guard isCurrent else { throw SidecarError.underlying("试听目录已变化，已保留现场。") }
        let entries = try FileManager.default.contentsOfDirectory(atPath: directory.path)
        guard Set(entries) == ["original.wav", "processed.wav"] else { throw SidecarError.underlying("试听目录包含未知文件，已保留现场。") }
        try FileManager.default.removeItem(at: directory)
    }
}
