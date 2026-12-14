import AppKit
import ApplicationServices
import Darwin
import Foundation
import ImageIO
import ScreenCaptureKit
import Vision

// Signals request cancellation; the normal control flow always releases the mouse.
nonisolated(unsafe) private var cancelled = false

private struct Failure: Error {
    let message: String
    init(_ message: String) { self.message = message }
}

private func emit(_ value: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]) {
        FileHandle.standardOutput.write(data + Data([10]))
    }
}

private func normalized(_ text: String) -> String {
    text.folding(options: [.diacriticInsensitive, .caseInsensitive], locale: Locale(identifier: "pt_BR"))
        .components(separatedBy: CharacterSet.letters.inverted).filter { !$0.isEmpty }.joined(separator: " ")
}

private struct Button {
    let window: SCWindow
    let point: CGPoint
    let label: String
    let rect: CGRect
}

private struct ErrorDialogMatch {
    let window: SCWindow
    let errorText: String
    let dismissLabel: String?
    let dismissPoint: CGPoint?
}

private struct Analysis {
    let matches: [(String, CGRect)]
    let phase: String
    let hasChallengeUI: Bool
    let errorText: String?
    let dismissButton: (label: String, rect: CGRect)?
    let texts: [String]
}

private struct RGB {
    let r: Int
    let g: Int
    let b: Int
}

private struct ButtonGeom {
    let minX: Int
    let maxX: Int
    let minY: Int
    let maxY: Int
    let sampleY: Int
    let baseRGB: RGB
}

@available(macOS 14.0, *)
private final class MouseDriver {
    private let source = CGEventSource(stateID: .hidSystemState)
    private(set) var lastPt: CGPoint
    private var eventNumber: Int64 = Int64.random(in: 2000...25000)

    init(initial: CGPoint) {
        self.lastPt = initial
    }

    func post(
        _ type: CGEventType,
        _ point: CGPoint,
        clickState: Int64 = 0,
        pressure: Double = 0.0,
        useEventNumber: Bool = false
    ) throws {
        guard let event = CGEvent(
            mouseEventSource: source,
            mouseType: type,
            mouseCursorPosition: point,
            mouseButton: .left
        ) else {
            throw Failure("Falha ao criar evento de mouse")
        }
        let dx = Int64(point.x.rounded() - lastPt.x.rounded())
        let dy = Int64(point.y.rounded() - lastPt.y.rounded())
        if dx != 0 || dy != 0 {
            event.setIntegerValueField(.mouseEventDeltaX, value: dx)
            event.setIntegerValueField(.mouseEventDeltaY, value: dy)
        }
        if clickState > 0 {
            event.setIntegerValueField(.mouseEventClickState, value: clickState)
        }
        event.setDoubleValueField(.mouseEventPressure, value: pressure)
        if useEventNumber {
            event.setIntegerValueField(.mouseEventNumber, value: eventNumber)
        }
        event.post(tap: .cghidEventTap)
        lastPt = point
    }

    func moveSmooth(to target: CGPoint) async throws {
        let start = lastPt
        let dist = hypot(target.x - start.x, target.y - start.y)
        let steps = max(12, min(40, Int(dist / 12.0)))
        let ctrl = CGPoint(
            x: (start.x + target.x) * 0.5 + Double.random(in: -30...30),
            y: (start.y + target.y) * 0.5 + Double.random(in: -25...25)
        )
        for i in 1...steps {
            if cancelled { return }
            let t = Double(i) / Double(steps)
            let u = t < 0.5 ? 4 * t * t * t : 1 - pow(-2 * t + 2, 3) / 2
            let x = (1 - u) * (1 - u) * start.x + 2 * (1 - u) * u * ctrl.x + u * u * target.x
            let y = (1 - u) * (1 - u) * start.y + 2 * (1 - u) * u * ctrl.y + u * u * target.y
            try post(.mouseMoved, CGPoint(x: x, y: y))
            try await Task.sleep(nanoseconds: UInt64(Double.random(in: 8_000_000...18_000_000)))
        }
    }

    func nextClickSequence() {
        eventNumber += 1
    }
}

