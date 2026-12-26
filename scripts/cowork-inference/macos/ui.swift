import AppKit
import ApplicationServices

var childStatuses: [String: Int] = [:]
var descriptionStatuses: [String: Int] = [:]
var captureChildStatuses = false
var captureDescriptionStatuses = false
var activeNewTaskTitleSeen = false
var textAreaCount = 0

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, name as CFString, &result)
    if captureDescriptionStatuses && name == "AXDescription" {
        let key = String(status.rawValue)
        descriptionStatuses[key] = min((descriptionStatuses[key] ?? 0) + 1, 1_000_000)
    }
    guard status == .success else { return nil }
    return result
}

func field(_ element: AXUIElement, _ name: String) -> String {
    guard let value = attribute(element, name) else { return "" }
    let text = String(describing: value)
    if captureChildStatuses && name == "AXTitle" && text == "New task - Claude" {
        activeNewTaskTitleSeen = true
    }
    return text
}

func descendants(_ element: AXUIElement, depth: Int = 0) -> [AXUIElement] {
    guard depth < 40 else { return [] }
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, "AXChildren" as CFString, &value)
    if captureChildStatuses {
        let key = String(status.rawValue)
        childStatuses[key] = min((childStatuses[key] ?? 0) + 1, 1_000_000)
    }
    let children = status == .success ? (value as? [AXUIElement] ?? []) : []
    return [element] + children.flatMap { descendants($0, depth: depth + 1) }
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}

guard AXIsProcessTrusted() else {
    fail("Accessibility permission is not granted to the automation process")
}
guard let app = NSWorkspace.shared.runningApplications.first(where: {
    $0.bundleURL?.path == "/Applications/Claude.app"
}) else { fail("Claude process is unavailable") }

let application = AXUIElementCreateApplication(app.processIdentifier)
AXUIElementSetMessagingTimeout(application, 2)
var windowValue: CFTypeRef?
let windowStatus = AXUIElementCopyAttributeValue(application, "AXWindows" as CFString, &windowValue)
guard windowStatus == .success else { fail("Claude window is unavailable (AX error \(windowStatus.rawValue))") }
let windows = windowValue as? [AXUIElement] ?? []
guard !windows.isEmpty else { fail("Claude window is unavailable") }
let arguments = Array(CommandLine.arguments.dropFirst())
let labelAttributes = ["AXTitle", "AXDescription", "AXValue", "AXHelp"]
guard let operation = arguments.first else { fail("Expected snapshot, click, or type") }
captureChildStatuses = operation == "type" && arguments.count == 3 && arguments[1] == "Write your prompt to Claude"

if operation == "pid" {
    print(app.processIdentifier)
    exit(0)
}

let controls = windows.flatMap { descendants($0) }
let sheets = controls.filter { field($0, "AXRole") == "AXSheet" }
let activeControls: [AXUIElement]
if let sheet = sheets.last {
    if captureChildStatuses { childStatuses.removeAll() }
    activeControls = descendants(sheet)
} else {
    activeControls = controls
}

if operation == "snapshot" {
    let rows = activeControls.map { element in
        (["AXRole"] + labelAttributes + ["AXEnabled", "AXSelected"]).map {
            field(element, $0)
        }
    }
    do {
        let data = try JSONSerialization.data(withJSONObject: rows)
        FileHandle.standardOutput.write(data)
    } catch {
        fail("Could not encode Accessibility snapshot: \(error)")
    }
    exit(0)
}
if operation == "folder-state" && arguments.count == 2 {
    let pathFields = activeControls.filter {
        field($0, "AXRole") == "AXTextField" && field($0, "AXValue") == arguments[1]
    }
    let focused = pathFields.first.flatMap { attribute($0, "AXFocused") as? Bool }
    let state: [String: Any] = [
        "appActive": app.isActive,
        "goToSheet": activeControls.contains {
            field($0, "AXRole") == "AXStaticText" && field($0, "AXValue") == "Go to:"
        },
        "pathFieldPresent": !pathFields.isEmpty,
        "pathFieldFocused": focused.map { $0 as Any } ?? NSNull(),
        "pickerReady": !sheets.isEmpty && activeControls.contains { element in
            field(element, "AXRole") == "AXButton" &&
                (attribute(element, "AXEnabled") as? Bool) == true &&
                labelAttributes.contains { ["Select Folder", "Choose", "Open"].contains(field(element, $0)) }
        },
        "selectedRows": min(100, activeControls.filter {
            field($0, "AXRole") == "AXRow" && (attribute($0, "AXSelected") as? Bool) == true
        }.count),
        "sheetCount": min(100, sheets.count),
    ]
    guard let data = try? JSONSerialization.data(withJSONObject: state) else {
        fail("Could not encode folder navigation state")
    }
    FileHandle.standardOutput.write(data)
    exit(0)
}

guard arguments.count >= 2 else { fail("Expected a control label") }
let label = arguments[1]
let occurrence = operation == "click-last" ? -1 : 0
let matchingControls = activeControls.filter { element in
    let role = field(element, "AXRole")
    if captureChildStatuses && role == "AXTextArea" {
        textAreaCount = min(textAreaCount + 1, 1_000_000)
    }
    return role == "AXButton" && labelAttributes.contains(where: { field(element, $0) == label })
}
captureDescriptionStatuses = captureChildStatuses
let fallbackControl = activeControls.first { element in
    labelAttributes.contains(where: { field(element, $0) == label })
}
guard let control = (occurrence == -1 ? matchingControls.last : fallbackControl) else {
    if captureChildStatuses {
        let metadata: [String: Any] = [
            "appPid": Int(app.processIdentifier),
            "windows": min(windows.count, 1_000_000),
            "nodes": min(activeControls.count, 1_000_000),
            "sheets": min(sheets.count, 1_000_000),
            "textAreas": textAreaCount,
            "activeNewTaskTitleSeen": activeNewTaskTitleSeen,
            "childStatuses": childStatuses,
            "descriptionStatuses": descriptionStatuses,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: metadata) {
            FileHandle.standardOutput.write(data)
        }
    }
    fail("Control unavailable: \(label)")
}
guard (attribute(control, "AXEnabled") as? Bool) == true else {
    fail("Control disabled: \(label)")
}
if operation == "click" || operation == "click-last" {
    let result = AXUIElementPerformAction(control, "AXPress" as CFString)
    guard result == .success else { fail("AXPress failed for \(label): \(result.rawValue)") }
    print("clicked")
} else if operation == "type" && arguments.count == 3 {
    AXUIElementSetAttributeValue(control, "AXFocused" as CFString, kCFBooleanTrue)
    let result = AXUIElementSetAttributeValue(control, "AXValue" as CFString, arguments[2] as CFString)
    guard result == .success else { fail("AXValue failed for \(label): \(result.rawValue)") }
    print("typed")
} else {
    fail("Expected snapshot, click, or type with prompt")
}
