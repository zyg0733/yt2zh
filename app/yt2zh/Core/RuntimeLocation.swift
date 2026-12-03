import Foundation

struct RuntimeLocation: Equatable, Sendable {
    let python: URL
    let pythonPath: String?
    let bundled: Bool
    var arguments: [String] { bundled ? ["-I", "-B", "-m", "yt2zh.cli", "serve", "--port", "0"] : ["-m", "yt2zh.cli", "serve", "--port", "0"] }
}

enum RuntimeLocationError: Error, LocalizedError, Equatable {
    case explicitPathRequired, invalidDevelopmentPath, missingBundle, invalidManifest, missingTool(String), virtualEnvironment
    var errorDescription: String? {
        switch self {
        case .explicitPathRequired: return "开发构建需要显式设置 YT2ZH_PYTHON（可选 YT2ZH_PYTHONPATH）。不会回退系统 Python。"
        case .invalidDevelopmentPath: return "YT2ZH_PYTHON 必须是可执行文件的绝对路径。"
        case .missingBundle: return "缺少完整的应用内 Python 运行环境。请使用开发启动脚本，或重新构建完整发布包。"
        case .invalidManifest: return "应用内运行环境清单无效；请重新构建，不回退系统环境。"
        case .missingTool(let name): return "应用内运行环境缺少或越界：\(name)。"
        case .virtualEnvironment: return "检测到开发 venv，不能作为独立运行环境发布。"
        }
    }
}

/// Structural launch selection only. Full hashes/native dependencies are checked
/// before release building by tools/runtime_bundle.py; macOS signing is separate.
enum RuntimeLocator {
    private struct Manifest: Decodable {
        let schema: Int
        let platform: String
        let architecture: String
        let interpreter: String
    }
    static func resolve(resources: URL?, environment: [String:String], development: Bool,
                        files: FileManager = .default) throws -> RuntimeLocation {
        if development, let path = environment["YT2ZH_PYTHON"] {
            let resolved=URL(fileURLWithPath:path).resolvingSymlinksInPath()
            guard path.hasPrefix("/"), !path.contains("\0"), files.isExecutableFile(atPath:path),
                  (try? resolved.resourceValues(forKeys:[.isRegularFileKey]).isRegularFile) == true
            else { throw RuntimeLocationError.invalidDevelopmentPath }
            return RuntimeLocation(python:URL(fileURLWithPath:path), pythonPath:environment["YT2ZH_PYTHONPATH"], bundled:false)
        }
        guard let resources else { throw development ? RuntimeLocationError.explicitPathRequired : .missingBundle }
        let root=resources.appendingPathComponent("python-runtime").standardizedFileURL
        guard files.fileExists(atPath:root.appendingPathComponent("runtime-manifest.json").path) else {
            throw development ? RuntimeLocationError.explicitPathRequired : .missingBundle
        }
        guard !(files.fileExists(atPath:root.appendingPathComponent("pyvenv.cfg").path)) else { throw RuntimeLocationError.virtualEnvironment }
        let manifestURL=root.appendingPathComponent("runtime-manifest.json")
        let metadata=try? manifestURL.resourceValues(forKeys:[.isRegularFileKey,.isSymbolicLinkKey,.fileSizeKey])
        guard metadata?.isRegularFile == true, metadata?.isSymbolicLink != true,
              let size=metadata?.fileSize, size <= 8*1024*1024,
              let data=try? Data(contentsOf:manifestURL), data.count <= 8*1024*1024,
              let manifest=try? JSONDecoder().decode(Manifest.self,from:data), manifest.schema==1,
              manifest.platform=="macos", manifest.architecture=="arm64", manifest.interpreter=="bin/python3"
        else { throw RuntimeLocationError.invalidManifest }
        let realRoot=root.resolvingSymlinksInPath().path + "/"
        // A release must not escape through a symlinked runtime directory either.
        guard root.resolvingSymlinksInPath().path == root.path else { throw RuntimeLocationError.invalidManifest }
        for name in ["python3","ffmpeg","ffprobe","yt-dlp","deno"] {
            let url=root.appendingPathComponent("bin/"+name).resolvingSymlinksInPath()
            guard url.path.hasPrefix(realRoot), files.isExecutableFile(atPath:url.path),
                  (try? url.resourceValues(forKeys:[.isRegularFileKey]).isRegularFile)==true
            else { throw RuntimeLocationError.missingTool(name) }
        }
        return RuntimeLocation(python:root.appendingPathComponent("bin/python3"), pythonPath:nil, bundled:true)
    }

    static func childEnvironment(_ inherited:[String:String], runtime:RuntimeLocation,
                                 resources:URL?, home:String) -> [String:String] {
        var env=inherited
        // Never import unrelated startup code or inherit a foreign Python home.
        for key in ["PYTHONHOME","PYTHONPATH","PYTHONSTARTUP","PYTHONUSERBASE","VIRTUAL_ENV","PYTHONINSPECT"] { env.removeValue(forKey:key) }
        env["PYTHONNOUSERSITE"]="1"; env["PYTHONUNBUFFERED"]="1"
        env["PYTHONDONTWRITEBYTECODE"]="1"
        if runtime.bundled {
            env["YT2ZH_BUNDLED_RUNTIME"]="1"
            let bin=runtime.python.deletingLastPathComponent().path
            let ca=runtime.python.deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("ssl/cert.pem").path
            env["SSL_CERT_FILE"]=ca; env["REQUESTS_CA_BUNDLE"]=ca
            env["DENO_NO_UPDATE_CHECK"]="1"
            env["DENO_DIR"]=home+"/Library/Caches/yt2zh/deno"
            env.removeValue(forKey:"SSL_CERT_DIR")
            env["PATH"]=[bin,"/usr/bin","/bin","/usr/sbin","/sbin"].joined(separator:":")
            // Release uses only bundled executables, not user-provided dylib injection.
            for key in env.keys.filter({$0.hasPrefix("DYLD_")}) { env.removeValue(forKey:key) }
        } else {
            env.removeValue(forKey:"YT2ZH_BUNDLED_RUNTIME")
            if let path=runtime.pythonPath { env["PYTHONPATH"]=path }
            var seen=Set<String>()
            env["PATH"]=([runtime.python.deletingLastPathComponent().path, home+"/.yt2zh/bin", "/opt/homebrew/bin", "/usr/local/bin"]
                + (inherited["PATH"] ?? "/usr/bin:/bin").split(separator:":").map(String.init))
                .filter{!$0.isEmpty && seen.insert($0).inserted}.joined(separator:":")
        }
        return env
    }
}
