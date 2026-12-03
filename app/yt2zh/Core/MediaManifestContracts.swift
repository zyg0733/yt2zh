import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

struct MediaFileIdentity: Codable, Sendable, Equatable {
    let sizeBytes: Int64
    let device: Int64
    let inode: Int64
    let modifiedNS: Int64
    let changedNS: Int64
    enum CodingKeys: String, CodingKey {
        case sizeBytes = "size_bytes", device, inode, modifiedNS = "modified_ns", changedNS = "changed_ns"
    }
    static func read(_ path: String) -> Self? {
        var value = stat()
        guard path.withCString({ lstat($0, &value) }) == 0,
              value.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG),
              let inode = Int64(exactly: value.st_ino) else { return nil }
        #if canImport(Darwin)
        let modified = value.st_mtimespec; let changed = value.st_ctimespec
        #else
        let modified = value.st_mtim; let changed = value.st_ctim
        #endif
        return Self(sizeBytes: Int64(value.st_size), device: Int64(value.st_dev), inode: inode,
                    modifiedNS: Int64(modified.tv_sec) * 1_000_000_000 + Int64(modified.tv_nsec),
                    changedNS: Int64(changed.tv_sec) * 1_000_000_000 + Int64(changed.tv_nsec))
    }
}
struct ManifestMediaFile: Codable, Sendable, Equatable {
    let path: String
    let relativePath: String
    let identity: MediaFileIdentity
    let current: Bool
    let playable: Bool
    let scope: String
    enum CodingKeys: String, CodingKey { case path, relativePath = "relative_path", identity, current, playable, scope }
    var url: URL? {
        guard current, playable, scope == "file_identity_not_decode_or_perceptual", path.hasPrefix("/"),
              !path.contains("\0"), identity.sizeBytes > 0, identity.inode > 0,
              !relativePath.isEmpty, !relativePath.hasPrefix("/"), !relativePath.split(separator: "/").contains("..") else { return nil }
        return URL(fileURLWithPath: path)
    }
    var verifiedURL: URL? { guard let url, MediaFileIdentity.read(path) == identity else { return nil }; return url }
}
struct ManifestCue: Codable, Sendable, Equatable, Identifiable {
    let segmentID: Int
    let startMS: Int64
    let endMS: Int64
    let original: String
    let translated: String
    var id: Int { segmentID }
    enum CodingKeys: String, CodingKey {
        case segmentID = "segment_id", startMS = "start_ms", endMS = "end_ms", original, translated
    }
    var isSupported: Bool {
        segmentID > 0 && startMS >= 0 && endMS > startMS && endMS <= 604_800_000
            && original.utf8.count <= 100_000 && translated.utf8.count <= 100_000
            && !original.contains("\0") && !translated.contains("\0")
    }
}
struct ManifestCues: Codable, Sendable, Equatable {
    let source: [ManifestCue]
    let rendered: [ManifestCue]
    var subtitles: [ManifestCue]? = nil
    init(source: [ManifestCue], rendered: [ManifestCue], subtitles: [ManifestCue]? = nil) {
        self.source = source; self.rendered = rendered; self.subtitles = subtitles
    }
}
struct ManifestQuality: Codable, Sendable, Equatable {
    let status: String
    let reportToken: String?
    let requiresAcknowledgement: Bool
    let scope: String
    enum CodingKeys: String, CodingKey {
        case status, reportToken = "report_token", requiresAcknowledgement = "requires_acknowledgement", scope
    }
    var allowsAudition: Bool { ["pass", "warning"].contains(status) && ReviewDocument.validToken(reportToken ?? "") }
}
struct MediaManifest: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let revision: String?
    let revisionNumber: Int?
    let resultToken: String?
    let resultState: String
    let resultCurrent: Bool
    let quality: ManifestQuality
    let sourceVideo: ManifestMediaFile?
    let sourceAudio: ManifestMediaFile?
    let dubbedAudio: ManifestMediaFile?
    let referenceAudio: ManifestMediaFile?
    let cues: ManifestCues
    var wordCues: ManifestWordCues? = nil
    let manifestToken: String
    let leaseID: String?
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", revision, revisionNumber = "revision_number"
        case resultToken = "result_token", resultState = "result_state", resultCurrent = "result_current"
        case quality, sourceVideo = "source_video", sourceAudio = "source_audio", dubbedAudio = "dubbed_audio"
        case referenceAudio = "reference_audio", cues, wordCues = "word_cues", manifestToken = "manifest_token", leaseID = "lease_id"
    }
    var isSupported: Bool {
        let revisionValid: Bool
        if let revision, let revisionNumber {
            revisionValid = ReviewDocument.validToken(revision) && revisionNumber >= 1
        } else {
            // Before translation there is only source audio/video; no fabricated revision or target cues.
            revisionValid = revision == nil && revisionNumber == nil && resultState == "missing"
                && !resultCurrent && resultToken == nil && dubbedAudio == nil && referenceAudio == nil
                && cues.source.isEmpty && cues.rendered.isEmpty && (cues.subtitles?.isEmpty ?? true)
                && (sourceAudio?.url != nil || sourceVideo?.url != nil)
        }
        guard schemaVersion == 1, revisionValid,
              ReviewDocument.validToken(manifestToken), cues.source.count <= 50_000,
              cues.rendered.count <= 50_000, (cues.subtitles?.count ?? 0) <= 50_000 else { return false }
        guard [cues.source, cues.rendered, cues.subtitles ?? []].allSatisfy({ values in
            var previous: Int64 = -1
            var ids = Set<Int>()
            for cue in values {
                guard cue.isSupported, cue.startMS >= previous, ids.insert(cue.segmentID).inserted else { return false }
                previous = cue.startMS
            }
            return true
        }) else { return false }
        if let subtitles = cues.subtitles {
            let rendered = Dictionary(uniqueKeysWithValues: cues.rendered.map { ($0.segmentID, $0) })
            guard subtitles.count == rendered.count else { return false }
            for cue in subtitles {
                guard let whole = rendered[cue.segmentID], cue.original == whole.original,
                      cue.translated == whole.translated, cue.startMS >= whole.startMS,
                      cue.endMS <= whole.endMS else { return false }
            }
        }
        return wordCues?.isSupported(cues: cues) ?? true
    }
    var canPlayDubbed: Bool { isSupported && allowsDubbedAfterValidation }

    // Only use after validating this immutable manifest at the open/install boundary.
    var allowsDubbedAfterValidation: Bool {
        resultCurrent && resultState == "current" && ReviewDocument.validToken(resultToken ?? "")
            && quality.allowsAudition && dubbedAudio?.url != nil
    }
    static func validLeaseID(_ value: String) -> Bool {
        !value.isEmpty && value.utf8.count <= 128 && value.utf8.allSatisfy {
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }
    }
}
struct MediaOpenRequest: Codable, Sendable {
    let requestID: String
    enum CodingKeys: String, CodingKey { case requestID = "request_id" }
}
