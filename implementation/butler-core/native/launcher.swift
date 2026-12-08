import Foundation
import Darwin

// A stable app identity for the core daemon, so macOS privacy controls can allow
// its backup writes to the external Storage0 disk. It only starts and supervises
// the Python daemon; it reads no data and holds no credentials.
var env = ProcessInfo.processInfo.environment
let home: String = {
    if let envHome = env["HOME"], !envHome.isEmpty {
        return envHome
    }
    return FileManager.default.homeDirectoryForCurrentUser.path
}()
let homeURL = URL(fileURLWithPath: home, isDirectory: true)
let state = homeURL.appendingPathComponent(".local/share/butler-core")
let runtime = Bundle.main.bundleURL.deletingLastPathComponent()
var signalHandlers: [DispatchSourceSignal] = []

func expandAbsolutePath(_ raw: String?, home: String) -> String? {
    guard let value = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !value.isEmpty else {
        return nil
    }
    let expanded: String
    if value == "~" {
        expanded = home
    } else if value.hasPrefix("~/") {
        expanded = home + String(value.dropFirst())
    } else {
        expanded = value
    }
    return expanded.hasPrefix("/") ? expanded : nil
}

func normalizeNodeBin(_ raw: String?, home: String) -> String? {
    guard let expanded = expandAbsolutePath(raw, home: home) else {
        return nil
    }
    var url = URL(fileURLWithPath: expanded)
    var isDir: ObjCBool = false
    let exists = FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir)
    if url.lastPathComponent == "node" || (exists && !isDir.boolValue) {
        url = url.deletingLastPathComponent()
    }
    return url.path
}

func isValidSchema(_ value: Any?) -> Bool {
    guard let value = value else { return true }
    guard let num = value as? NSNumber else { return false }
    return CFGetTypeID(num) != CFBooleanGetTypeID() && num.intValue == 1 && Double(num.intValue) == num.doubleValue
}

func parseNvmNodeRank(_ name: String) -> (Int, Int, Int, Int)? {
    guard name.hasPrefix("v") else { return nil }
    let parts = name.dropFirst().split(separator: ".", omittingEmptySubsequences: false)
    guard parts.count == 2 || parts.count == 3 else { return nil }
    for part in parts {
        guard !part.isEmpty, part.allSatisfy({ $0.isASCII && $0.isNumber }) else { return nil }
    }
    guard let major = Int(parts[0]), let minor = Int(parts[1]) else { return nil }
    let patch: Int
    if parts.count == 3 {
        guard let parsedPatch = Int(parts[2]) else { return nil }
        patch = parsedPatch
    } else {
        patch = 0
    }
    if (major == 24 && minor >= 16) || (major == 26 && minor >= 1) {
        return (2, major, minor, patch)
    }
    if major == 22 {
        return (1, major, minor, patch)
    }
    return nil
}

func resolveNodeBin(home: String, env: [String: String]) -> String? {
    let fm = FileManager.default
    if let override = normalizeNodeBin(env["BUTLER_NODE_BIN"], home: home) {
        return override
    }
    let configPath = expandAbsolutePath(env["BUTLER_RUNTIME_CONFIG"], home: home)
        ?? (home + "/.local/share/butler-core/runtime.json")
    if let attrs = try? fm.attributesOfItem(atPath: configPath),
       (attrs[.type] as? FileAttributeType) == .typeRegular,
       ((attrs[.size] as? NSNumber)?.intValue ?? Int.max) <= 65536,
       let data = try? Data(contentsOf: URL(fileURLWithPath: configPath)),
       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
       isValidSchema(obj["schema"]),
       let configured = normalizeNodeBin(obj["node_bin"] as? String, home: home),
       fm.isExecutableFile(atPath: "\(configured)/node") {
        return configured
    }
    let nvmRoot = home + "/.nvm/versions/node"
    if let entries = try? fm.contentsOfDirectory(atPath: nvmRoot) {
        var best: ((Int, Int, Int, Int), String)? = nil
        for entry in entries {
            guard let rank = parseNvmNodeRank(entry) else { continue }
            let binDir = "\(nvmRoot)/\(entry)/bin"
            guard fm.isExecutableFile(atPath: "\(binDir)/node") else { continue }
            if let current = best {
                if rank > current.0 { best = (rank, binDir) }
            } else {
                best = (rank, binDir)
            }
        }
        if let found = best {
            return found.1
        }
    }
    for candidate in ["\(home)/.openclaw/tools/node/bin", "\(home)/.nvm/current/bin", "/opt/homebrew/bin", "/usr/local/bin"] {
        if fm.isExecutableFile(atPath: "\(candidate)/node") {
            return candidate
        }
    }
    return nil
}

func buildPath(_ entries: [String?]) -> String {
    var seen = Set<String>()
    var result: [String] = []
    for entry in entries {
        guard let value = entry, !value.isEmpty else { continue }
        if seen.insert(value).inserted {
            result.append(value)
        }
    }
    return result.joined(separator: ":")
}

try? FileManager.default.createDirectory(at: state.appendingPathComponent("logs"), withIntermediateDirectories: true,
                                         attributes: [.posixPermissions: 0o700])
let process = Process()
process.executableURL = runtime.appendingPathComponent(".venv/bin/python")
process.arguments = ["-m", "butler_core.cli", "daemon", "--state", state.path]
let nodeBin = resolveNodeBin(home: home, env: env)
env["PATH"] = buildPath([nodeBin, "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
env["PYTHONDONTWRITEBYTECODE"] = "1"
env["PYTHONUNBUFFERED"] = "1"
process.environment = env
process.currentDirectoryURL = runtime
let logPath = state.appendingPathComponent("logs/core.log")
if !FileManager.default.fileExists(atPath: logPath.path) {
    FileManager.default.createFile(atPath: logPath.path, contents: nil, attributes: [.posixPermissions: 0o600])
}
guard let log = FileHandle(forWritingAtPath: logPath.path) else { exit(70) }
log.seekToEndOfFile()
process.standardOutput = log
process.standardError = log
process.terminationHandler = { ended in exit(ended.terminationStatus) }
do {
    try process.run()
} catch {
    exit(71)
}
for sig in [SIGTERM, SIGINT] {
    signal(sig, SIG_IGN)
    let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    source.setEventHandler { if process.isRunning { process.terminate() } else { exit(0) } }
    source.resume()
    signalHandlers.append(source)
}
dispatchMain()
