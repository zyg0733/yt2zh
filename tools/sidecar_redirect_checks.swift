import Foundation

private final class RedirectResponseProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        guard request.url?.path == "/health", request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "synthetic-token",
              let response = HTTPURLResponse(url: request.url!, statusCode: 302, httpVersion: nil,
                                            headerFields: ["Location": "https://other.synthetic/health"]) else {
            client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse)); return
        }
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data("sensitive synthetic body".utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main struct SidecarRedirectRegression {
    static func main() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [RedirectResponseProtocol.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let client = SidecarClient(baseURL: URL(string: "http://127.0.0.1:1")!, token: "synthetic-token", session: session)
        var rejected = false
        do { _ = try await client.health() }
        catch {
            if case .underlying(let message) = error as? SidecarError {
                rejected = message == "服务重定向已拒绝。" && !message.contains("sensitive")
                    && error.localizedDescription.contains("服务重定向已拒绝。")
            }
        }
        guard rejected else { throw URLError(.badServerResponse) }
        let request = URLRequest(url: URL(string: "https://other.synthetic/health")!)
        let response = HTTPURLResponse(url: request.url!, statusCode: 302, httpVersion: nil, headerFields: nil)!
        let denied = await withCheckedContinuation { continuation in
            SidecarRedirectPolicy().urlSession(session, task: session.dataTask(with: request),
                willPerformHTTPRedirection: response, newRequest: request) { redirected in
                    continuation.resume(returning: redirected == nil)
                }
        }
        guard denied else { throw URLError(.badServerResponse) }
        print("PASS_CLIENT_REDIRECT_REQUEST_LIFECYCLE cases=2; production REST redirect handling and REST/SSE delegate rejection")
    }
}
