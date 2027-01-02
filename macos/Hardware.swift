import Foundation
import IOKit
import Metal

struct Hardware {
    let appleSilicon: Bool?
    let chip: String?
    let memory: UInt64
    let gpu: String?
    let unified: Bool?
    let workingSet: UInt64?
    let registryID: UInt64?

    static func detect() -> Hardware {
        let device = MTLCreateSystemDefaultDevice()
        return Hardware(
            appleSilicon: arm64Support(),
            chip: chipName(),
            memory: ProcessInfo.processInfo.physicalMemory,
            gpu: device?.name,
            unified: device?.hasUnifiedMemory,
            workingSet: device?.recommendedMaxWorkingSetSize,
            registryID: device?.registryID
        )
    }

    // Check the hardware capability, since the process may run under Rosetta.
    private static func arm64Support() -> Bool? {
        var value: Int32 = 0
        var size = MemoryLayout.size(ofValue: value)
        guard sysctlbyname("hw.optional.arm64", &value, &size, nil, 0) == 0 else { return nil }
        return value != 0
    }

    private static func chipName() -> String? {
        var bytes = [CChar](repeating: 0, count: 256)
        var size = bytes.count
        guard sysctlbyname("machdep.cpu.brand_string", &bytes, &size, nil, 0) == 0 else { return nil }
        return String(decoding: bytes.prefix { $0 != 0 }.map { UInt8(bitPattern: $0) }, as: UTF8.self)
    }

    var architecture: String {
        guard let appleSilicon else { return "Unknown architecture" }
        return appleSilicon ? "Apple silicon" : "Intel"
    }

    static func gib(_ bytes: UInt64) -> String {
        String(format: "%.1f GiB", Double(bytes) / 1_073_741_824)
    }

    var details: [String] {
        var rows = [architecture, chip ?? "CPU unavailable", "Physical memory: \(Self.gib(memory))",
                    "Metal: \(gpu ?? "unavailable")"]
        if let unified { rows.append(unified ? "Unified memory" : "Discrete memory") }
        if let workingSet, workingSet > 0 {
            rows.append("Recommended GPU working set: \(Self.gib(workingSet))")
        }
        return rows
    }

    // Optional driver counter. Do not substitute process allocations or another GPU.
    func utilization() -> Int? {
        guard let registryID,
              let matching = IORegistryEntryIDMatching(registryID) else { return nil }
        let service = IOServiceGetMatchingService(kIOMainPortDefault, matching)
        guard service != IO_OBJECT_NULL else { return nil }
        defer { IOObjectRelease(service) }
        let stats = IORegistryEntryCreateCFProperty(
            service, "PerformanceStatistics" as CFString, kCFAllocatorDefault, 0
        )?.takeRetainedValue() as? [String: Any]
        return Self.percent(stats?["Device Utilization %"])
    }

    static func percent(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              (0...100).contains(number.doubleValue) else { return nil }
        return Int(number.doubleValue.rounded())
    }
}
