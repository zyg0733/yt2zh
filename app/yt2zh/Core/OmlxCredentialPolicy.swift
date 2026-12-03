import Foundation

/// Validate printable ASCII keys before they enter an HTTP header or storage.
enum OmlxCredentialPolicy {
    enum InvalidCredential: Error, LocalizedError {
        case invalid
        var errorDescription: String? { "API Key 或其端点记录无效，请重新保存。" }
    }

    static func normalizedKey(_ raw: String) throws -> String {
        let key = raw.trimmingCharacters(in: CharacterSet(charactersIn: " "))
        guard !key.isEmpty, key.unicodeScalars.allSatisfy({ (0x21...0x7e).contains($0.value) })
        else { throw InvalidCredential.invalid }
        return key
    }
}
