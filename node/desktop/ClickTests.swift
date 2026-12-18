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
        let rect = CGRect(x: -800, y: 80, width: 640, height: 480)
        let window = Window(pid: 42, id: 100, rect: rect)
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
