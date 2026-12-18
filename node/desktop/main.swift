import ScreenCaptureKit
import AppKit
import CryptoKit

struct Action: Decodable {
    let action: String
    let scope: String?
    let actions: [Action]?
    let x, y: Int?
    let text, key: String?
}

struct DesktopError: Error {
    let message: String
    init(_ message: String) { self.message = message }
}

func png(_ bitmap: NSBitmapImageRep) throws -> Data {
    guard let data = bitmap.representation(using: .png, properties: [:])
    else { throw DesktopError("capture_failed: PNG encoding") }
    return data
}

// Keep the same raster calculation for encoding and mapping input pixels.
struct Raster {
    let width, height: Int

    init(_ width: Int, _ height: Int) {
        let ratio = min(1.0, 1920.0 / Double(max(width, height)))
        self.width = max(1, Int((Double(width) * ratio).rounded()))
        self.height = max(1, Int((Double(height) * ratio).rounded()))
    }

    func resize(_ image: CGImage) throws -> NSBitmapImageRep {
        if width == image.width && height == image.height { return NSBitmapImageRep(cgImage: image) }
        guard let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
                                  bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
        else { throw DesktopError("capture_failed: resize") }
        ctx.interpolationQuality = .high
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        guard let scaled = ctx.makeImage() else { throw DesktopError("capture_failed: resize") }
        return NSBitmapImageRep(cgImage: scaled)
    }
}

func encodeScreenshot(_ bitmap: NSBitmapImageRep) throws -> Data {
    // Preserve small, flat UI and text losslessly. Use JPEG only for a substantial saving.
    let lossless = try png(bitmap)
    if lossless.count > 128 * 1024,
       let jpeg = bitmap.representation(using: .jpeg, properties: [.compressionFactor: 0.84]),
       jpeg.count * 4 < lossless.count * 3 { return jpeg }
    return lossless
}

// AppKit fixture: never capture the desktop or post system input.
func demo(_ action: Action) throws -> Data {
    _ = NSApplication.shared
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
        if action.action == "click", let x = action.x, let y = action.y,
           button.frame.contains(NSPoint(x: x, y: 360 - y)) {
            button.performClick(nil)
            if button.state == .on { label.stringValue = "Selected: " + title }
        }
    }
    guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 640, pixelsHigh: 360,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
        bytesPerRow: 0, bitsPerPixel: 0) else { throw DesktopError("Render failed") }
    view.cacheDisplay(in: view.bounds, to: bitmap)
    return try png(bitmap)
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
    // Request extra detail for small windows. The returned image decides the
    // scale used for input, including all clicks in a stable-layout batch.
    var requestedScale: Int { max(rect.width, rect.height) <= 512 ? 2 : 1 }
    var pixelWidth: Int { Int(rect.width * CGFloat(requestedScale)) }
    var pixelHeight: Int { Int(rect.height * CGFloat(requestedScale)) }
    var token: String { "\(pid):\(id):\(rect)" }

    func captureScale(width: Int, height: Int) throws -> Int {
        if width == pixelWidth && height == pixelHeight { return requestedScale }
        // ScreenCaptureKit can deliver the native 1x window for a 2x request.
        // Never infer a scale from aspect ratio alone: the image may be cropped.
        if requestedScale == 2 && CGFloat(width) == rect.width && CGFloat(height) == rect.height {
            return 1
        }
        throw DesktopError("capture_size_mismatch: expected \(pixelWidth)x\(pixelHeight), got \(width)x\(height); do not repeat input")
    }

    func screenPoint(x: Int, y: Int, scale: Int) throws -> CGPoint {
        let raster = Raster(Int(rect.width * CGFloat(scale)), Int(rect.height * CGFloat(scale)))
        let p = CGPoint(x: rect.minX + CGFloat(x) * rect.width / CGFloat(raster.width),
                        y: rect.minY + CGFloat(y) * rect.height / CGFloat(raster.height))
        guard rect.contains(p) else { throw DesktopError("Outside window") }
        return p
    }
}

// The Go session stores this binding privately alongside its single-use frame ID.
// No scale or window identifier is accepted from the model.
func inputScale(previous: String, scope: String, window: Window) throws -> Int {
    if previous == "\(scope):1" { return 1 }
    if previous == "\(scope):2" && window.requestedScale == 2 { return 2 }
    throw DesktopError("window_or_document_changed: request a new screenshot")
}

func frontWindow(_ bundle: String) throws -> Window {
    guard let app = NSWorkspace.shared.frontmostApplication, app.bundleIdentifier == bundle,
          let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]],
          let row = windows.first(where: { $0["kCGWindowLayer"] as? Int == 0 }),
          row["kCGWindowOwnerPID"] as? pid_t == app.processIdentifier,
          let id = row["kCGWindowNumber"] as? CGWindowID,
          let bounds = row["kCGWindowBounds"] as? NSDictionary,
          let rect = CGRect(dictionaryRepresentation: bounds), rect.width > 1, rect.height > 1
    else { throw DesktopError("window_changed: bring the requested window to the front") }
    return Window(pid: app.processIdentifier, id: id, rect: rect)
}

