import Foundation

/// Service identity is independent of its URL: credentials at the same origin
/// still belong to separate namespaces.
enum ModelService: String, Codable, Sendable, CaseIterable, Identifiable {
    case omlx, lmstudio
    var id: String { rawValue }
    var displayName: String { self == .omlx ? "oMLX" : "LM Studio" }
    var defaultBaseURL: String { self == .omlx ? "http://localhost:8000/v1" : "http://localhost:1234/v1" }
    var baseURLDefaultsKey: String { self == .omlx ? "omlx_base_url" : "lmstudio_base_url" }
    var baseURLEnvironmentKey: String { self == .omlx ? "OMLX_BASE_URL" : "LMSTUDIO_BASE_URL" }
    var apiKeyEnvironmentKey: String { self == .omlx ? "OMLX_API_KEY" : "LMSTUDIO_API_KEY" }

    var effectiveBaseURL: String { effectiveBaseURL(in: .standard) }
    func effectiveBaseURL(in defaults: UserDefaults) -> String {
        let saved = defaults.string(forKey: baseURLDefaultsKey)?.trimmingCharacters(in: .whitespaces) ?? ""
        return saved.isEmpty ? defaultBaseURL : saved
    }
    func resolve(_ raw: String) throws -> OmlxEndpoint {
        let endpoint = try OmlxEndpointPolicy.resolve(raw.trimmingCharacters(in: .whitespaces).isEmpty ? defaultBaseURL : raw)
        return OmlxEndpoint(baseURL: endpoint.baseURL, canonicalBaseURL: endpoint.canonicalBaseURL,
                            origin: endpoint.origin, adminURL: endpoint.adminURL,
                            canStartLocalServer: self == .omlx && endpoint.canStartLocalServer)
    }
}

struct OmlxEndpoint: Equatable, Sendable {
    let baseURL: URL
    let canonicalBaseURL: String
    let origin: String
    let adminURL: URL
    let canStartLocalServer: Bool
}

enum OmlxEndpointPolicy {
    static let defaultBaseURL = "http://localhost:8000/v1"
    enum InvalidEndpoint: Error, LocalizedError {
        case invalid
        var errorDescription: String? {
            "请输入有效的 HTTP/HTTPS 服务端点；不要包含账号、密码、查询参数、片段或空白。"
        }
    }

    static func resolve(_ raw: String) throws -> OmlxEndpoint {
        let trimmed = raw.trimmingCharacters(in: .whitespaces)
        let source = trimmed.isEmpty ? defaultBaseURL : trimmed
        guard !source.unicodeScalars.contains(where: {
            CharacterSet.whitespacesAndNewlines.contains($0) || CharacterSet.controlCharacters.contains($0)
        }), var parts = URLComponents(string: source),
              let scheme = parts.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let rawHost = parts.host, !rawHost.isEmpty,
              parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
              !parts.path.contains("\\"), !parts.path.unicodeScalars.contains(where: {
                  CharacterSet.whitespacesAndNewlines.contains($0) || CharacterSet.controlCharacters.contains($0)
              }) else { throw InvalidEndpoint.invalid }
        let host = rawHost.lowercased()
        guard !host.contains("%"), !host.contains("\\"),
              parts.port.map({ (1...65535).contains($0) }) ?? true else { throw InvalidEndpoint.invalid }
        parts.scheme = scheme
        parts.host = host
        // Normalize redundant trailing slashes without changing proxy mounts.
        while parts.path.hasSuffix("/") { parts.path.removeLast() }
        if !parts.path.hasSuffix("/v1") { parts.path += "/v1" }
        guard let baseURL = parts.url, baseURL.host != nil else { throw InvalidEndpoint.invalid }
        let port = parts.port ?? (scheme == "https" ? 443 : 80)
        let originHost = host.contains(":") && !host.hasPrefix("[") ? "[\(host)]" : host
        let origin = "\(scheme)://\(originHost):\(port)"
        var admin = parts
        if admin.path.hasSuffix("/v1") { admin.path.removeLast(3) }
        admin.path += "/admin"
        guard let adminURL = admin.url else { throw InvalidEndpoint.invalid }
        let loopback = ["localhost", "127.0.0.1", "::1", "[::1]"].contains(host)
        return OmlxEndpoint(baseURL: baseURL, canonicalBaseURL: baseURL.absoluteString,
                            origin: origin, adminURL: adminURL,
                            canStartLocalServer: scheme == "http" && loopback && port == 8000 && parts.path == "/v1")
    }
}

/// A successful HTTP status alone cannot identify a models inventory.
struct OmlxModelInventory: Decodable, Sendable {
    struct Model: Decodable, Sendable { let id: String }
    let data: [Model]
    var modelCount: Int { data.count }
    var isSupported: Bool {
        data.count <= 5000 && data.allSatisfy {
            !$0.id.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                && $0.id.unicodeScalars.count <= 512
                && !$0.id.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 })
        }
    }
}
