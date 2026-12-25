import AppKit
import Foundation

// Native macOS Menu Bar controller for GPU Pulse multi-server GPU monitor.

struct ConfigInfo {
    let projectDir: String
    let cliPath: String
    let configPath: String
    let logPath: String
    let appBundlePath: String
    let launchAgentPath: String
    let launchAgentLabel = "com.gpupulse.menubar"

    static func resolve() -> ConfigInfo {
        let projectDir: String
        let plistDir = Bundle.main.object(forInfoDictionaryKey: "GPUPulseProjectDir") as? String ?? ""
        if plistDir == "@BUNDLED@", let resPath = Bundle.main.resourcePath {
            projectDir = (resPath as NSString).appendingPathComponent("app")
        } else if !plistDir.isEmpty {
            projectDir = plistDir
        } else {
            projectDir = FileManager.default.currentDirectoryPath
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return ConfigInfo(
            projectDir: projectDir,
            cliPath: (projectDir as NSString).appendingPathComponent("gpu-pulse"),
            configPath: (projectDir as NSString).appendingPathComponent("config.json"),
            logPath: (projectDir as NSString).appendingPathComponent("run/server.log"),
            appBundlePath: Bundle.main.bundlePath,
            launchAgentPath: (home as NSString).appendingPathComponent("Library/LaunchAgents/com.gpupulse.menubar.plist")
        )
    }

    func serverURL() -> URL {
        var host = "127.0.0.1"
        var port = 8765
        if let data = FileManager.default.contents(atPath: configPath),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let srv = obj["server"] as? [String: Any] {
            if let h = srv["host"] as? String, !h.isEmpty {
                host = (h == "0.0.0.0" || h == "::") ? "127.0.0.1" : h
            }
            if let p = srv["port"] as? Int {
                port = p
            }
        }
        return URL(string: "http://\(host):\(port)")!
    }
}

struct LiveSummary {
    let running: Bool
    let demoEnabled: Bool
    let nodesOnline: Int
    let nodesTotal: Int
    let gpusFree: Int
    let gpusTotal: Int
    let avgUtil: Double
    let maxTemp: Int
    let alertCount: Int
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let cfg = ConfigInfo.resolve()
    private var statusItem: NSStatusItem!
    private var pollTimer: Timer?
    private var summary = LiveSummary(
        running: false,
        demoEnabled: false,
        nodesOnline: 0,
        nodesTotal: 0,
        gpusFree: 0,
        gpusTotal: 0,
        avgUtil: 0,
        maxTemp: 0,
        alertCount: 0
    )

    private var statusInfoItem: NSMenuItem!
    private var openWebItem: NSMenuItem!
    private var toggleServiceItem: NSMenuItem!
    private var restartServiceItem: NSMenuItem!
    private var demoToggleItem: NSMenuItem!
    private var loginAutoStartItem: NSMenuItem!

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Enforce single instance: if already running, open dashboard and exit.
        if let bid = Bundle.main.bundleIdentifier {
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bid)
                .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
            if !others.isEmpty {
                NSWorkspace.shared.open(cfg.serverURL())
                NSApp.terminate(nil)
                return
            }
        }

        setupStatusBar()
        // Auto-start backend on app launch if not already running.
        runCLI(["start"]) { [weak self] _ in
            self?.refreshStatus()
        }

        pollTimer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            self?.refreshStatus()
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openDashboard(nil)
        return true
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        updateStatusButton()

        let menu = NSMenu()
        menu.delegate = self

        statusInfoItem = NSMenuItem(title: "正在检测服务状态...", action: nil, keyEquivalent: "")
        statusInfoItem.isEnabled = false
        menu.addItem(statusInfoItem)