// A window bounds scan alone cannot distinguish a click-through overlay
// (e.g. the Dock) from a panel that actually receives the mouse event.
func validateClick(_ status: AXError, hitPID: pid_t?, point: CGPoint, window: Window,
                   fallback: () throws -> Void) throws {
    guard window.rect.contains(point) else { throw DesktopError("outside_window") }
    switch status {
    case .success:
        guard hitPID == window.pid else { throw DesktopError("click_target_pid_mismatch") }
    case .notImplemented:
        try fallback()
    default:
        throw DesktopError("click_hit_test_failed: AX \(status.rawValue)")
    }
}

func matchesWindow(_ row: [String: Any], hit: Int, expected w: Window) -> Bool {
    guard hit > 0, hit == Int(w.id),
          row["kCGWindowNumber"] as? CGWindowID == w.id,
          row["kCGWindowOwnerPID"] as? pid_t == w.pid,
          row["kCGWindowLayer"] as? Int == 0,
          let bounds = row["kCGWindowBounds"] as? NSDictionary else { return false }
    return CGRect(dictionaryRepresentation: bounds) == w.rect
}

func checkWindowHit(_ p: CGPoint, _ w: Window) throws {
    guard AXIsProcessTrusted(), CGPreflightScreenCaptureAccess() else {
        throw DesktopError("click_permissions_changed")
    }
    guard Thread.isMainThread else { throw DesktopError("click_requires_main_thread") }
    _ = NSApplication.shared
    // Quartz uses top-left global coordinates, AppKit uses bottom-left.
    guard let screen = NSScreen.screens.first,
          let rows = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]],
          let row = rows.first(where: { $0["kCGWindowNumber"] as? CGWindowID == w.id }),
          matchesWindow(row, hit: NSWindow.windowNumber(
              at: NSPoint(x: p.x, y: screen.frame.maxY - p.y), belowWindowWithWindowNumber: 0
          ), expected: w)
    else { throw DesktopError("click_target_obscured_or_changed") }
}

func input(_ a: Action, _ w: Window, scale: Int, bundle: String, fd: Int32) throws {
    guard AXIsProcessTrusted() else { throw DesktopError("accessibility_required: enable Accessibility for xagent-node") }
    if a.action == "click", let x = a.x, let y = a.y {
        let p = try w.screenPoint(x: x, y: y, scale: scale)
        var hit: AXUIElement?
        var pid: pid_t = 0
        let status = AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(p.x), Float(p.y), &hit)
        let hitPID = hit.flatMap { AXUIElementGetPid($0, &pid) == .success ? pid : nil }
        try validateClick(status, hitPID: hitPID, point: p, window: w) {
            try checkWindowHit(p, w)
            FileHandle.standardError.write(Data("click: AX -25208, verified window hit\n".utf8))
        }
        guard try frontWindow(bundle).token == w.token else { throw DesktopError("click_window_changed") }
        try checkActive(fd)
        for kind in [CGEventType.leftMouseDown, .leftMouseUp] {
            guard let e = CGEvent(mouseEventSource: nil, mouseType: kind, mouseCursorPosition: p, mouseButton: .left)
            else { throw DesktopError("Click failed") }
            e.setIntegerValueField(.mouseEventClickState, value: 1)
            e.post(tap: .cghidEventTap)
            if kind == .leftMouseDown { Thread.sleep(forTimeInterval: 0.06) }
        }
    } else {
        let keys: [String: CGKeyCode] = ["enter": 36, "tab": 48, "backspace": 51, "escape": 53]
        let parts = a.action == "type" ? (a.text ?? "").map(String.init) : [""]
        for part in parts {
            try checkActive(fd)
            guard try frontWindow(bundle).token == w.token else { throw DesktopError("window_changed") }
            guard let code = part.isEmpty ? keys[a.key ?? ""] : 0 else { throw DesktopError("Unknown key") }
            for down in [true, false] {
                guard let e = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down) else { throw DesktopError("Key failed") }
                if !part.isEmpty {
                    let chars = Array(part.utf16)
                    e.keyboardSetUnicodeString(stringLength: chars.count, unicodeString: chars)
                }
                e.postToPid(w.pid)
            }
        }
    }
}

func read(_ element: AXUIElement, _ name: String) throws -> CFTypeRef? {
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, name as CFString, &value)
    if status == .attributeUnsupported || status == .noValue { return nil }
    guard status == .success else { throw DesktopError("Cannot check batch context") }
    return value
}

