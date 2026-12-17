import AppKit

struct Action: Decodable {
    let type: String
    let actions: [Action]?
    let x, y: Int?
    let text, key: String?
}

func stop(_ reason: String) -> Never {
    FileHandle.standardError.write(Data((reason + "\n").utf8))
    exit(1)
}

func send(_ token: String, _ bitmap: NSBitmapImageRep) {
    guard let png = bitmap.representation(using: .png, properties: [:]) else { stop("PNG failed") }
    let header = Data((token + "\n").utf8)
    var length = UInt32(header.count + png.count).bigEndian
    withUnsafeBytes(of: &length) { FileHandle.standardOutput.write(Data($0)) }
    FileHandle.standardOutput.write(header)
    FileHandle.standardOutput.write(png)
}

// AppKit fixture: never capture the desktop or post system input.
func demo(_ action: Action) {
    let view = NSView(frame: NSRect(x: 0, y: 0, width: 640, height: 360))
    view.wantsLayer = true
    view.layer?.backgroundColor = NSColor.white.cgColor
    let label = NSTextField(labelWithString: "Choose a destination")
    label.frame = NSRect(x: 50, y: 235, width: 540, height: 54)
    label.font = .systemFont(ofSize: 30)
    label.textColor = .black
    view.addSubview(label)
    for (i, title) in ["Paris", "Tokyo", "Rome"].enumerated() {
        let button = NSButton(checkboxWithTitle: title, target: nil, action: nil)
        button.frame = NSRect(x: 45 + i * 190, y: 115, width: 165, height: 70)
        button.font = .systemFont(ofSize: 24)
        button.appearance = NSAppearance(named: .aqua)
        view.addSubview(button)
        if action.type == "click", let x = action.x, let y = action.y,
           button.frame.contains(NSPoint(x: x, y: 360 - y)) {
            button.performClick(nil)
            if button.state == .on { label.stringValue = "Selected: " + title }
        }
    }
    guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 640, pixelsHigh: 360,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
        bytesPerRow: 0, bitsPerPixel: 0) else { stop("Render failed") }
    view.cacheDisplay(in: view.bounds, to: bitmap)
    send("demo", bitmap)
}

// Find repeated solid-color tiles using only the screenshot. Work on a
// subsampled raster so the search is bounded even on a Retina display.
func markDenseTargets(_ bitmap: NSBitmapImageRep) {
    guard let bytes = bitmap.bitmapData, bitmap.bitsPerPixel == 32 else { return }
    let stride = 3, width = bitmap.pixelsWide / stride, height = bitmap.pixelsHigh / stride
    var visited = [Bool](repeating: false, count: width * height)
    var tiles: [CGRect] = []
    var queue: [Int] = []
    func pixel(_ i: Int) -> UnsafeMutablePointer<UInt8> {
        bytes + (i / width) * stride * bitmap.bytesPerRow + (i % width) * stride * 4
    }
    for start in visited.indices where !visited[start] {
        let seed = pixel(start)
        var left = start % width, right = left, top = start / width, bottom = top
        queue.removeAll(keepingCapacity: true)
        queue.append(start)
        visited[start] = true
        var index = 0
        while index < queue.count {
            let i = queue[index], x = i % width, y = i / width
            index += 1
            left = min(left, x); right = max(right, x)
            top = min(top, y); bottom = max(bottom, y)
            for n in [i - width, i + width, i - 1, i + 1] {
                guard visited.indices.contains(n), !visited[n], abs(n % width - x) <= 1 else { continue }
                let p = pixel(n)
                if abs(Int(seed[0])-Int(p[0])) <= 6 && abs(Int(seed[1])-Int(p[1])) <= 6 &&
                    abs(Int(seed[2])-Int(p[2])) <= 6 && abs(Int(seed[3])-Int(p[3])) <= 6 {
                    visited[n] = true
                    queue.append(n)
                }
            }
        }
        let w = right-left+1, h = bottom-top+1
        guard w*stride >= 78, h*stride >= 78, abs(w-h) <= max(w,h)/5,
              queue.count * 2 >= w*h else { continue }
        tiles.append(CGRect(x: left*stride, y: top*stride, width: w*stride, height: h*stride))
    }
    guard tiles.count >= 6, let context = NSGraphicsContext(bitmapImageRep: bitmap) else { return }
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    defer { NSGraphicsContext.restoreGraphicsState() }
    for tile in tiles {
        let similar = tiles.filter { abs($0.width-tile.width) < 10 && abs($0.height-tile.height) < 10 }
        guard similar.count >= 6 else { continue }
        let label = "\(Int(tile.midX)),\(Int(tile.midY))" as NSString
        let attributes: [NSAttributedString.Key:Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .semibold),
            .foregroundColor: NSColor.cyan, .backgroundColor: NSColor.black
        ]
        let size = label.size(withAttributes: attributes)
        label.draw(at: CGPoint(x: tile.midX-size.width/2, y: CGFloat(bitmap.pixelsHigh)-tile.maxY+4),
                   withAttributes: attributes)
    }
}

