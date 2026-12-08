import AppKit
import AVFoundation
import CoreGraphics
import Foundation
import Darwin

// A stable macOS app identity owns camera/microphone permissions for its local
// Python/FFmpeg children. No credentials, media, or personal context leave it.
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let home: String = {
    if let envHome = ProcessInfo.processInfo.environment["HOME"], !envHome.isEmpty {
        return envHome
    }
    return FileManager.default.homeDirectoryForCurrentUser.path
}()
let homeURL = URL(fileURLWithPath: home, isDirectory: true)
let state = homeURL.appendingPathComponent(".local/share/butler-ambient")
let runtime = Bundle.main.bundleURL.deletingLastPathComponent()
let arguments = CommandLine.arguments
let permissionsOnly = arguments.contains("--request-permissions")
let enrollment = arguments.contains("--enroll")
var child: Process?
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

func record(_ value: [String: Any], name: String) {
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys]) {
        let path = state.appendingPathComponent(name)
        try? data.write(to: path, options: .atomic)
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    }
}

func runChild() throws {
    let process = Process()
    process.executableURL = runtime.appendingPathComponent(".venv/bin/python")
    process.arguments = ["-m", "butler_ambient.cli", "--state", state.path,
                         "--config", state.appendingPathComponent("config.json").path]
        + (enrollment ? ["enroll-live", "owner", "Boris", "--prior-agreement"] : ["run"])
    var env = ProcessInfo.processInfo.environment
    let nodeBin = resolveNodeBin(home: home, env: env)
    env["PATH"] = buildPath([nodeBin, "/opt/homebrew/bin", "\(home)/.openclaw/tools/node/npm/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    process.environment = env
    process.currentDirectoryURL = runtime
    let logPath = state.appendingPathComponent("logs/" + (enrollment ? "enrollment.log" : "service.log"))
    FileManager.default.createFile(atPath: logPath.path, contents: nil, attributes: [.posixPermissions: 0o600])
    let log = try FileHandle(forWritingTo: logPath)
    try log.seekToEnd()
    process.standardOutput = log
    process.standardError = log
    process.terminationHandler = { ended in
        record(["operation": enrollment ? "enrollment" : "service", "exit": ended.terminationStatus,
                "time": ISO8601DateFormatter().string(from: Date())], name: enrollment ? "enrollment-result.json" : "service-exit.json")
        exit(ended.terminationStatus)
    }
    child = process
    try process.run()
    for sig in [SIGTERM, SIGINT] {
        signal(sig, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
        source.setEventHandler { if process.isRunning { process.terminate() } else { exit(0) } }
        source.resume()
        signalHandlers.append(source)
    }
}

Task { @MainActor in
    if permissionsOnly || enrollment {
        let camera = AVCaptureDevice.authorizationStatus(for: .video) == .authorized
            ? true : await AVCaptureDevice.requestAccess(for: .video)
        let microphone = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
            ? true : await AVCaptureDevice.requestAccess(for: .audio)
        let screen = CGPreflightScreenCaptureAccess()
        record(["camera": camera, "microphone": microphone, "screen": screen], name: "permissions.json")
        if permissionsOnly { exit(camera && microphone ? 0 : 1) }
        if !camera || !microphone { exit(1) }
    }
    do { try runChild() }
    catch {
        record(["error": "local-runtime-launch-failed"], name: "launcher-error.json")
        exit(1)
    }
}
app.run()