@available(macOS 14.0, *)
@main
private struct PressHold {
    private static let executable = "/Applications/Roblox.app/Contents/MacOS/RobloxPlayer"
    private static let labels: Set<String> = [
        "press hold", "press and hold", "pressione e segure", "pressionar e segurar",
        "clique e segure", "mantenha pressionado"
    ]
    private static let errorIndicators: [String] = [
        "join error", "http error", "a http error has occurred", "error code",
        "codigo de erro", "erro ao entrar", "erro de conexao", "connection failed",
        "disconnected", "desconectado", "unable to join", "nao foi possivel entrar",
        "failed to connect", "falha ao conectar", "please close the client",
        "ocorreu um erro http"
    ]
    private static let dismissPriority: [String] = [
        "cancel", "cancelar", "leave", "sair", "ok", "close", "fechar"
    ]

    private static func analyze(_ image: CGImage) throws -> Analysis {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["pt-BR", "en-US"]
        request.usesLanguageCorrection = true
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])

        var phase = "unknown"
        var matches: [(String, CGRect)] = []
        var hasChallengeUI = false
        var errorLines: [String] = []
        var dismissCandidates: [String: (String, CGRect)] = [:]
        var allTexts: [String] = []

        for observation in request.results ?? [] {
            guard let text = observation.topCandidates(1).first, text.confidence >= 0.65,
                  !text.string.isEmpty else { continue }
            allTexts.append(text.string)
            let value = normalized(text.string)
            if labels.contains(value) {
                matches.append((text.string, observation.boundingBox))
                hasChallengeUI = true
            }
            if value.contains("hold the button") || value.contains("confirm you re human") ||
               value.contains("reference id") || value.contains("pressione") ||
               value.contains("segure") || value.contains("seguranca") || value == "security" {
                hasChallengeUI = true
            }
            if value.contains("try again") || value.contains("tente novamente") {
                // Only treat as Press and Hold retry when not accompanied by a Join Error modal.
                phase = "retry"
            } else if phase != "retry" {
                if ["verified", "you are verified", "verification complete", "verification successful",
                    "verificado", "verificacao concluida"].contains(value) {
                    phase = "verified"
                    hasChallengeUI = true
                } else if phase != "verified" && ["release", "release to continue", "solte", "solte o botao"].contains(value) {
                    phase = "release"
                    hasChallengeUI = true
                }
            }
            if errorIndicators.contains(where: { value.contains($0) }) {
                errorLines.append(text.string)
            }
            if dismissPriority.contains(value), dismissCandidates[value] == nil {
                dismissCandidates[value] = (text.string, observation.boundingBox)
            }
        }

        let dismissChosen = dismissPriority.compactMap { dismissCandidates[$0] }.first
        let errorSummary = errorLines.isEmpty ? nil : errorLines.joined(separator: " | ")
        if errorSummary != nil && !hasChallengeUI {
            phase = "error_dialog"
        }
        return Analysis(
            matches: matches,
            phase: phase,
            hasChallengeUI: hasChallengeUI,
            errorText: errorSummary,
            dismissButton: dismissChosen,
            texts: allTexts
        )
    }

    private static func recognizeFile(_ path: String) throws {
        guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            throw Failure("Não foi possível ler a captura de tela")
        }
        let analysis = try analyze(image)
        let matches = analysis.matches
        guard matches.count <= 1 else { throw Failure("Mais de um botão Press and Hold na captura") }
        guard let (label, rect) = matches.first else {
            var payload: [String: Any] = [
                "status": "not_found",
                "phase": analysis.phase,
                "width": image.width,
                "height": image.height,
            ]
            if let err = analysis.errorText {
                payload["error_dialog"] = true
                payload["error_text"] = err
            }
            if let btn = analysis.dismissButton {
                payload["dismiss_button"] = btn.label
                payload["dismiss_x"] = Int((btn.rect.midX * Double(image.width)).rounded())
                payload["dismiss_y"] = Int(((1 - btn.rect.midY) * Double(image.height)).rounded())
            }
            emit(payload)
            return
        }
        emit(["status": "found", "phase": analysis.phase, "label": label, "width": image.width, "height": image.height,
              "x": Int((rect.midX * Double(image.width)).rounded()),
              "y": Int(((1 - rect.midY) * Double(image.height)).rounded())])
    }

    @MainActor
    private static func officialApp(_ pid: pid_t) throws -> NSRunningApplication {
        guard let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated,
              app.bundleIdentifier == "com.roblox.RobloxPlayer",
              app.executableURL?.standardizedFileURL.path == executable else {
            throw Failure("O PID não pertence ao Roblox oficial em /Applications/Roblox.app")
        }
        return app
    }

    private static func permissions() -> [String: Any] {
        ["accessibility": AXIsProcessTrusted(), "screen_recording": CGPreflightScreenCaptureAccess()]
    }

    private static func requirePermissions() throws {
        guard AXIsProcessTrusted() else {
            throw Failure("Autorize Acessibilidade nos Ajustes do Sistema > Privacidade e Segurança para o aplicativo que executa a CLI/helper")
        }
        guard CGPreflightScreenCaptureAccess() else {
            throw Failure("Autorize Gravação de Tela nos Ajustes do Sistema > Privacidade e Segurança para o aplicativo que executa a CLI/helper")
        }
    }

    private static func windowsFor(_ pid: pid_t, windowID: CGWindowID? = nil) async throws -> [SCWindow] {
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        return content.windows.filter {
            $0.owningApplication?.processID == pid && $0.windowLayer == 0 &&
            $0.frame.width >= 200 && $0.frame.height >= 100 &&
            (windowID == nil || $0.windowID == windowID)
        }
    }

    private static func image(_ window: SCWindow) async throws -> CGImage {
        let config = SCStreamConfiguration()
        config.width = Int(ceil(window.frame.width * 2))
        config.height = Int(ceil(window.frame.height * 2))
        // Without scaling, a 1x display is padded into the requested 2x image, corrupting OCR coordinates.
        config.scalesToFit = true
        config.showsCursor = false
        config.ignoreShadowsSingleWindow = true
        return try await SCScreenshotManager.captureImage(
            contentFilter: SCContentFilter(desktopIndependentWindow: window), configuration: config
        )
    }

    private static func button(_ pid: pid_t, windowID: CGWindowID? = nil) async throws -> Button? {
        let windows = try await windowsFor(pid, windowID: windowID)
        var candidates: [Button] = []
        for window in windows {
            let captured = try await image(window)
            for (label, rect) in try analyze(captured).matches {
                // Vision uses a lower-left normalized origin; CGEvents use global top-left points.
                let point = CGPoint(x: window.frame.minX + rect.midX * window.frame.width,
                                    y: window.frame.minY + (1 - rect.midY) * window.frame.height)
                guard window.frame.insetBy(dx: 8, dy: 8).contains(point) else { continue }
                candidates.append(Button(window: window, point: point, label: label, rect: rect))
            }
        }
        // Never guess between two independently recognized buttons/windows.
        guard candidates.count <= 1 else { throw Failure("Mais de um botão Press and Hold encontrado; interação bloqueada") }
        return candidates.first
    }

    private static func detectErrorDialog(_ pid: pid_t) async throws -> ErrorDialogMatch? {
        let windows = try await windowsFor(pid)
        for window in windows {
            let captured = try await image(window)
            let analysis = try analyze(captured)
            if analysis.matches.isEmpty, !analysis.hasChallengeUI, let errText = analysis.errorText {
                var dismissPt: CGPoint? = nil
                var dismissLabel: String? = nil
                if let btn = analysis.dismissButton {
                    let pt = CGPoint(x: window.frame.minX + btn.rect.midX * window.frame.width,
                                     y: window.frame.minY + (1 - btn.rect.midY) * window.frame.height)
                    if window.frame.insetBy(dx: 6, dy: 6).contains(pt) {
                        dismissPt = pt
                        dismissLabel = btn.label
                    }
                }
                return ErrorDialogMatch(window: window, errorText: errText, dismissLabel: dismissLabel, dismissPoint: dismissPt)
            }
        }
        return nil
    }

    private static func pixelData(_ image: CGImage) -> (width: Int, height: Int, bytesPerRow: Int, data: [UInt8])? {
        let w = image.width
        let h = image.height
        let bpr = w * 4
        var buf = [UInt8](repeating: 0, count: h * bpr)
        guard let cs = CGColorSpace(name: CGColorSpace.sRGB),
              let ctx = CGContext(
                data: &buf, width: w, height: h, bitsPerComponent: 8, bytesPerRow: bpr,
                space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
              ) else { return nil }
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        return (w, h, bpr, buf)
    }

    private static func colorDist(_ a: RGB, _ b: RGB) -> Int {
        abs(a.r - b.r) + abs(a.g - b.g) + abs(a.b - b.b)
    }

    private static func isNearWhiteOrGray(_ c: RGB) -> Bool {
        c.r > 215 && c.g > 215 && c.b > 215
    }

    private static func detectButtonGeom(_ image: CGImage, textRect: CGRect) -> ButtonGeom? {
        guard let px = pixelData(image) else { return nil }
        let w = px.width, h = px.height, bpr = px.bytesPerRow, d = px.data
        func rgbAt(_ x: Int, _ y: Int) -> RGB {
            let off = y * bpr + x * 4
            return RGB(r: Int(d[off]), g: Int(d[off + 1]), b: Int(d[off + 2]))
        }
        let rx0 = max(0, Int(textRect.minX * Double(w)))
        let rx1 = min(w - 1, Int(textRect.maxX * Double(w)))
        let ryTop = max(0, Int((1.0 - textRect.maxY) * Double(h)))
        let ryBot = min(h - 1, Int((1.0 - textRect.minY) * Double(h)))
        let cx = (rx0 + rx1) / 2

        var seedPt: (Int, Int, RGB)? = nil
        for y in stride(from: ryTop, through: ryBot, by: 2) {
            for x in stride(from: rx0 + 8, through: max(rx0 + 8, rx1 - 8), by: 8) {
                let c = rgbAt(x, y)
                if !isNearWhiteOrGray(c) {
                    seedPt = (x, y, c)
                    break
                }
            }
            if seedPt != nil { break }
        }
        guard let (sx, sy0, seed) = seedPt else { return nil }
        var topY = sy0
        while topY > 0 && colorDist(rgbAt(sx, topY - 1), seed) < 40 { topY -= 1 }
        var botY = sy0
        while botY < h - 1 && colorDist(rgbAt(sx, botY + 1), seed) < 40 { botY += 1 }
        let btnH = botY - topY
        guard btnH >= 24 && btnH <= 200 else { return nil }

        // Sample the clean upper interior band inside the button, clear of centered label glyphs.
        let sampleY = topY + max(6, min(14, btnH / 6))
        let baseRGB = rgbAt(cx, sampleY)
        guard !isNearWhiteOrGray(baseRGB) else { return nil }
        var minX = cx
        while minX > 0 && colorDist(rgbAt(minX - 1, sampleY), baseRGB) < 40 { minX -= 1 }
        var maxX = cx
        while maxX < w - 1 && colorDist(rgbAt(maxX + 1, sampleY), baseRGB) < 40 { maxX += 1 }
        let btnW = maxX - minX
        guard btnW >= 120 && btnW <= (w * 85) / 100 else { return nil }
        return ButtonGeom(minX: minX, maxX: maxX, minY: topY, maxY: botY, sampleY: sampleY, baseRGB: baseRGB)
    }

    private static func measureFill(_ image: CGImage, geom: ButtonGeom) -> (filledRatio: Double, rightFilled: Bool)? {
        guard let px = pixelData(image) else { return nil }
        let w = px.width, h = px.height, bpr = px.bytesPerRow, d = px.data
        guard geom.sampleY >= 0, geom.sampleY < h, geom.maxX < w else { return nil }
        func rgbAt(_ x: Int, _ y: Int) -> RGB {
            let off = y * bpr + x * 4
            return RGB(r: Int(d[off]), g: Int(d[off + 1]), b: Int(d[off + 2]))
        }
        let inset = 8
        let x0 = geom.minX + inset
        let x1 = geom.maxX - inset
        guard x1 > x0 + 8 else { return nil }
        let total = x1 - x0 + 1
        var changed = 0
        for x in x0...x1 {
            if colorDist(rgbAt(x, geom.sampleY), geom.baseRGB) > 45 {
                changed += 1
            }
        }
        let leftRGB = rgbAt(x0 + 4, geom.sampleY)
        let rightRGB = rgbAt(x1 - 4, geom.sampleY)
        let rightChanged = colorDist(rightRGB, geom.baseRGB) > 45 && colorDist(rightRGB, leftRGB) < 45
        return (Double(changed) / Double(total), rightChanged)
    }

    private static func exposedToProcess(_ point: CGPoint, pid: pid_t) -> Bool {
        // Roblox's embedded WebView may not expose AX elements. WindowServer still supplies
        // front-to-back window ownership across normal application windows (layer == 0),
        // ignoring full-screen system layers like Dock (layer 20) or Screenshot (layer 24).
        guard let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                       kCGNullWindowID) as? [[String: Any]] else { return false }
        for window in windows {
            guard let layer = window[kCGWindowLayer as String] as? Int, layer == 0,
                  let alpha = window[kCGWindowAlpha as String] as? Double, alpha > 0,
                  let bounds = window[kCGWindowBounds as String] as? [String: Any],
                  let rect = CGRect(dictionaryRepresentation: bounds as CFDictionary), rect.contains(point),
                  let owner = window[kCGWindowOwnerPID as String] as? Int else { continue }
            return owner == Int(pid)
        }
        return false
    }

    @MainActor
    private static func activateAndWait(_ app: NSRunningApplication, timeoutMs: Int = 1200) async -> Bool {
        if !app.isActive {
            app.activate()
        }
        let steps = max(1, timeoutMs / 50)
        for _ in 0..<steps {
            if cancelled || app.isTerminated { return false }
            if app.isActive {
                try? await Task.sleep(nanoseconds: 120_000_000)
                return app.isActive && !app.isTerminated
            }
            try? await Task.sleep(nanoseconds: 50_000_000)
        }
        return app.isActive && !app.isTerminated
    }

    private static func verifyExposed(_ point: CGPoint, pid: pid_t) throws {
        let system = AXUIElementCreateSystemWide()
        var element: AXUIElement?
        let hitResult = AXUIElementCopyElementAtPosition(system, Float(point.x), Float(point.y), &element)
        var hitPID: pid_t = 0
        let axConfirms = hitResult == .success && element.map { AXUIElementGetPid($0, &hitPID) == .success && hitPID == pid } == true
        guard axConfirms || (hitResult != .success && exposedToProcess(point, pid: pid)) else {
            throw Failure("O botão está coberto por outra janela; interação bloqueada")
        }
    }

    @MainActor
    private static func attempt(_ pid: pid_t, seconds: Double) async throws {
        try requirePermissions()
        let app = try officialApp(pid)
        guard let found = try await button(pid) else {
            if let errDlg = try await detectErrorDialog(pid) {
                var payload: [String: Any] = [
                    "status": "error_dialog",
                    "error_text": errDlg.errorText,
                    "window_id": errDlg.window.windowID,
                ]
                if let btnLabel = errDlg.dismissLabel {
                    payload["dismiss_button"] = btnLabel
                }
                emit(payload)
                return
            }
            emit(["status": "not_found"])
            return
        }
        let wasActive = app.isActive
        guard await activateAndWait(app) else {
            emit(["status": "occluded"])
            return
        }
        guard !cancelled, app.isActive, !app.isTerminated else { throw Failure("Roblox perdeu o foco antes da interação") }
        var target = found
        if !wasActive {
            guard let refreshed = try await button(pid, windowID: found.window.windowID) else {
                emit(["status": "not_found"])
                return
            }
            guard hypot(refreshed.point.x - found.point.x, refreshed.point.y - found.point.y) < 12 else {
                emit(["status": "window_moved"])
                return
            }
            target = refreshed
        }
        guard !cancelled, app.isActive else { throw Failure("Interação cancelada antes de pressionar") }

        let initialImg = try await image(target.window)
        let geom = detectButtonGeom(initialImg, textRect: target.rect)
        let clickPt: CGPoint
        if let geom = geom {
            let midImgX = Double(geom.minX + geom.maxX) * 0.5
            let midImgY = Double(geom.minY + geom.maxY) * 0.5
            let rawPt = CGPoint(
                x: target.window.frame.minX + (midImgX / Double(initialImg.width)) * target.window.frame.width,
                y: target.window.frame.minY + (midImgY / Double(initialImg.height)) * target.window.frame.height
            )
            let jittered = CGPoint(
                x: rawPt.x + Double.random(in: -20...20),
                y: rawPt.y + Double.random(in: -4...4)
            )
            clickPt = target.window.frame.insetBy(dx: 12, dy: 12).contains(jittered) ? jittered : rawPt
        } else {
            clickPt = target.point
        }

        try verifyExposed(clickPt, pid: pid)

        let initialCursor = CGEvent(source: nil)?.location ?? CGPoint(x: clickPt.x - 120, y: clickPt.y + 80)
        let driver = MouseDriver(initial: initialCursor)
        try await driver.moveSmooth(to: clickPt)
        try await Task.sleep(nanoseconds: UInt64(Double.random(in: 140_000_000...240_000_000)))
        guard !cancelled, app.isActive, !app.isTerminated else { throw Failure("Interação interrompida antes de pressionar") }

        driver.nextClickSequence()
        try driver.post(.leftMouseDown, clickPt, clickState: 1, pressure: 1.0, useEventNumber: true)
        var released = false
        defer {
            if !released {
                try? driver.post(.leftMouseUp, driver.lastPt, clickState: 1, pressure: 0.0, useEventNumber: true)
            }
        }

        let started = ProcessInfo.processInfo.systemUptime
        var lastOCR = started
        var fullSince: TimeInterval? = nil
        var missingUICount = 0
        var nextDriftAt = Double.random(in: 2.5...4.8)
        var releaseReason = "maximum_duration"
        let pollSleepNs: UInt64 = geom != nil ? 140_000_000 : 250_000_000

        while ProcessInfo.processInfo.systemUptime - started < seconds {
            try await Task.sleep(nanoseconds: pollSleepNs)
            guard !cancelled else { throw Failure("Interação interrompida; botão liberado") }
            guard app.isActive, !app.isTerminated else { throw Failure("Roblox perdeu o foco; botão liberado") }
            let cursor = CGEvent(source: nil)?.location ?? driver.lastPt
            guard hypot(cursor.x - driver.lastPt.x, cursor.y - driver.lastPt.y) < 16 else {
                throw Failure("Cursor movido durante a interação; botão liberado")
            }

            let now = ProcessInfo.processInfo.systemUptime
            let elapsed = now - started
            if elapsed >= nextDriftAt {
                let shifted = CGPoint(
                    x: driver.lastPt.x + Double.random(in: -1.2...1.2),
                    y: driver.lastPt.y + Double.random(in: -0.8...0.8)
                )
                if target.window.frame.insetBy(dx: 10, dy: 10).contains(shifted) {
                    try driver.post(.leftMouseDragged, shifted, clickState: 1, pressure: 1.0, useEventNumber: true)
                }
                nextDriftAt = elapsed + Double.random(in: 3.0...5.5)
            }

            let curWin = (try? await windowsFor(pid, windowID: target.window.windowID).first) ?? target.window
            let frameImg = try await image(curWin)

            if let geom = geom, let fill = measureFill(frameImg, geom: geom) {
                if fill.filledRatio >= 0.985 && fill.rightFilled {
                    if fullSince == nil { fullSince = now }
                    if now - fullSince! >= 0.30 {
                        releaseReason = "fill_complete"
                        break
                    }
                } else {
                    fullSince = nil
                }
            }

            if now - lastOCR >= 0.55 {
                let feedback = try analyze(frameImg)
                lastOCR = ProcessInfo.processInfo.systemUptime
                if ["verified", "retry", "release"].contains(feedback.phase) {
                    releaseReason = "visual_" + feedback.phase
                    break
                }
                if feedback.errorText != nil && !feedback.hasChallengeUI {
                    releaseReason = "error_dialog"
                    break
                }
                missingUICount = feedback.hasChallengeUI ? 0 : missingUICount + 1
                if missingUICount >= 2 {
                    releaseReason = "challenge_closed"
                    break
                }
            }
        }

        try? driver.post(.leftMouseUp, driver.lastPt, clickState: 1, pressure: 0.0, useEventNumber: true)
        released = true
        // This reports input only. Roblox log events remain the authority for game entry.
        emit(["status": "held", "seconds": ProcessInfo.processInfo.systemUptime - started,
              "release_reason": releaseReason, "window_id": target.window.windowID])
    }

    @MainActor
    private static func dismissError(_ pid: pid_t) async throws {
        try requirePermissions()
        let app = try officialApp(pid)
        guard let initial = try await detectErrorDialog(pid),
              let btnLabel = initial.dismissLabel,
              initial.dismissPoint != nil else {
            emit(["status": "not_found"])
            return
        }
        guard await activateAndWait(app) else {
            emit(["status": "not_found"])
            return
        }
        guard !cancelled, app.isActive, !app.isTerminated else { throw Failure("Roblox perdeu o foco antes de fechar o diálogo de erro") }
        guard let refreshed = try await detectErrorDialog(pid), let pt = refreshed.dismissPoint else {
            emit(["status": "not_found"])
            return
        }
        try verifyExposed(pt, pid: pid)
        let cur = CGEvent(source: nil)?.location ?? CGPoint(x: pt.x - 80, y: pt.y + 40)
        let driver = MouseDriver(initial: cur)
        try await driver.moveSmooth(to: pt)
        try await Task.sleep(nanoseconds: 100_000_000)
        driver.nextClickSequence()
        try driver.post(.leftMouseDown, pt, clickState: 1, pressure: 1.0, useEventNumber: true)
        try await Task.sleep(nanoseconds: 75_000_000)
        try driver.post(.leftMouseUp, pt, clickState: 1, pressure: 0.0, useEventNumber: true)
        try await Task.sleep(nanoseconds: 500_000_000)
        emit(["status": "dismissed", "button": refreshed.dismissLabel ?? btnLabel,
              "error_text": refreshed.errorText, "window_id": refreshed.window.windowID])
    }

    @MainActor
    private static func captureWindow(_ pid: pid_t, outputPath: String) async throws {
        try requirePermissions()
        _ = try officialApp(pid)
        guard let window = try await windowsFor(pid).first else {
            emit(["status": "not_found"])
            return
        }
        let captured = try await image(window)
        guard let dest = CGImageDestinationCreateWithURL(
            URL(fileURLWithPath: outputPath) as CFURL, "public.png" as CFString, 1, nil
        ) else {
            throw Failure("Não foi possível criar captura de diagnóstico")
        }
        CGImageDestinationAddImage(dest, captured, nil)
        guard CGImageDestinationFinalize(dest) else {
            throw Failure("Falha ao salvar captura de diagnóstico")
        }
        let analysis = try analyze(captured)
        var payload: [String: Any] = [
            "status": "captured",
            "path": outputPath,
            "window_id": window.windowID,
            "phase": analysis.phase,
            "has_challenge_ui": analysis.hasChallengeUI,
            "ocr": Array(analysis.texts.prefix(30)),
        ]
        if let err = analysis.errorText {
            payload["error_text"] = err
        }
        if let btn = analysis.dismissButton {
            payload["dismiss_button"] = btn.label
        }
        emit(payload)
    }

    @MainActor
    static func main() async {
        // ScreenCaptureKit requires an initialized AppKit/WindowServer connection in CLI processes.
        let application = NSApplication.shared
        application.setActivationPolicy(.prohibited)
        signal(SIGINT) { _ in cancelled = true }
        signal(SIGTERM) { _ in cancelled = true }
        do {
            let args = Array(CommandLine.arguments.dropFirst())
            if args == ["check"] {
                emit(permissions())
            } else if args.count == 2, args[0] == "recognize" {
                try recognizeFile(args[1])
            } else if (args.count == 2 || args.count == 3), args[0] == "inspect", let pid = Int32(args[1]), pid > 0 {
                try requirePermissions()
                _ = try officialApp(pid)
                if let target = try await button(pid) {
                    if args.count == 3 {
                        let captured = try await image(target.window)
                        guard let output = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[2]) as CFURL,
                                                                          "public.png" as CFString, 1, nil) else {
                            throw Failure("Não foi possível criar captura de diagnóstico")
                        }
                        CGImageDestinationAddImage(output, captured, nil)
                        guard CGImageDestinationFinalize(output) else { throw Failure("Falha ao salvar captura") }
                    }
                    let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                            kCGNullWindowID) as? [[String: Any]] ?? []
                    var hits: [[String: Any]] = []
                    for window in windows {
                        guard let bounds = window[kCGWindowBounds as String] as? [String: Any],
                              let rect = CGRect(dictionaryRepresentation: bounds as CFDictionary),
                              rect.contains(target.point) else { continue }
                        hits.append(["pid": window[kCGWindowOwnerPID as String] ?? -1,
                                     "layer": window[kCGWindowLayer as String] ?? -1,
                                     "alpha": window[kCGWindowAlpha as String] ?? -1,
                                     "bounds": bounds,
                                     "owner": window[kCGWindowOwnerName as String] ?? ""])
                    }
                    let system = AXUIElementCreateSystemWide()
                    var hit: AXUIElement?
                    let code = AXUIElementCopyElementAtPosition(system, Float(target.point.x), Float(target.point.y), &hit)
                    var hitPID: pid_t = 0
                    if let hit = hit { _ = AXUIElementGetPid(hit, &hitPID) }
                    emit(["status": "found", "x": target.point.x, "y": target.point.y,
                          "window_id": target.window.windowID,
                          "frame": ["x": target.window.frame.minX, "y": target.window.frame.minY,
                                    "width": target.window.frame.width, "height": target.window.frame.height],
                          "frontmost_pid": NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1,
                          "ax_result": code.rawValue, "ax_pid": hitPID, "windows_at_point": hits])
                } else if let errDlg = try await detectErrorDialog(pid) {
                    var payload: [String: Any] = ["status": "error_dialog", "error_text": errDlg.errorText,
                                                  "window_id": errDlg.window.windowID]
                    if let btnLabel = errDlg.dismissLabel { payload["dismiss_button"] = btnLabel }
                    emit(payload)
                } else {
                    emit(["status": "not_found"])
                }
            } else if args.count == 2, args[0] == "scan", let pid = Int32(args[1]), pid > 0 {
                try requirePermissions()
                _ = try officialApp(pid)
                if try await button(pid) != nil {
                    emit(["status": "found"])
                } else if let errDlg = try await detectErrorDialog(pid) {
                    var payload: [String: Any] = ["status": "not_found", "error_dialog": true,
                                                  "error_text": errDlg.errorText]
                    if let btnLabel = errDlg.dismissLabel { payload["dismiss_button"] = btnLabel }
                    emit(payload)
                } else {
                    emit(["status": "not_found"])
                }
            } else if args.count == 2, args[0] == "dismiss-error", let pid = Int32(args[1]), pid > 0 {
                try await dismissError(pid)
            } else if args.count == 3, args[0] == "capture", let pid = Int32(args[1]), pid > 0 {
                try await captureWindow(pid, outputPath: args[2])
            } else if args.count == 3, args[0] == "attempt", let pid = Int32(args[1]), pid > 0,
                      let seconds = Double(args[2]), seconds.isFinite, (1...30).contains(seconds) {
                try await attempt(pid, seconds: seconds)
            } else {
                throw Failure("Uso: press-hold check | recognize IMAGE | scan PID | capture PID OUT_PNG | dismiss-error PID | attempt PID HOLD_SECONDS (1..30)")
            }
        } catch {
            emit(["status": "error", "reason": (error as? Failure)?.message ?? error.localizedDescription])
            exit(1)
        }
    }
}