struct Window {
    let pid: pid_t
    let id: CGWindowID
    let rect: CGRect
    // Preserve Retina detail for compact windows. Model coordinates always
    // refer to the exact PNG sent for this window geometry.
    var pixelScale: CGFloat { max(rect.width, rect.height) <= 512 ? 2 : 1 }
    var token: String { "\(pid):\(id):\(rect)" }
}

func frontWindow(_ bundle: String) -> Window {
    guard let app = NSWorkspace.shared.frontmostApplication, app.bundleIdentifier == bundle,
          let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]],
          let row = windows.first(where: { $0["kCGWindowLayer"] as? Int == 0 }),
          row["kCGWindowOwnerPID"] as? pid_t == app.processIdentifier,
          let id = row["kCGWindowNumber"] as? CGWindowID,
          let bounds = row["kCGWindowBounds"] as? NSDictionary,
          let rect = CGRect(dictionaryRepresentation: bounds), rect.width > 1, rect.height > 1
    else { stop("Bring the requested application window to the front") }
    return Window(pid: app.processIdentifier, id: id, rect: rect)
}

func input(_ a: Action, _ w: Window, bundle: String) {
    guard AXIsProcessTrusted() else { stop("Accessibility permission required") }
    if a.type == "click", let x = a.x, let y = a.y {
        let p = CGPoint(x: w.rect.minX + CGFloat(x) / w.pixelScale,
                        y: w.rect.minY + CGFloat(y) / w.pixelScale)
        guard w.rect.contains(p) else { stop("Outside window") }
        var hit: AXUIElement?
        var pid: pid_t = 0
        guard AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(p.x), Float(p.y), &hit) == .success,
              let hit, AXUIElementGetPid(hit, &pid) == .success, pid == w.pid,
              frontWindow(bundle).token == w.token
        else { stop("Click target changed or inaccessible") }
        for kind in [CGEventType.leftMouseDown, .leftMouseUp] {
            guard let e = CGEvent(mouseEventSource: nil, mouseType: kind, mouseCursorPosition: p, mouseButton: .left)
            else { stop("Click failed") }
            e.setIntegerValueField(.mouseEventClickState, value: 1)
            e.post(tap: .cghidEventTap)
            if kind == .leftMouseDown { Thread.sleep(forTimeInterval: 0.06) }
        }
    } else {
        let keys: [String: CGKeyCode] = ["enter": 36, "tab": 48, "backspace": 51, "escape": 53]
        let parts = a.type == "type" ? (a.text ?? "").map(String.init) : [""]
        for part in parts {
            guard let code = part.isEmpty ? keys[a.key ?? ""] : 0 else { stop("Unknown key") }
            for down in [true, false] {
                guard let e = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down) else { stop("Key failed") }
                if !part.isEmpty {
                    let chars = Array(part.utf16)
                    e.keyboardSetUnicodeString(stringLength: chars.count, unicodeString: chars)
                }
                e.postToPid(w.pid)
            }
        }
    }
}

func read(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, name as CFString, &value)
    if status == .attributeUnsupported || status == .noValue { return nil }
    guard status == .success else { stop("Cannot check batch context") }
    return value
}

// Safari exposes the active URL on AXWebArea, not the containing window.
func webDocument(_ window: AXUIElement) -> String {
    var pending = [window]
    for _ in 0..<384 {
        guard let item = pending.popLast() else { break }
        let role = read(item, kAXRoleAttribute) as? String
        if role == "AXWebArea" {
            if let url = read(item, "AXURL") as? URL { return url.absoluteString }
            break
        }
        if role == "AXToolbar" { continue }
        pending.append(contentsOf: read(item, kAXChildrenAttribute) as? [AXUIElement] ?? [])
    }
    stop("Cannot establish Safari page identity")
}

// Compare document identity locally; URLs and titles never enter the protocol.
func batchContext(_ w: Window) -> [String] {
    let app = AXUIElementCreateApplication(w.pid)
    guard let element = read(app, kAXFocusedWindowAttribute),
          CFGetTypeID(element) == AXUIElementGetTypeID() else { stop("No focused window") }
    let window = element as! AXUIElement
    guard read(window, kAXModalAttribute) as? Bool != true,
          (read(window, "AXSheets") as? [Any] ?? []).isEmpty,
          read(window, kAXSubroleAttribute) as? String != kAXDialogSubrole
    else { stop("Dialog opened during batch") }
    var result = [kAXTitleAttribute, kAXDocumentAttribute].map { read(window, $0) as? String ?? "" }
    if NSRunningApplication(processIdentifier: w.pid)?.bundleIdentifier == "com.apple.Safari" {
        result.append(webDocument(window))
    }
    return result
}