// Safari exposes the active URL on AXWebArea, not the containing window.
func webDocument(_ window: AXUIElement) throws -> String {
    var pending = [window]
    for _ in 0..<384 {
        guard let item = pending.popLast() else { break }
        let role = try read(item, kAXRoleAttribute) as? String
        if role == "AXWebArea" {
            if let url = try read(item, "AXURL") as? URL { return url.absoluteString }
            break
        }
        if role == "AXToolbar" { continue }
        pending.append(contentsOf: try read(item, kAXChildrenAttribute) as? [AXUIElement] ?? [])
    }
    throw DesktopError("Cannot establish Safari page identity")
}

// Compare document identity locally; URLs and titles never enter the protocol.
func batchContext(_ w: Window) throws -> [String] {
    let app = AXUIElementCreateApplication(w.pid)
    AXUIElementSetMessagingTimeout(app, 2)
    guard let element = try read(app, kAXFocusedWindowAttribute),
          CFGetTypeID(element) == AXUIElementGetTypeID() else { throw DesktopError("No focused window") }
    let window = element as! AXUIElement
    guard try read(window, kAXModalAttribute) as? Bool != true,
          (try read(window, "AXSheets") as? [Any] ?? []).isEmpty,
          try read(window, kAXSubroleAttribute) as? String != kAXDialogSubrole
    else { throw DesktopError("Dialog opened during batch") }
    var result = try [kAXTitleAttribute, kAXDocumentAttribute].map { try read(window, $0) as? String ?? "" }
    if NSRunningApplication(processIdentifier: w.pid)?.bundleIdentifier == "com.apple.Safari" {
        result.append(try webDocument(window))
    }
    return result
}

// The cancellation pipe becomes readable on timeout or disconnect.
func checkActive(_ fd: Int32) throws {
    var p = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
    if poll(&p, 1, 0) != 0 { throw DesktopError("desktop_cancelled") }
}

// Retry only a transient read, using the same target. Never retry dispatch or upload.
func captureOnceMore<T>(observe: Bool, _ read: () throws -> T) throws -> T {
    do { return try read() }
    catch let error as DesktopError where observe && (
        error.message.hasPrefix("capture_failed") || error.message.hasPrefix("capture_size_mismatch")
        || error.message == "capture_timeout"
    ) {
        FileHandle.standardError.write(Data("Retrying observation once after \(error.message)\n".utf8))
        Thread.sleep(forTimeInterval: 0.12)
        return try read()
    }
}

@available(macOS 14.0, *)
func screenshot(fd: Int32, target: @escaping (SCShareableContent, SCStreamConfiguration) -> SCContentFilter?) throws -> CGImage {
    try checkActive(fd)
    let done = DispatchSemaphore(value: 0)
    var image: CGImage?
    SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: true) { content, _ in
        let config = SCStreamConfiguration()
        config.showsCursor = false
        guard let content, let filter = target(content, config) else { done.signal(); return }
        SCScreenshotManager.captureImage(contentFilter: filter, configuration: config) { result, _ in
            image = result
            done.signal()
        }
    }
    for _ in 0..<100 {
        try checkActive(fd)
        if done.wait(timeout: .now() + 0.1) == .success {
            guard let image else { throw DesktopError("capture_failed: target unavailable") }
            return image
        }
    }
    throw DesktopError("capture_timeout")
}

@available(macOS 14.0, *)
func capture(_ w: Window, observe: Bool, fd: Int32) throws -> (NSBitmapImageRep, Int) {
    let (image, scale) = try captureOnceMore(observe: observe) {
        let image = try screenshot(fd: fd) { content, config in
            guard let window = content.windows.first(where: { $0.windowID == w.id && $0.owningApplication?.processID == w.pid })
            else { return nil }
            config.width = w.pixelWidth
            config.height = w.pixelHeight
            config.ignoreShadowsSingleWindow = true
            return SCContentFilter(desktopIndependentWindow: window)
        }
        return (image, try w.captureScale(width: image.width, height: image.height))
    }
    return (try Raster(image.width, image.height).resize(image), scale)
}

@available(macOS 14.0, *)
func captureDisplay(fd: Int32) throws -> Data {
    let id = CGMainDisplayID()
    let bounds = CGDisplayBounds(id)
    let size = Raster(Int(bounds.width), Int(bounds.height))
    let image = try captureOnceMore(observe: true) {
        let image = try screenshot(fd: fd) { content, config in
            guard let display = content.displays.first(where: { $0.displayID == id }) else { return nil }
            config.width = size.width
            config.height = size.height
            return SCContentFilter(display: display, excludingWindows: [])
        }
        guard image.width == size.width, image.height == size.height,
              id == CGMainDisplayID(), CGDisplayBounds(id) == bounds
        else { throw DesktopError("capture_size_mismatch: display changed") }
        return image
    }
    return try encodeScreenshot(NSBitmapImageRep(cgImage: image))
}

