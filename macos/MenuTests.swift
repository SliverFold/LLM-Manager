import AppKit

@main
struct MenuTests {
    @MainActor static func main() {
        precondition(MenuBar.dashboardURL([])?.absoluteString == "http://127.0.0.1:3000/")
        for arg in ["0", "65536", "-1", "3000/path", "3000@example.org", ""] {
            precondition(MenuBar.dashboardURL(["--port", arg]) == nil)
        }
        precondition(MenuBar.dashboardURL(["--port"]) == nil)
        precondition(MenuBar.dashboardURL(["--url", "https://example.org"]) == nil)
        let custom = MenuBar.dashboardURL(["--port", "3100"])!
        precondition(custom.absoluteString == "http://127.0.0.1:3100/")

        precondition(Hardware.percent(nil) == nil)
        precondition(Hardware.percent(true) == nil)
        precondition(Hardware.percent("5") == nil)
        precondition(Hardware.percent(-1) == nil)
        precondition(Hardware.percent(101) == nil)
        precondition(Hardware.percent(Double.nan) == nil)
        precondition(Hardware.percent(0) == 0)
        precondition(Hardware.percent(100) == 100)
        precondition(Hardware.percent(8.6) == 9)

        let hardware = Hardware(appleSilicon: nil, chip: nil, memory: 16 << 30,
                                gpu: nil, unified: nil, workingSet: nil, registryID: nil)
        precondition(hardware.utilization() == nil)
        precondition(hardware.details.contains("Metal: unavailable"))
        precondition(hardware.details.contains("Physical memory: 16.0 GiB"))

        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        var samples: [Int?] = [37, nil]
        var urls: [URL] = []
        let controller = ManagerMenu(hardware: hardware, dashboard: custom,
                                     readGPU: { samples.removeFirst() },
                                     openURL: { urls.append($0) })
        let menu = controller.menu
        precondition(samples.count == 2)
        controller.menuWillOpen(menu)
        precondition(controller.activity.title == "GPU activity: 37%")
        controller.menuDidClose(menu)
        controller.menuWillOpen(menu)
        precondition(controller.activity.title == "GPU activity unavailable")
        controller.menuDidClose(menu)
        precondition(urls.isEmpty)
        menu.performActionForItem(at: 0)
        precondition(urls == [custom])
        print("Menu actions, loopback URL validation and GPU fallback checks passed")
    }
}
