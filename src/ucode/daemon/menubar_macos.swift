// Native macOS menu bar item for Unity Gateway MDM daemon.
//
// Displays the Databricks logo in the top status bar (`NSStatusBar`) so users can
// check sync status and manually trigger Databricks OAuth sign-in, config refresh,
// or sign-out without opening a terminal.
//
// Security invariants:
// - Runs strictly in the logged-in user's Aqua session (LSUIElement = true).
// - Never reads, stores, or logs access tokens; delegates all auth and IPC to the
//   root-owned Python `ucode.daemon.agent` via direct Process argv (no shell).
// - Drains stdout and stderr concurrently with a bounded watchdog timeout so
//   subprocesses can never deadlock or wedge the UI.
// - Validates that `--python` and `--config` arguments are absolute paths.

import AppKit
import Foundation

struct DaemonStatusPayload: Decodable {
    let ok: Bool
    let status: String
    let workspace: String?
    let user: String?
    let update_time: String?
    let expires_at: String?
    let expired: Bool?
    let error: String?
}

func makeDatabricksMenuBarIcon() -> NSImage {
    let size = NSSize(width: 18, height: 18)
    let image = NSImage(size: size, flipped: false) { _ in
        let path = NSBezierPath()
        // Official Databricks stacked-diamond mark (scaled from databricks.svg into 18x18pt).
        path.move(to: NSPoint(x: 16.62, y: 5.15))
        path.line(to: NSPoint(x: 16.62, y: 7.97))
        path.line(to: NSPoint(x: 16.31, y: 8.16))
        path.line(to: NSPoint(x: 9.00, y: 4.16))
        path.line(to: NSPoint(x: 2.07, y: 7.97))
        path.line(to: NSPoint(x: 2.07, y: 9.61))
        path.line(to: NSPoint(x: 9.00, y: 5.84))
        path.line(to: NSPoint(x: 16.66, y: 9.99))
        path.line(to: NSPoint(x: 16.66, y: 12.77))
        path.line(to: NSPoint(x: 16.35, y: 12.96))
        path.line(to: NSPoint(x: 9.00, y: 8.92))
        path.line(to: NSPoint(x: 2.33, y: 12.58))
        path.line(to: NSPoint(x: 9.00, y: 16.24))
        path.line(to: NSPoint(x: 14.37, y: 13.30))
        path.line(to: NSPoint(x: 14.79, y: 13.53))
        path.line(to: NSPoint(x: 14.79, y: 13.84))
        path.line(to: NSPoint(x: 9.00, y: 17.00))
        path.line(to: NSPoint(x: 1.34, y: 12.85))
        path.line(to: NSPoint(x: 1.34, y: 12.43))
        path.line(to: NSPoint(x: 9.00, y: 8.24))
        path.line(to: NSPoint(x: 15.93, y: 12.05))
        path.line(to: NSPoint(x: 15.93, y: 10.37))
        path.line(to: NSPoint(x: 9.00, y: 6.56))
        path.line(to: NSPoint(x: 1.65, y: 10.60))
        path.line(to: NSPoint(x: 1.34, y: 10.41))
        path.line(to: NSPoint(x: 1.34, y: 7.59))
        path.line(to: NSPoint(x: 9.00, y: 3.44))
        path.line(to: NSPoint(x: 15.93, y: 7.21))
        path.line(to: NSPoint(x: 15.93, y: 5.57))
        path.line(to: NSPoint(x: 9.00, y: 1.76))
        path.line(to: NSPoint(x: 1.65, y: 5.76))
        path.line(to: NSPoint(x: 1.34, y: 5.57))
        path.line(to: NSPoint(x: 1.34, y: 5.15))
        path.line(to: NSPoint(x: 9.00, y: 1.00))
        path.line(to: NSPoint(x: 16.62, y: 5.15))
        path.close()
        NSColor.black.setFill()
        path.fill()
        return true
    }
    // Template image automatically adapts to macOS Light Mode and Dark Mode menu bars.
    image.isTemplate = true
    return image
}

func extractUserErrorMessage(_ rawStderr: String, fallback: String) -> String {
    let prefix = "ug-signin-agent:"
    let lines = rawStderr.components(separatedBy: .newlines)
    for line in lines.reversed() {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.hasPrefix(prefix) {
            let detail = String(trimmed.dropFirst(prefix.count))
                .trimmingCharacters(in: .whitespacesAndNewlines)
            if !detail.isEmpty {
                if detail.contains("rate_limited") {
                    return "Please wait a few seconds before trying again."
                }
                return String(detail.prefix(300))
            }
        }
    }
    return fallback
}

