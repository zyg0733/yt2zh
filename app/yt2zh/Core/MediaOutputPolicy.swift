import Foundation

/// Input classification and output presets meet here; the environment/desktop
/// contracts remain independently compilable by the cross-language checks.
enum MediaOutputPolicy {
    static func output(for url: URL, requested: OutputProfile) -> OutputProfile {
        if MediaImportPolicy.isSubtitle(url) { return .srt }
        return MediaImportPolicy.isAudio(url) && requested == .mp4 ? .m4a : requested
    }
}
