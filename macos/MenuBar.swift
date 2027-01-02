import AppKit

@MainActor
final class ManagerMenu: NSObject, NSMenuDelegate {
    private let readGPU: () -> Int?
    private let openURL: (URL) -> Void
    private var timer: Timer?
    let menu = NSMenu(title: "LLM Manager")
    let activity = NSMenuItem(title: "GPU activity unavailable", action: nil, keyEquivalent: "")
    private let dashboard: URL

    init(hardware: Hardware, dashboard: URL, readGPU: @escaping () -> Int?,
         openURL: @escaping (URL) -> Void) {
        self.dashboard = dashboard
        self.readGPU = readGPU
        self.openURL = openURL
        super.init()
        menu.delegate = self
        let open = menu.addItem(withTitle: "Open dashboard", action: #selector(openDashboard), keyEquivalent: "o")
        open.target = self
        open.toolTip = dashboard.absoluteString
        menu.addItem(.separator())
        for detail in hardware.details {
            menu.addItem(withTitle: detail, action: nil, keyEquivalent: "")
        }
        menu.addItem(activity)
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit menu bar app", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
    }

    @objc func openDashboard() {
        openURL(dashboard)
    }

    func menuWillOpen(_ menu: NSMenu) {
        refresh()
        timer?.invalidate()
        let update = Timer(timeInterval: 2, target: self, selector: #selector(refresh),
                           userInfo: nil, repeats: true)
        timer = update
        RunLoop.main.add(update, forMode: .eventTracking)
    }

    func menuDidClose(_ menu: NSMenu) {
        timer?.invalidate()
        timer = nil
    }

    @objc private func refresh() {
        activity.title = readGPU().map { "GPU activity: \($0)%" } ?? "GPU activity unavailable"
    }
}

#if !MENU_TESTS
@main
#endif
struct MenuBar {
    @MainActor static func main() {
        let hardware = Hardware.detect()
        let args = Array(CommandLine.arguments.dropFirst())
        if args == ["--check"] {
            for detail in hardware.details { print(detail) }
            print(hardware.utilization().map { "GPU activity: \($0)%" } ?? "GPU activity unavailable")
            return
        }
        guard let dashboard = dashboardURL(args) else {
            FileHandle.standardError.write(Data("Usage: ManagerMenu [--check | --port 3000]\n".utf8))
            exit(2)
        }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let controller = ManagerMenu(hardware: hardware, dashboard: dashboard,
                                     readGPU: hardware.utilization,
                                     openURL: { _ = NSWorkspace.shared.open($0) })
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "LLM"
        item.button?.setAccessibilityLabel("LLM Manager")
        item.button?.toolTip = "LLM Manager — local dashboard and GPU activity"
        item.menu = controller.menu
        withExtendedLifetime((controller, item)) { app.run() }
    }

    static func dashboardURL(_ args: [String]) -> URL? {
        let port: UInt16
        if args.isEmpty {
            port = 3000
        } else if args.count == 2, args[0] == "--port", let value = UInt16(args[1]), value > 0 {
            port = value
        } else {
            return nil
        }
        return URL(string: "http://127.0.0.1:\(port)/")
    }
}