final class UGMenuBarDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let pythonPath: String
    private let configPath: String

    private var statusItem: NSStatusItem!
    private let menu = NSMenu()
    private let headerItem = NSMenuItem(title: "Unity Gateway: Checking...", action: nil, keyEquivalent: "")
    private let workspaceItem = NSMenuItem(title: "Workspace: -", action: nil, keyEquivalent: "")
    private let expiresItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private var signInItem: NSMenuItem!
    private var signOutItem: NSMenuItem!

    private let statusQueue = DispatchQueue(label: "com.databricks.ugmenubar.status", qos: .utility)
    private let actionQueue = DispatchQueue(label: "com.databricks.ugmenubar.action", qos: .userInitiated)
    private var busyLabel: String?
    private var refreshInFlight = false
    private var lastStatus: DaemonStatusPayload?
    private var timer: Timer?

    init(pythonPath: String, configPath: String) {
        self.pythonPath = pythonPath
        self.configPath = configPath
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = statusItem.button {
            button.image = makeDatabricksMenuBarIcon()
            button.imagePosition = .imageOnly
            button.toolTip = "Databricks Unity Gateway"
        }

        headerItem.isEnabled = false
        workspaceItem.isEnabled = false
        expiresItem.isEnabled = false
        expiresItem.isHidden = true

        signInItem = NSMenuItem(
            title: "Sign In to Databricks...",
            action: #selector(handleSignInClicked),
            keyEquivalent: ""
        )
        signInItem.target = self

        signOutItem = NSMenuItem(
            title: "Sign Out",
            action: #selector(handleSignOutClicked),
            keyEquivalent: ""
        )
        signOutItem.target = self
        signOutItem.isEnabled = false

        menu.delegate = self
        menu.autoenablesItems = false
        menu.addItem(headerItem)
        menu.addItem(workspaceItem)
        menu.addItem(expiresItem)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(signInItem)
        menu.addItem(signOutItem)

        statusItem.menu = menu
        refreshStatusAsync()
        timer = Timer.scheduledTimer(withTimeInterval: 30.0, repeats: true) { [weak self] _ in
            self?.refreshStatusAsync()
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        refreshStatusAsync()
    }

    nonisolated private func runAgent(
        extraArgs: [String],
        timeoutSeconds: Double
    ) -> (exitCode: Int32, stdout: String, stderr: String) {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.arguments = ["-I", "-m", "ucode.daemon.agent", "--config", configPath] + extraArgs
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        do {
            try proc.run()
        } catch {
            return (1, "", "ug-signin-agent: \(error.localizedDescription)")
        }

        // Watchdog ensures a stuck browser login or IPC call cannot wedge the menu bar item.
        let watchdog = DispatchWorkItem {
            if proc.isRunning {
                proc.terminate()
            }
        }
        DispatchQueue.global(qos: .utility).asyncAfter(
            deadline: .now() + timeoutSeconds,
            execute: watchdog
        )

        // Drain stdout and stderr concurrently before waitUntilExit() to prevent pipe deadlock.
        var errData = Data()
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global(qos: .utility).async {
            errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        group.wait()
        proc.waitUntilExit()
        watchdog.cancel()

        let outStr = String(data: outData, encoding: .utf8) ?? ""
        let errStr = String(data: errData, encoding: .utf8) ?? ""
        return (
            proc.terminationStatus,
            outStr.trimmingCharacters(in: .whitespacesAndNewlines),
            errStr.trimmingCharacters(in: .whitespacesAndNewlines)
        )
    }

    private func refreshStatusAsync() {
        guard busyLabel == nil, !refreshInFlight else { return }
        refreshInFlight = true
        statusQueue.async { [weak self] in
            guard let self = self else { return }
            let result = self.runAgent(extraArgs: ["--status-json"], timeoutSeconds: 15.0)
            var parsed: DaemonStatusPayload?
            if let data = result.stdout.data(using: .utf8) {
                parsed = try? JSONDecoder().decode(DaemonStatusPayload.self, from: data)
            }
            DispatchQueue.main.async {
                self.refreshInFlight = false
                self.lastStatus = parsed
                self.updateMenuUI()
            }
        }
    }

    private func updateMenuUI() {
        if let label = busyLabel {
            headerItem.title = "Unity Gateway: \(label)"
            signInItem.isEnabled = false
            signOutItem.isEnabled = false
            return
        }
        guard let st = lastStatus else {
            headerItem.title = "Unity Gateway: Daemon unreachable"
            workspaceItem.title = "Workspace: -"
            expiresItem.isHidden = true
            signInItem.title = "Sign In to Databricks..."
            signInItem.isEnabled = true
            signOutItem.isEnabled = false
            statusItem.button?.toolTip = "Unity Gateway: Daemon unreachable"
            return
        }

        let hostDisplay = st.workspace?.replacingOccurrences(of: "https://", with: "") ?? "-"
        workspaceItem.title = "Workspace: \(hostDisplay)"

        if !st.ok {
            headerItem.title = "Status: Daemon error (\(st.status))"
            expiresItem.isHidden = true
            signInItem.title = "Sign In to Databricks..."
            signInItem.isEnabled = true
            signOutItem.isEnabled = false
            statusItem.button?.toolTip = "Unity Gateway: Daemon error"
            return
        }

        if st.status == "ready" && st.expired != true {
            let userLabel = st.user ?? "Signed in"
            headerItem.title = "Status: Ready (\(userLabel))"
            if let exp = st.expires_at, !exp.isEmpty {
                expiresItem.title = "Expires: \(exp)"
                expiresItem.isHidden = false
            } else {
                expiresItem.isHidden = true
            }
            signInItem.title = "Refresh Config Now"
            signInItem.isEnabled = true
            signOutItem.isEnabled = true
            statusItem.button?.toolTip = "Unity Gateway: Ready (\(userLabel))"
        } else if st.status == "expired" || st.status == "expired_unenforced" || st.expired == true {
            headerItem.title = "Status: Session expired"
            expiresItem.isHidden = true
            signInItem.title = "Sign In to Databricks..."
            signInItem.isEnabled = true
            signOutItem.isEnabled = false
            statusItem.button?.toolTip = "Unity Gateway: Session expired (click to sign in)"
        } else {
            headerItem.title = "Status: Sign-in required"
            expiresItem.isHidden = true
            signInItem.title = "Sign In to Databricks..."
            signInItem.isEnabled = true
            signOutItem.isEnabled = false
            statusItem.button?.toolTip = "Unity Gateway: Sign-in required"
        }
    }

    private func showAlert(title: String, message: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = title
        alert.informativeText = message
        alert.runModal()
    }

    @objc private func handleSignInClicked() {
        guard busyLabel == nil else { return }
        let isRefresh = (lastStatus?.status == "ready" && lastStatus?.expired != true)
        busyLabel = isRefresh ? "Refreshing config..." : "Signing in..."
        let alertTitle = isRefresh ? "Unity Gateway Refresh Failed" : "Unity Gateway Sign-In Failed"
        updateMenuUI()
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let result = self.runAgent(extraArgs: ["--sign-in"], timeoutSeconds: 330.0)
            DispatchQueue.main.async {
                self.busyLabel = nil
                if result.exitCode != 0 {
                    let msg = extractUserErrorMessage(
                        result.stderr,
                        fallback: "Could not sign in or sync configuration."
                    )
                    self.showAlert(title: alertTitle, message: msg)
                }
                self.refreshStatusAsync()
            }
        }
    }

    @objc private func handleSignOutClicked() {
        guard busyLabel == nil else { return }
        busyLabel = "Signing out..."
        updateMenuUI()
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let result = self.runAgent(extraArgs: ["--sign-out"], timeoutSeconds: 30.0)
            DispatchQueue.main.async {
                self.busyLabel = nil
                if result.exitCode != 0 {
                    let msg = extractUserErrorMessage(
                        result.stderr,
                        fallback: "Could not sign out cleanly."
                    )
                    self.showAlert(title: "Unity Gateway Sign-Out Failed", message: msg)
                }
                self.refreshStatusAsync()
            }
        }
    }
}

func parseCLIArgs() -> (String, String)? {
    let args = CommandLine.arguments
    var pythonPath = "/usr/local/unity-gateway/tools/unity-gateway/bin/python"
    var configPath = "/private/etc/unitygateway-daemon/daemon.json"
    var i = 1
    while i < args.count {
        if args[i] == "--python", i + 1 < args.count {
            pythonPath = args[i + 1]
            i += 2
        } else if args[i] == "--config", i + 1 < args.count {
            configPath = args[i + 1]
            i += 2
        } else {
            i += 1
        }
    }
    guard pythonPath.hasPrefix("/"), configPath.hasPrefix("/") else {
        fputs("ug-menubar: --python and --config must be absolute paths.\n", stderr)
        return nil
    }
    return (pythonPath, configPath)
}

guard let (pythonPath, configPath) = parseCLIArgs() else {
    exit(2)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = UGMenuBarDelegate(pythonPath: pythonPath, configPath: configPath)
app.delegate = delegate
app.run()