        openWebItem = NSMenuItem(title: "打开监控网页", action: #selector(openDashboard(_:)), keyEquivalent: "o")
        openWebItem.target = self
        menu.addItem(openWebItem)

        menu.addItem(NSMenuItem.separator())

        toggleServiceItem = NSMenuItem(title: "启动监控服务", action: #selector(toggleService(_:)), keyEquivalent: "s")
        toggleServiceItem.target = self
        menu.addItem(toggleServiceItem)

        restartServiceItem = NSMenuItem(title: "重启监控服务", action: #selector(restartService(_:)), keyEquivalent: "r")
        restartServiceItem.target = self
        menu.addItem(restartServiceItem)

        menu.addItem(NSMenuItem.separator())

        demoToggleItem = NSMenuItem(title: "演示模式（模拟 4 台服务器）", action: #selector(toggleDemoMode(_:)), keyEquivalent: "")
        demoToggleItem.target = self
        menu.addItem(demoToggleItem)

        loginAutoStartItem = NSMenuItem(title: "开机登录时自动启动", action: #selector(toggleLoginAutoStart(_:)), keyEquivalent: "")
        loginAutoStartItem.target = self
        menu.addItem(loginAutoStartItem)

        menu.addItem(NSMenuItem.separator())

        let editCfgItem = NSMenuItem(title: "打开配置文件 (config.json)", action: #selector(openConfig(_:)), keyEquivalent: "")
        editCfgItem.target = self
        menu.addItem(editCfgItem)

        let openLogItem = NSMenuItem(title: "查看运行日志", action: #selector(openLogs(_:)), keyEquivalent: "")
        openLogItem.target = self
        menu.addItem(openLogItem)

        let openDirItem = NSMenuItem(title: "在访达中打开项目目录", action: #selector(openProjectFolder(_:)), keyEquivalent: "")
        openDirItem.target = self
        menu.addItem(openDirItem)

        menu.addItem(NSMenuItem.separator())

        let quitStopItem = NSMenuItem(title: "停止服务并退出", action: #selector(quitAndStop(_:)), keyEquivalent: "q")
        quitStopItem.target = self
        menu.addItem(quitStopItem)

        let quitOnlyItem = NSMenuItem(title: "仅退出菜单栏（保持后台运行）", action: #selector(quitKeepRunning(_:)), keyEquivalent: "")
        quitOnlyItem.target = self
        menu.addItem(quitOnlyItem)

        statusItem.menu = menu
    }

    func menuWillOpen(_ menu: NSMenu) {
        updateMenuUI()
        refreshStatus()
    }

    private func updateStatusButton() {
        guard let button = statusItem.button else { return }
        let symbolName = summary.running ? "cpu.fill" : "cpu"
        if let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: "GPU Pulse") {
            let cfgSym = NSImage.SymbolConfiguration(pointSize: 13, weight: .medium)
            button.image = img.withSymbolConfiguration(cfgSym)
            button.image?.isTemplate = true
            button.imagePosition = .imageLeading
        }

        if summary.running {
            if summary.gpusTotal > 0 {
                let utilInt = Int(summary.avgUtil.rounded())
                let alertMark = summary.alertCount > 0 ? " !" : ""
                button.title = " \(summary.gpusFree)/\(summary.gpusTotal)空 · \(utilInt)%\(alertMark)"
            } else {
                button.title = " 运行中"
            }
            button.appearsDisabled = false
        } else {
            button.title = " 已停止"
            button.appearsDisabled = true
        }
    }

    private func updateMenuUI() {
        let urlStr = cfg.serverURL().absoluteString
        openWebItem.title = "打开监控网页 (\(urlStr.replacingOccurrences(of: "http://", with: "")))"

        if summary.running {
            let mode = summary.demoEnabled ? "演示" : "正式"
            statusInfoItem.title = "● 运行中（\(mode)）· \(summary.nodesOnline)/\(summary.nodesTotal) 节点 · \(summary.gpusFree)/\(summary.gpusTotal) 空闲卡 · \(summary.maxTemp)°C"
            toggleServiceItem.title = "停止监控服务"
            restartServiceItem.isEnabled = true
            demoToggleItem.isEnabled = true
            demoToggleItem.state = summary.demoEnabled ? .on : .off
        } else {
            statusInfoItem.title = "○ 监控服务已停止"
            toggleServiceItem.title = "启动监控服务"
            restartServiceItem.isEnabled = false
            demoToggleItem.isEnabled = false
            demoToggleItem.state = .off
        }

        loginAutoStartItem.state = FileManager.default.fileExists(atPath: cfg.launchAgentPath) ? .on : .off
    }

    private func refreshStatus() {
        let snapURL = cfg.serverURL().appendingPathComponent("api/snapshot")
        var req = URLRequest(url: snapURL)
        req.timeoutInterval = 1.8

        URLSession.shared.dataTask(with: req) { [weak self] data, response, error in
            guard let self = self else { return }
            var next = LiveSummary(
                running: false,
                demoEnabled: false,
                nodesOnline: 0,
                nodesTotal: 0,
                gpusFree: 0,
                gpusTotal: 0,
                avgUtil: 0,
                maxTemp: 0,
                alertCount: 0
            )
            if error == nil,
               let http = response as? HTTPURLResponse,
               http.statusCode == 200,
               let data = data,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let cluster = obj["cluster"] as? [String: Any] {
                let alerts = obj["alerts"] as? [[String: Any]] ?? []
                next = LiveSummary(
                    running: true,
                    demoEnabled: (obj["demo_enabled"] as? Bool) ?? false,
                    nodesOnline: (cluster["nodes_online"] as? Int) ?? 0,
                    nodesTotal: (cluster["nodes_total"] as? Int) ?? 0,
                    gpusFree: (cluster["gpus_free"] as? Int) ?? 0,
                    gpusTotal: (cluster["gpus_total"] as? Int) ?? 0,
                    avgUtil: (cluster["avg_gpu_util"] as? Double) ?? 0,
                    maxTemp: (cluster["max_temp_c"] as? Int) ?? 0,
                    alertCount: alerts.count
                )
            }

            DispatchQueue.main.async {
                self.summary = next
                self.updateStatusButton()
                self.updateMenuUI()
            }
        }.resume()
    }

    private func runCLI(_ args: [String], completion: ((Int32) -> Void)? = nil) {
        DispatchQueue.global(qos: .userInitiated).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            proc.arguments = [self.cfg.cliPath] + args
            proc.currentDirectoryURL = URL(fileURLWithPath: self.cfg.projectDir)
            proc.standardOutput = Pipe()
            proc.standardError = Pipe()
            var code: Int32 = -1
            do {
                try proc.run()
                proc.waitUntilExit()
                code = proc.terminationStatus
            } catch {
                code = -1
            }
            DispatchQueue.main.async {
                completion?(code)
            }
        }
    }

    // MARK: - Actions

    @objc private func openDashboard(_ sender: Any?) {
        if summary.running {
            NSWorkspace.shared.open(cfg.serverURL())
        } else {
            runCLI(["start"]) { [weak self] _ in
                guard let self = self else { return }
                self.refreshStatus()
                NSWorkspace.shared.open(self.cfg.serverURL())
            }
        }
    }

    @objc private func toggleService(_ sender: Any?) {
        let action = summary.running ? "stop" : "start"
        runCLI([action]) { [weak self] _ in
            self?.refreshStatus()
        }
    }

    @objc private func restartService(_ sender: Any?) {
        runCLI(["restart"]) { [weak self] _ in
            self?.refreshStatus()
        }
    }

    @objc private func toggleDemoMode(_ sender: Any?) {
        let target = !summary.demoEnabled
        let demoURL = cfg.serverURL().appendingPathComponent("api/demo")
        var req = URLRequest(url: demoURL)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["enabled": target])
        URLSession.shared.dataTask(with: req) { [weak self] _, _, _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                self?.refreshStatus()
            }
        }.resume()
    }

    @objc private func toggleLoginAutoStart(_ sender: Any?) {
        let fm = FileManager.default
        if fm.fileExists(atPath: cfg.launchAgentPath) {
            try? fm.removeItem(atPath: cfg.launchAgentPath)
        } else {
            let dir = (cfg.launchAgentPath as NSString).deletingLastPathComponent
            try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
            let plist: [String: Any] = [
                "Label": cfg.launchAgentLabel,
                "ProgramArguments": ["/usr/bin/open", "-a", cfg.appBundlePath],
                "RunAtLoad": true,
            ]
            if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
                try? data.write(to: URL(fileURLWithPath: cfg.launchAgentPath))
            }
        }
        updateMenuUI()
    }

    @objc private func openConfig(_ sender: Any?) {
        NSWorkspace.shared.open(URL(fileURLWithPath: cfg.configPath))
    }

    @objc private func openLogs(_ sender: Any?) {
        if !FileManager.default.fileExists(atPath: cfg.logPath) {
            let dir = (cfg.logPath as NSString).deletingLastPathComponent
            try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
            FileManager.default.createFile(atPath: cfg.logPath, contents: Data())
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: cfg.logPath))
    }

    @objc private func openProjectFolder(_ sender: Any?) {
        NSWorkspace.shared.open(URL(fileURLWithPath: cfg.projectDir))
    }

    @objc private func quitAndStop(_ sender: Any?) {
        pollTimer?.invalidate()
        runCLI(["stop"]) { _ in
            NSApp.terminate(nil)
        }
    }

    @objc private func quitKeepRunning(_ sender: Any?) {
        pollTimer?.invalidate()
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
