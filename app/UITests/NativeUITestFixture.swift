import XCTest
import Foundation

/// The non-sandboxed development runner creates these fixtures. XCTest only
/// reads its own assignment; the App and sidecar perform the media writes.
@MainActor
struct NativeUITestFixture {
    let root: URL
    let temporaryParent: String
    let python: String
    let pythonPath: String?
    let runtimeBin: String?
    let bundledRuntime: Bool
    private static var claimedRoots = Set<String>()

    private struct Configuration: Decodable {
        let python: String
        let pythonpath: String
        let fixture_parent: String
        let fixtures: [String: String]
        let runtime_bin: String?
        let bundled_runtime: Bool?
    }

    static func identifier(testName: String, className: String) throws -> String {
        let patterns = [
            #"^-\[(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*) (test[A-Za-z0-9_]+)\]$"#,
            #"^(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)\.(test[A-Za-z0-9_]+)(?:\(\))?$"#
        ]
        for pattern in patterns {
            let regex = try NSRegularExpression(pattern: pattern)
            guard let match = regex.firstMatch(in: testName, range: NSRange(testName.startIndex..., in: testName)),
                  let typeRange = Range(match.range(at: 1), in: testName),
                  let methodRange = Range(match.range(at: 2), in: testName),
                  String(testName[typeRange]) == className else { continue }
            return className + "/" + testName[methodRange]
        }
        throw failure("Cannot identify the native test's fixture assignment: " + testName)
    }

    static func load(testName: String, className: String, bundle: Bundle) throws -> Self {
        guard let url = bundle.url(forResource: "runtime-test-config", withExtension: "json") else {
            throw failure("Native test configuration was not prepared by the development runner")
        }
        let config = try JSONDecoder().decode(Configuration.self, from: Data(contentsOf: url))
        // Do not canonicalize through the runner's sandbox namespace. The host
        // preserves Darwin confstr's /var/folders path for AppKit/SwiftUI.
        let parentPattern = #"^/var/folders/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/T$"#
        guard config.fixture_parent.range(of: parentPattern, options: .regularExpression) != nil,
              !config.fixtures.isEmpty,
              Set(config.fixtures.values).count == config.fixtures.count,
              config.fixtures.values.allSatisfy({ validRoot($0, parent: config.fixture_parent) }) else {
            throw failure("Native fixtures are missing, shared, or outside their prepared temporary parent")
        }
        let key = try identifier(testName: testName, className: className)
        guard let path = config.fixtures[key], !claimedRoots.contains(path) else {
            throw failure("Native fixture assignment is missing or was already used: " + key)
        }
        let root = URL(fileURLWithPath: path, isDirectory: true)
        let marker = root.appendingPathComponent(".synthetic-test-session")
        let source = root.appendingPathComponent("source.wav")
        guard regularFile(marker), regularFile(source),
              (try? Data(contentsOf: marker)) == Data("yt2zh-synthetic-v1\n".utf8) else {
            throw failure("Prepared native fixture marker/source is invalid: " + path)
        }
        for name in ["jobs", "drafts", "home"] {
            let directory = root.appendingPathComponent(name, isDirectory: true)
            let properties = try directory.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
            guard properties.isDirectory == true, properties.isSymbolicLink != true,
                  try FileManager.default.contentsOfDirectory(atPath: directory.path).isEmpty else {
                throw failure("Prepared native fixture is not pristine: " + path)
            }
        }
        guard config.python.hasPrefix("/"), !config.python.contains("\0"),
              URL(fileURLWithPath: config.python).path == config.python else {
            throw failure("Native test interpreter reference is not an absolute normalized path")
        }
        // Bundled runs select the App's verified runtime. This reference is
        // provenance only; inspecting an unused external interpreter can
        // trigger a Downloads privacy request in the XCTest runner.
        if config.bundled_runtime != true, !FileManager.default.isExecutableFile(atPath: config.python) {
            throw failure("Native test interpreter was not prepared by the development runner")
        }
        claimedRoots.insert(path)
        return Self(root: root, temporaryParent: config.fixture_parent,
                    python: config.python, pythonPath: config.pythonpath.isEmpty ? nil : config.pythonpath, runtimeBin: config.runtime_bin,
                    bundledRuntime: config.bundled_runtime == true)
    }

    func configure(_ app: XCUIApplication) {
        app.launchEnvironment["YT2ZH_UI_TESTING"] = "1"
        app.launchEnvironment["YT2ZH_UI_ROOT"] = root.path
        app.launchEnvironment["TMPDIR"] = temporaryParent + "/"
        if !bundledRuntime { app.launchEnvironment["YT2ZH_PYTHON"] = python }
        if !bundledRuntime, let pythonPath { app.launchEnvironment["YT2ZH_PYTHONPATH"] = pythonPath }
        if !bundledRuntime, let runtimeBin {
            app.launchEnvironment["PATH"] = [runtimeBin, "/usr/bin", "/bin", "/usr/sbin", "/sbin"].joined(separator: ":")
        }
    }

    private static func validRoot(_ path: String, parent: String) -> Bool {
        guard !path.contains("\0") else { return false }
        let root = URL(fileURLWithPath: path, isDirectory: true)
        let prefix = "yt2zh-ui-"
        return root.path == path && root.deletingLastPathComponent().path == parent
            && root.lastPathComponent.hasPrefix(prefix)
            && UUID(uuidString: String(root.lastPathComponent.dropFirst(prefix.count))) != nil
    }

    private static func regularFile(_ url: URL) -> Bool {
        let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
        return values?.isRegularFile == true && values?.isSymbolicLink != true
    }

    private static func failure(_ message: String) -> NSError {
        NSError(domain: "yt2zh.NativeTestPrerequisite", code: 3,
                userInfo: [NSLocalizedDescriptionKey: message])
    }
}
