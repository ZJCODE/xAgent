import AppKit

// Pure validation tests. No desktop permissions or live input required.
@main
struct ClickTests {
    static func main() throws {
        let readOnly = try observationScope("observe", trusted: false) { fatalError("AX reached") }
        precondition(readOnly == "read-only")
        let unavailable = try observationScope("observe", trusted: true) { throw DesktopError("AX unavailable") }
        precondition(unavailable == "read-only")
        for kind in ["click", "type", "keypress", "batch"] {
            do {
                _ = try observationScope(kind, trusted: false) { fatalError("AX reached") }
                fatalError("untrusted input")
            } catch let error as DesktopError { precondition(error.message.contains("accessibility_required")) }
        }
        let small = Window(pid: 42, id: 100, rect: CGRect(x: -510, y: 30, width: 440, height: 320))
        precondition(small.pixelWidth == 880 && small.pixelHeight == 640)
        for scale in [1, 2] {
            let actual = try small.captureScale(width: 440 * scale, height: 320 * scale)
            precondition(actual == scale)
            let bound = try inputScale(previous: "same:\(actual)", scope: "same", window: small)
            let center = try small.screenPoint(x: 220 * scale, y: 160 * scale, scale: bound)
            precondition(center == CGPoint(x: -290, y: 190))
            let outside = try? small.screenPoint(x: 440 * scale, y: 0, scale: bound)
            precondition(outside == nil)
        }
        for (width, height) in [(440, 640), (880, 320), (439, 320), (440, 319), (220, 160), (660, 480), (881, 640)] {
            let rejected = try? small.captureScale(width: width, height: height)
            precondition(rejected == nil)
        }
        for token in ["changed:1", "same", "same:0", "same:3", "read-only"] {
            let rejected = try? inputScale(previous: token, scope: "same", window: small)
            precondition(rejected == nil)
        }
        let rect = CGRect(x: -800, y: 80, width: 640, height: 480)
        let window = Window(pid: 42, id: 100, rect: rect)
        let largeScale = try window.captureScale(width: 640, height: 480)
        precondition(largeScale == 1)
        let unexpected = try? window.captureScale(width: 320, height: 240)
        precondition(unexpected == nil)
        let huge = Window(pid: 42, id: 101, rect: CGRect(x: -3840, y: 12, width: 3840, height: 2160))
        let resized = Raster(3840, 2160)
        precondition(resized.width == 1920 && resized.height == 1080)
        let portrait = Raster(1080, 3240)
        precondition(portrait.width == 640 && portrait.height == 1920)
        let mapped = try huge.screenPoint(x: 960, y: 540, scale: 1)
        precondition(mapped == CGPoint(x: -1920, y: 1092))
        let outside = try? huge.screenPoint(x: 1920, y: 0, scale: 1)
        precondition(outside == nil)

        var reads = 0
        let recovered = try captureOnceMore(observe: true) {
            reads += 1
            if reads == 1 { throw DesktopError("capture_size_mismatch: transient") }
            return true
        }
        precondition(recovered && reads == 2)
        for (observe, failure, count) in [(true, "capture_timeout", 2), (false, "capture_failed", 1),
                                          (true, "desktop_cancelled", 1), (true, "screen_recording_required", 1)] {
            reads = 0
            let result: Bool? = try? captureOnceMore(observe: observe) {
                reads += 1
                throw DesktopError(failure)
            }
            precondition(result == nil && reads == count)
        }
        let point = CGPoint(x: -500, y: 120)
        let row: [String: Any] = ["kCGWindowNumber": NSNumber(value: 100), "kCGWindowOwnerPID": NSNumber(value: 42),
                                  "kCGWindowLayer": 0, "kCGWindowBounds": rect.dictionaryRepresentation]
        precondition(matchesWindow(row, hit: 100, expected: window))
        for hit in [0, 101] { // Unknown hit or an overlay, including same-process panels.
            precondition(!matchesWindow(row, hit: hit, expected: window))
        }
        for (key, value) in [("kCGWindowOwnerPID", 43), ("kCGWindowLayer", 1), ("kCGWindowNumber", 101)] {
            var changed = row
            changed[key] = NSNumber(value: value)
            precondition(!matchesWindow(changed, hit: 100, expected: window))
        }
        let moved = Window(pid: 42, id: 100, rect: rect.offsetBy(dx: 1, dy: 0))
        precondition(!matchesWindow(row, hit: 100, expected: moved))

        var attempts = 0
        func allowed(_ status: AXError, _ pid: pid_t?, _ p: CGPoint, _ covered: Bool = false) -> Bool {
            do {
                try validateClick(status, hitPID: pid, point: p, window: window) {
                    attempts += 1
                    if covered { throw DesktopError("covered") }
                }
                return true
            } catch { return false }
        }
        precondition(allowed(.success, 42, point))
        precondition(!allowed(.success, 43, point))
        precondition(!allowed(.success, nil, point))
        precondition(!allowed(.notImplemented, nil, .zero))
        for error in [AXError.apiDisabled, .cannotComplete, .failure, .invalidUIElement, .noValue] {
            precondition(!allowed(error, nil, point))
        }
        precondition(attempts == 0)
        precondition(allowed(.notImplemented, nil, point))
        precondition(!allowed(.notImplemented, nil, point, true))
        precondition(attempts == 2)
    }
}
