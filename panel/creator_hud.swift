import AppKit
import Foundation
import WebKit

final class HudAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate {
    private let targetURL: URL
    private var panel: NSPanel?
    private var webView: WKWebView?
    private var expandedHeight: CGFloat = 636
    private var isCompact: Bool = false
    private var usr1Source: DispatchSourceSignal?
    private var termSource: DispatchSourceSignal?

    init(targetURL: URL) {
        self.targetURL = targetURL
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        installEditMenu()
        setupSignalHandlers()
        createFloatingPanel()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func windowWillClose(_ notification: Notification) {
        NSApp.terminate(nil)
    }

    private func installEditMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Fechar Barra", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        appMenu.addItem(withTitle: "Sair", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Desfazer", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Refazer", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Recortar", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copiar", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Colar", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Selecionar Tudo", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    private func setupSignalHandlers() {
        signal(SIGUSR1, SIG_IGN)
        let u1 = DispatchSource.makeSignalSource(signal: SIGUSR1, queue: .main)
        u1.setEventHandler { [weak self] in
            self?.bringToFront()
        }
        u1.resume()
        usr1Source = u1

        signal(SIGTERM, SIG_IGN)
        let ts = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        ts.setEventHandler {
            NSApp.terminate(nil)
        }
        ts.resume()
        termSource = ts
    }

    private func bringToFront() {
        guard let panel = panel else { return }
        panel.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func createFloatingPanel() {
        let width: CGFloat = 376
        let height: CGFloat = expandedHeight
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1280, height: 800)
        let originX = max(screenFrame.minX + 16, screenFrame.maxX - width - 20)
        let originY = max(screenFrame.minY + 20, screenFrame.maxY - height - 20)
        let frame = NSRect(x: originX, y: originY, width: width, height: height)

        let style: NSWindow.StyleMask = [.titled, .closable, .resizable, .utilityWindow]
        let hudPanel = NSPanel(contentRect: frame, styleMask: style, backing: .buffered, defer: false)
        hudPanel.title = "Criador Roblox — VSPhone"
        hudPanel.isFloatingPanel = true
        hudPanel.level = .floating
        hudPanel.hidesOnDeactivate = false
        hudPanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .moveToActiveSpace]
        hudPanel.appearance = NSAppearance(named: .darkAqua)
        hudPanel.backgroundColor = NSColor(calibratedRed: 0.043, green: 0.059, blue: 0.090, alpha: 1.0)
        hudPanel.minSize = NSSize(width: 320, height: 96)
        hudPanel.maxSize = NSSize(width: 540, height: 860)
        hudPanel.delegate = self

        let contentController = WKUserContentController()
        contentController.add(self, name: "hudBridge")

        let config = WKWebViewConfiguration()
        config.userContentController = contentController

        let wv = WKWebView(frame: hudPanel.contentView?.bounds ?? .zero, configuration: config)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.setValue(false, forKey: "drawsBackground")

        hudPanel.contentView?.addSubview(wv)
        self.panel = hudPanel
        self.webView = wv

        var req = URLRequest(url: targetURL)
        req.cachePolicy = .reloadIgnoringLocalCacheData
        wv.load(req)

        hudPanel.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func openExternalURL(_ raw: String) {
        guard let url = URL(string: raw.trimmingCharacters(in: .whitespacesAndNewlines)),
              let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https" else {
            return
        }
        NSWorkspace.shared.open(url)
    }

    private func isLoopback(_ url: URL) -> Bool {
        guard let host = url.host?.lowercased() else { return false }
        return host == "127.0.0.1" || host == "localhost" || host == "::1"
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any],
              let type = body["type"] as? String else {
            return
        }

        switch type {
        case "copy":
            if let text = body["text"] as? String, !text.isEmpty {
                let pb = NSPasteboard.general
                pb.clearContents()
                pb.setString(text, forType: .string)
            }
        case "pasteClipboard":
            let clip = NSPasteboard.general.string(forType: .string) ?? ""
            if let data = try? JSONSerialization.data(withJSONObject: [clip]),
               let jsonArr = String(data: data, encoding: .utf8) {
                webView?.evaluateJavaScript("window.__onNativeClipboard && window.__onNativeClipboard(\(jsonArr)[0]);", completionHandler: nil)
            }
        case "openUrl":
            if let urlStr = body["url"] as? String {
                openExternalURL(urlStr)
            }
        case "setCompact":
            let compact = (body["compact"] as? Bool) ?? false
            applyCompactMode(compact)
        case "setAlwaysOnTop":
            let pinned = (body["pinned"] as? Bool) ?? true
            panel?.level = pinned ? .floating : .normal
            panel?.isFloatingPanel = pinned
        case "close":
            NSApp.terminate(nil)
        default:
            break
        }
    }

    private func applyCompactMode(_ compact: Bool) {
        guard let panel = panel else { return }
        if compact == isCompact { return }
        let current = panel.frame
        if compact {
            expandedHeight = max(360, current.height)
            let targetHeight: CGFloat = 104
            let newOriginY = current.maxY - targetHeight
            panel.setFrame(NSRect(x: current.origin.x, y: newOriginY, width: current.width, height: targetHeight), display: true, animate: true)
        } else {
            let targetHeight = max(460, expandedHeight)
            let newOriginY = current.maxY - targetHeight
            panel.setFrame(NSRect(x: current.origin.x, y: newOriginY, width: current.width, height: targetHeight), display: true, animate: true)
        }
        isCompact = compact
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        if isLoopback(url) {
            decisionHandler(.allow)
            return
        }
        if let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https" {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        if let url = navigationAction.request.url {
            if isLoopback(url) {
                NSWorkspace.shared.open(url)
            } else {
                openExternalURL(url.absoluteString)
            }
        }
        return nil
    }
}

@main
struct CreatorHudMain {
    static func main() {
        var urlString = "http://127.0.0.1:8788/creator-hud"
        let args = CommandLine.arguments
        var i = 1
        while i < args.count {
            if args[i] == "--url", i + 1 < args.count {
                urlString = args[i + 1]
                i += 2
                continue
            }
            i += 1
        }
        guard let url = URL(string: urlString),
              let host = url.host?.lowercased(),
              host == "127.0.0.1" || host == "localhost" || host == "::1" else {
            fputs("URL inválida (apenas localhost permitido): \(urlString)\n", stderr)
            exit(2)
        }

        let app = NSApplication.shared
        let delegate = HudAppDelegate(targetURL: url)
        app.delegate = delegate
        app.run()
    }
}