struct WindowScope: Equatable {
    let token: String
    let document: [String]
}

struct DesktopSession {
    var previous: WindowScope?
    var grant: WindowScope?
}

func ask(_ bundle: String, _ steps: [Action], _ raw: Data, canGrant: Bool) -> Bool {
    let alert = NSAlert()
    alert.messageText = "xAgent · " + bundle
    alert.informativeText = "Allow this step and send the resulting window screenshot to the Agent workspace and model?\n" + String(decoding: raw, as: UTF8.self)
    if steps.contains(where: { $0.type == "click" }) {
        alert.informativeText += "\nThis uses the system mouse. Keep the target window in front."
    }
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Allow once")
    if canGrant {
        alert.informativeText += "\nSession access lets all users of this Agent capture and control this window without further prompts for the remaining session (up to 5 minutes). Switch windows to interrupt control. Restart the node to revoke access."
        alert.addButton(withTitle: "Allow this window for session")
    }
    let choice = alert.runModal()
    guard choice == .alertSecondButtonReturn || (canGrant && choice == .alertThirdButtonReturn)
    else { stop("Denied") }
    alert.window.orderOut(nil)
    // Let the confirmation sheet leave the foreground. Only wait while the
    // helper is still active; never force another application into focus.
    for _ in 0..<15 {
        Thread.sleep(forTimeInterval: 0.02)
        if NSWorkspace.shared.frontmostApplication?.processIdentifier != getpid() { break }
    }
    return choice == .alertThirdButtonReturn
}

func live(_ bundle: String, _ session: inout DesktopSession, _ action: Action, _ raw: Data) throws {
    let w = frontWindow(bundle)

    let steps = action.actions ?? [action]
    let scope = AXIsProcessTrusted() ? WindowScope(token: w.token, document: batchContext(w)) : nil
    if action.type != "screenshot" && (scope == nil || session.previous != scope) {
        stop("The observed window or document has changed")
    }
    if session.grant == nil || session.grant != scope {
        session.grant = nil
        if ask(bundle, steps, raw, canGrant: scope != nil) { session.grant = scope }
    }
    if let scope, batchContext(w) != scope.document { stop("Document changed during approval") }
    guard frontWindow(bundle).token == w.token else { stop("Window changed") }
    if action.type != "screenshot" {
        let context = steps.count > 1 ? batchContext(w) : nil
        for (index, step) in steps.enumerated() {
            if index > 0 {
                guard frontWindow(bundle).token == w.token, batchContext(w) == context
                else { stop("Batch interrupted; earlier actions may have executed") }
            }
            input(step, w, bundle: bundle)
            let last = index == steps.count - 1
            Thread.sleep(forTimeInterval: last ? (step.type == "type" ? 0.15 : 0.45) : 0.18)
        }
    }
    guard frontWindow(bundle).token == w.token else { stop("Window changed after action") }
    if let grant = session.grant, batchContext(w) != grant.document {
        stop("Authorized document changed; input may have executed")
    }
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: dir) }
    let file = dir.appendingPathComponent("frame.png")
    let capture = Process()
    capture.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    capture.arguments = ["-x", "-o", "-l\(w.id)", file.path]
    try capture.run()
    capture.waitUntilExit()
    guard capture.terminationStatus == 0, let image = NSImage(contentsOf: file),
          let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(w.rect.width * w.pixelScale), pixelsHigh: Int(w.rect.height * w.pixelScale),
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
          let context = NSGraphicsContext(bitmapImageRep: bitmap) else { stop("Screen recording permission or capture failed") }
    NSGraphicsContext.current = context
    context.cgContext.scaleBy(x: w.pixelScale, y: w.pixelScale)
    image.draw(in: CGRect(origin: .zero, size: w.rect.size))
    NSGraphicsContext.current = nil
    if let grant = session.grant {
        guard frontWindow(bundle).token == grant.token, batchContext(w) == grant.document
        else { stop("Window changed during capture") }
    }
    if action.type == "screenshot" && w.pixelScale > 1 { markDenseTargets(bitmap) }
    session.previous = scope
    send(w.token, bitmap)
}

guard CommandLine.arguments.count == 3, CommandLine.arguments[2] == "--session"
else { stop("Start via xagent-node computer") }
let target = CommandLine.arguments[1]
_ = NSApplication.shared
var session = DesktopSession()
while let line = readLine() {
    try autoreleasepool {
        let raw = Data(line.utf8)
        let action = try JSONDecoder().decode(Action.self, from: raw)
        if target == "demo" {
            demo(action)
        } else {
            let bundle: String
            if target == "frontmost" {
                guard let current = NSWorkspace.shared.frontmostApplication?.bundleIdentifier,
                      !current.isEmpty else { stop("No frontmost application") }
                bundle = current
            } else {
                bundle = target
            }
            try live(bundle, &session, action, raw)
        }
    }
}