// Only an opaque digest is returned to Go. Titles and URLs remain local.

func scope(_ w: Window) throws -> String {
    let context = try [w.token] + batchContext(w)
    return Data(SHA256.hash(data: try JSONEncoder().encode(context))).base64EncodedString()
}

// A read-only capture cannot authorize input, even after permissions change.
func observationScope(_ action: String, trusted: Bool, context: () throws -> String) throws -> String {
    if !trusted {
        guard action == "observe" else { throw DesktopError("accessibility_required: run xagent-node doctor") }
        return "read-only"
    }
    if action == "observe" { return (try? context()) ?? "read-only" }
    return try context()
}

func live(_ target: String, _ previous: String, _ action: Action, _ fd: Int32) throws -> (String, Data) {
    guard #available(macOS 14.0, *) else { throw DesktopError("desktop_requires_macos_14") }
    guard CGPreflightScreenCaptureAccess() else { throw DesktopError("screen_recording_required: run xagent-node doctor") }
    if action.scope == "display" {
        guard target == "frontmost", action.action == "observe" else { throw DesktopError("invalid_display_request") }
        return ("read-only", try captureDisplay(fd: fd))
    }
    guard let bundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier,
          target == "frontmost" || target == bundle else { throw DesktopError("target_not_frontmost") }
    let w = try frontWindow(bundle)
    let initial = try observationScope(action.action, trusted: AXIsProcessTrusted()) { try scope(w) }
    if initial == "read-only" {
        try checkActive(fd)
        let (bitmap, _) = try capture(w, observe: action.action == "observe", fd: fd)
        guard try frontWindow(bundle).token == w.token else {
            throw DesktopError("window_changed_during_capture")
        }
        return (initial, try encodeScreenshot(bitmap))
    }
    if action.action != "observe" {
        let scale = try inputScale(previous: previous, scope: initial, window: w)
        let steps = action.actions ?? [action]
        for (index, step) in steps.enumerated() {
            guard try frontWindow(bundle).token == w.token, try scope(w) == initial
            else { throw DesktopError("batch_interrupted: window or document changed") }
            try checkActive(fd)
            try input(step, w, scale: scale, bundle: bundle, fd: fd)
            let last = index == steps.count - 1
            Thread.sleep(forTimeInterval: last ? (step.action == "type" ? 0.15 : 0.45) : 0.18)
        }
    }
    guard try frontWindow(bundle).token == w.token, try scope(w) == initial
    else { throw DesktopError("window_or_document_changed_after_action") }
    let (bitmap, scale) = try capture(w, observe: action.action == "observe", fd: fd)
    guard try frontWindow(bundle).token == w.token, try scope(w) == initial
    else { throw DesktopError("window_or_document_changed_during_capture") }
    if scale > 1 { markDenseTargets(bitmap) }
    return ("\(initial):\(scale)", try encodeScreenshot(bitmap))
}

@_cdecl("xa_request_permissions")
public func requestDesktopPermissions() {
    guard #available(macOS 14.0, *) else { return }
    autoreleasepool {
        if !AXIsProcessTrusted() {
            let prompt = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
            _ = AXIsProcessTrustedWithOptions([prompt: true] as CFDictionary)
        }
        if !CGPreflightScreenCaptureAccess() {
            _ = CGRequestScreenCaptureAccess()
        }
    }
}

@_cdecl("xa_permissions")
public func permissions() -> Int32 {
    var flags: Int32 = 0
    if #available(macOS 14.0, *) { flags |= 4 }
    if AXIsProcessTrusted() { flags |= 1 }
    if CGPreflightScreenCaptureAccess() { flags |= 2 }
    return flags
}

@_cdecl("xa_step")
public func desktopStep(_ target: UnsafePointer<CChar>, _ previous: UnsafePointer<CChar>,
                        _ json: UnsafePointer<CChar>, _ fd: Int32,
                        _ output: UnsafeMutablePointer<UnsafeMutableRawPointer?>) -> Int32 {
    autoreleasepool {
        do {
            let action = try JSONDecoder().decode(Action.self, from: Data(String(cString: json).utf8))
            let app = String(cString: target)
            try checkActive(fd)
            let (scope, image) = try app == "demo" ? ("demo", demo(action)) : live(app, String(cString: previous), action, fd)
            let data = Data((scope + "\n").utf8) + image
            guard data.count <= 64 << 20, let buffer = malloc(data.count) else { throw DesktopError("oversized_capture") }
            data.copyBytes(to: buffer.assumingMemoryBound(to: UInt8.self), count: data.count)
            output.pointee = buffer
            return Int32(data.count)
        } catch {
            let message = (error as? DesktopError)?.message ?? "invalid_desktop_request"
            output.pointee = UnsafeMutableRawPointer(strdup(message))
            return -1
        }
    }
}
