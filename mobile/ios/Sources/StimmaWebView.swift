import SwiftUI
import WebKit
import os

struct StimmaWebView: UIViewRepresentable {
    @ObservedObject var model: ShellModel
    let origin: URL
    var connectionScreen = false

    func makeCoordinator() -> Coordinator { Coordinator(model: model, origin: origin, connectionScreen: connectionScreen) }

    func makeUIView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        // Session data stays temporary. localStorage is restored separately by
        // account/server because this transport's origin changes on reconnect.
        configuration.websiteDataStore = .nonPersistent()
        configuration.allowsInlineMediaPlayback = true
        configuration.mediaTypesRequiringUserActionForPlayback = []
        configuration.userContentController.addScriptMessageHandler(context.coordinator, contentWorld: .page, name: "stimma")
        let webView = WKWebView(frame: .zero, configuration: configuration)
        webView.isOpaque = false
        webView.backgroundColor = UIColor(red: 11/255, green: 14/255, blue: 20/255, alpha: 1)
        webView.scrollView.backgroundColor = webView.backgroundColor
        webView.underPageBackgroundColor = webView.backgroundColor!
        webView.navigationDelegate = context.coordinator
        webView.uiDelegate = context.coordinator
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        // The interface is an app, not a document: no pinch or double-tap zoom.
        // Pictures zoom with their own gestures. The viewport script below covers
        // UI packages from before index.html said so itself.
        webView.scrollView.bouncesZoom = false
        // The prev/next/Done row WebKit puts over the keyboard is a form-filling
        // aid; on a short screen it costs a line of the prompt being typed.
        FormAccessoryBar.hide(in: webView)
        webView.isInspectable = _isDebugAssertConfiguration()
        webView.allowsBackForwardNavigationGestures = true
        context.coordinator.webView = webView
        do {
            try context.coordinator.installStorageScript(configuration.userContentController)
        } catch {
            Task { @MainActor in
                model.message = "Could not restore local preferences. \(error.localizedDescription)"
                model.showConnections = true
            }
            return webView
        }
        #if DEBUG
        if !connectionScreen, model.devServerURL == origin {
            webView.load(URLRequest(url: origin, cachePolicy: .reloadIgnoringLocalCacheData))
            return webView
        }
        #endif
        if let transport = model.transport,
           let cookie = HTTPCookie(properties: [
            .domain: "127.0.0.1", .path: "/", .name: transport.cookieName,
            .value: transport.cookieValue, HTTPCookiePropertyKey("HttpOnly"): "TRUE",
            HTTPCookiePropertyKey("SameSite"): "Strict",
           ]) {
            // Cookies are host-scoped, not port-scoped. A generated image or
            // stylesheet must not send our HttpOnly cookie to another app's
            // loopback listener. Install the restriction before loading HTML.
            let allowedOrigin = NSRegularExpression.escapedPattern(for: origin.absoluteString)
            let rules: [[String: Any]] = [
                ["trigger": ["url-filter": "^https?://127\\.0\\.0\\.1(:[0-9]+)?/"], "action": ["type": "block"]],
                ["trigger": ["url-filter": "^\(allowedOrigin)/"], "action": ["type": "ignore-previous-rules"]],
            ]
            let encoded = try! JSONSerialization.data(withJSONObject: rules)
            WKContentRuleListStore.default().compileContentRuleList(forIdentifier: "stimma-loopback-\(origin.port!)",
                encodedContentRuleList: String(decoding: encoded, as: UTF8.self)) { list, error in
                guard let list, error == nil else {
                    model.message = "Could not protect the local connection. Please relaunch Stimma."
                    model.showConnections = true
                    return
                }
                configuration.userContentController.add(list)
                configuration.websiteDataStore.httpCookieStore.setCookie(cookie) {
                    webView.load(URLRequest(url: connectionScreen ? origin.appendingPathComponent("mobile.html") : origin))
                }
            }
        }
        return webView
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {
        context.coordinator.restoreTerminatedPageIfReady()
        context.coordinator.publishConnectionInfo()
        context.coordinator.publishAppActive(model.appActive)
        // Current UI packages follow this one event; the two after it remain for older packages.
        if !connectionScreen, context.coordinator.lastRecovery != model.recoveryState {
            context.coordinator.lastRecovery = model.recoveryState
            context.coordinator.dispatch("stimma:transport-state", detail: model.recoveryState.json)
        }
        if context.coordinator.lastState != model.connectionState {
            context.coordinator.lastState = model.connectionState
            context.coordinator.publishConnectionState(model.connectionState)
        }
        if context.coordinator.lastTransportRevision != model.transportRevision {
            context.coordinator.lastTransportRevision = model.transportRevision
            uiView.evaluateJavaScript("window.dispatchEvent(new Event('stimma:transport-resumed'))")
        }
    }

    static func dismantleUIView(_ uiView: WKWebView, coordinator: Coordinator) {
        coordinator.stopListening()
    }

    @MainActor
    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandlerWithReply {
        let model: ShellModel
        let origin: URL
        weak var webView: WKWebView?
        private let storage: LocalStoragePersistence?
        private let connectionScreen: Bool
        private var pageNeedsReload = false
        var lastState = "ready"
        var lastTransportRevision: Int
        var lastRecovery: RecoveryState?
        private var lastAppActive: Bool
        private var lastConnectionInfo: Data?
        /**
         * Older UI packages answer a return to the foreground by asking
         * getState, and replace their socket themselves if it says "ready".
         * Native recovery also sends transport-resumed when it finishes. If it
         * finished first, the first answer after returning says "connecting"
         * (and a fresh connection-state "ready" follows), so exactly one of them
         * replaces the socket. Current packages read the recovery phase instead.
         */
        private var resumeAnswerPending = false
        private var revisionAtResume = 0

        func dispatch(_ event: String, detail: Any) {
            guard let data = try? JSONSerialization.data(withJSONObject: detail, options: [.sortedKeys, .fragmentsAllowed]) else { return }
            webView?.evaluateJavaScript("window.dispatchEvent(new CustomEvent('\(event)',{detail:\(String(decoding: data, as: UTF8.self))}))")
        }

        func publishConnectionState(_ value: String) {
            let state = ["ready", "connecting", "unreachable"].contains(value) ? value : "unreachable"
            dispatch("stimma:connection-state", detail: state)
        }

        /// The connection state for getState, as `resumeAnswerPending` describes.
        private func legacyConnectionAnswer() -> (state: String, resend: Bool) {
            let state = model.connectionState
            guard resumeAnswerPending, !connectionScreen else { return (state, false) }
            resumeAnswerPending = false
            guard state == "ready", model.transportRevision != revisionAtResume else { return (state, false) }
            return ("connecting", true)
        }

        func publishConnectionInfo() {
            guard let info = try? connectionInfo(),
                  let data = try? JSONSerialization.data(withJSONObject: info, options: .sortedKeys),
                  data != lastConnectionInfo else { return }
            lastConnectionInfo = data
            webView?.evaluateJavaScript("window.dispatchEvent(new Event('stimma:connection-info'))")
        }
        init(model: ShellModel, origin: URL, connectionScreen: Bool) {
            self.model = model; self.origin = origin
            self.connectionScreen = connectionScreen
            // A new page starts from the current revision; only later recoveries are news to it.
            self.lastTransportRevision = model.transportRevision
            self.lastAppActive = model.appActive
            if !connectionScreen, let server = model.selected {
                let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
                    .appendingPathComponent("local-preferences")
                storage = LocalStoragePersistence(directory: directory,
                    accountID: model.auth.user?.id ?? "simulator", serverID: server.deviceId)
            } else { storage = nil }
            super.init()
            NotificationCenter.default.addObserver(self, selector: #selector(pauseForInterruption), name: UIApplication.willResignActiveNotification, object: nil)
            NotificationCenter.default.addObserver(self, selector: #selector(resumeInterface), name: UIApplication.didBecomeActiveNotification, object: nil)
            NotificationCenter.default.addObserver(self, selector: #selector(stopListening), name: UIApplication.didEnterBackgroundNotification, object: nil)
        }

        private var dictationInstance: VoiceDictation?
        private var dictation: VoiceDictation {
            if let dictationInstance { return dictationInstance }
            let created = VoiceDictation { [weak self] detail in self?.dispatch("stimma:voice", detail: detail) }
            dictationInstance = created
            return created
        }
        private var filesExport: FilesExport?

        /// Never keep listening once the app is out of sight, or after its page is gone.
        @objc func stopListening() { dictationInstance?.invalidate() }

        func dispatchAppActive(_ active: Bool) {
            let token = model.privacyActivationGeneration
            webView?.evaluateJavaScript(
                "window.__stimmaPrivacyToken=\(token);window.dispatchEvent(new CustomEvent('stimma:app-active',{detail:\(active ? "true" : "false")}))"
            )
        }

        func publishAppActive(_ active: Bool) {
            guard lastAppActive != active else { return }
            lastAppActive = active
            if !active {
                // Native pausing covers subframes and does not depend on the JS
                // event being delivered before the WebContent process suspends.
                webView?.pauseAllMediaPlayback(completionHandler: nil)
                privacyWatch?.cancel()
            } else {
                resumeAnswerPending = true
                revisionAtResume = model.transportRevision
                restoreTerminatedPageIfReady()
            }
            dispatchAppActive(active)
            if active { watchPrivacyResume() }
        }

        private var privacyWatch: Task<Void, Never>?

        /// The privacy cover lifts only when the page confirms it has rechecked
        /// its PIN and painted. A resume event evaluated while the WebContent
        /// process was still waking can be lost, and then nothing would ever
        /// confirm: the cover stayed up until the app was force-quit. So ask
        /// again (the page's resume handling is idempotent), and if the page
        /// still says nothing, reload it once. A reloaded page starts from its
        /// own PIN state, which is the same as what a relaunch gave.
        func watchPrivacyResume(allowReload: Bool = true) {
            privacyWatch?.cancel()
            guard !connectionScreen else { return }
            privacyWatch = Task { @MainActor [weak self] in
                let delays = [600, 900, 1200, 1500, 2000, 2500]
                for delay in delays {
                    try? await Task.sleep(for: .milliseconds(delay))
                    guard !Task.isCancelled, let self, self.model.appActive, self.model.privacyCoverVisible else { return }
                    self.dispatchAppActive(true)
                }
                guard allowReload else { return }
                try? await Task.sleep(for: .milliseconds(2500))
                guard !Task.isCancelled, let self, self.model.appActive, self.model.privacyCoverVisible else { return }
                Logger(subsystem: "ai.stimma.mobile", category: "privacy").notice("resume_unconfirmed reload")
                self.reloadPage()
            }
        }

        @objc private func pauseForInterruption() {
            if !connectionScreen { model.setAppActive(false) }
            publishAppActive(false)
        }

        @objc private func resumeInterface() {
            if !connectionScreen { model.setAppActive(true) }
            publishAppActive(true)
        }

        deinit { NotificationCenter.default.removeObserver(self) }

        func installStorageScript(_ controller: WKUserContentController) throws {
            let source = try storage.map { try LocalStoragePersistence.script(values: $0.load(), origin: origin) }
            // Update the seed after every save as well, so reloads and WebContent
            // process recovery cannot replay the WebView's original preferences.
            controller.removeAllUserScripts()
            controller.addUserScript(WKUserScript(source: nativeFeaturesScript(), injectionTime: .atDocumentStart, forMainFrameOnly: true))
            controller.addUserScript(WKUserScript(source: fixedScaleScript, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
            if let source {
                controller.addUserScript(WKUserScript(source: source, injectionTime: .atDocumentStart, forMainFrameOnly: true))
            }
        }

        func userContentController(_ userContentController: WKUserContentController,
                                   didReceive message: WKScriptMessage,
                                   replyHandler: @escaping (Any?, String?) -> Void) {
            guard isCurrentOrigin, message.frameInfo.isMainFrame,
                  message.frameInfo.securityOrigin.protocol == origin.scheme,
                  message.frameInfo.securityOrigin.host == origin.host,
                  message.frameInfo.securityOrigin.port == (origin.port ?? (origin.scheme == "https" ? 443 : 80)),
                  let documentURL = message.frameInfo.request.url, isAppDocument(documentURL),
                  let body = message.body as? [String: Any],
                  let method = body["method"] as? String else {
                replyHandler(nil, "This frame cannot access the native shell")
                return
            }
            let args = body["args"] as? [String: Any] ?? [:]
            if method == "saveLocalStorage" {
                // Handle in delivery order, before async navigation operations.
                // The coordinator owns the scope; JS cannot choose another server.
                do {
                    guard let storage, let values = args["values"] as? [String: String] else {
                        throw ShellError.message("Invalid local preferences")
                    }
                    try storage.save(values)
                    try installStorageScript(userContentController)
                    replyHandler(NSNull(), nil)
                } catch { replyHandler(nil, error.localizedDescription) }
                return
            }
            Task { @MainActor in
                do {
                    let result: Any
                    switch method {
                    case "connectionInfo": result = try connectionInfo()
                    case "setSlideshowActive":
                        guard !connectionScreen, let active = args["active"] as? Bool else {
                            throw ShellError.message("Invalid slideshow state")
                        }
                        model.setSlideshowActive(active)
                        result = NSNull()
                    case "setKeepAwake":
                        guard !connectionScreen, let active = args["active"] as? Bool else {
                            throw ShellError.message("Invalid playback state")
                        }
                        model.setKeepAwake(active)
                        result = NSNull()
                    case "setPrivacyProtection":
                        guard !connectionScreen, let enabled = args["enabled"] as? Bool else {
                            throw ShellError.message("Invalid privacy protection state")
                        }
                        let locked = (args["locked"] as? Bool) ?? false
                        model.setPrivacyProtection(enabled, locked: locked)
                        result = NSNull()
                    case "privacyReady":
                        guard !connectionScreen else {
                            throw ShellError.message("Invalid privacy state")
                        }
                        let token = (args["token"] as? NSNumber)?.uint64Value
                        model.confirmPrivacyReady(generation: token)
                        result = NSNull()
                    case "interfaceReady":
                        // A setup sheet must not reveal a still-loading app.
                        if (documentURL.path == "/mobile.html") == (model.selected == nil) {
                            model.interfaceReady = true
                            // Keep interfaceReady separate from resume confirmation:
                            // if a reloaded page finished booting while still covered,
                            // prompt it with the current activation token to confirm.
                            if !connectionScreen && model.privacyCoverVisible && model.appActive {
                                dispatchAppActive(true)
                                // Ask again if it is lost, but never reload in a loop.
                                watchPrivacyResume(allowReload: false)
                            }
                        }
                        result = NSNull()
                    case "cancelRestore": model.cancelRestore(); result = try connectionInfo()
                    case "signIn":
                        await model.login()
                        result = try connectionInfo()
                    case "closeConnections": model.showConnections = false; result = NSNull()
                    case "getState":
                        let legacy = legacyConnectionAnswer()
                        result = ["activeDeviceId": model.selected?.deviceId ?? "none",
                                  "connectionState": legacy.state,
                                  "localDeviceId": model.clientID,
                                  "devices": try object(model.devices),
                                  "recovery": model.recoveryState.json]
                        if legacy.resend {
                            // transport-resumed already went out for this return; send the ready state after this answer.
                            replyHandler(result, nil)
                            publishConnectionState(model.connectionState)
                            return
                        }
                    case "authStatus":
                        var data: [String: Any] = ["authenticated": model.auth.user != nil, "privacy_lockdown": false]
                        if let user = model.auth.user { data["user"] = try object(user) }
                        result = ["ok": true, "status": 200, "data": data]
                    case "refreshDevices":
                        await model.refresh()
                        result = try object(model.devices)
                    #if DEBUG
                    case "connectDevServer":
                        guard connectionScreen, let address = args["address"] as? String else {
                            throw ShellError.message("Open the connection screen to choose a dev server.")
                        }
                        try await model.connectDevServer(address)
                        result = NSNull()
                    #endif
                    case "selectServer":
                        guard let id = args["deviceId"] as? String,
                              let device = model.devices.first(where: { $0.deviceId == id }) else {
                            throw ShellError.message("Unknown server")
                        }
                        await model.connect(device)
                        result = model.selected?.deviceId == id ? model.connectionState : "unreachable"
                    case "showConnections": model.showConnections = true; result = NSNull()
                    case "reload":
                        replyHandler(NSNull(), nil)
                        await model.retry()
                        return
                    case "logout":
                        replyHandler(NSNull(), nil)
                        model.logout()
                        return
                    case "disconnect":
                        replyHandler(NSNull(), nil)
                        model.disconnect()
                        return
                    case "openExternal":
                        guard let value = args["url"] as? String, let url = URL(string: value),
                              ["https", "http"].contains(url.scheme?.lowercased() ?? "") else {
                            throw ShellError.message("Unsupported link")
                        }
                        await UIApplication.shared.open(url)
                        result = NSNull()
                    case "share":
                        let file = try writeExport(args, tooLarge: "This export is too large for the share sheet")
                        let activity = UIActivityViewController(activityItems: [file], applicationActivities: nil)
                        let presenter: UIViewController
                        do { presenter = try PhoneExports.presenter(for: webView) }
                        catch { removeExport(file); throw error }
                        activity.popoverPresentationController?.sourceView = webView
                        // Resolve after the user completes or cancels sharing;
                        // presenting a sheet alone is not a successful export.
                        result = await withCheckedContinuation { continuation in
                            activity.completionWithItemsHandler = { _, completed, _, _ in
                                try? FileManager.default.removeItem(at: file.deletingLastPathComponent())
                                continuation.resume(returning: completed)
                            }
                            presenter.present(activity, animated: true)
                        }
                    case "saveFile":
                        guard !connectionScreen else { throw ShellError.message("Open your library to save files.") }
                        guard filesExport == nil else { throw ShellError.message("A save is already open.") }
                        let file = try writeExport(args, tooLarge: "This export is too large to save on the phone")
                        defer { removeExport(file) }
                        let target = saveTarget(file.lastPathComponent)
                        if target != .files, await PhoneExports.saveToPhotos(file, video: target == .video) {
                            result = ["location": target.location]
                        } else {
                            // Other files, or Photos said no: let the person choose a place in Files.
                            let presenter = try PhoneExports.presenter(for: webView)
                            let export = FilesExport()
                            filesExport = export
                            defer { filesExport = nil }
                            let saved = await export.run(file, from: presenter, sourceView: webView)
                            result = saved ? ["location": SaveTarget.files.location] as Any : false
                        }
                    case "print":
                        guard !connectionScreen, let webView else { throw ShellError.message("Open your library to print.") }
                        guard !model.privacyLocked && !model.privacyCoverVisible else { throw ShellError.message("Unlock your profile first.") }
                        let title = ((args["title"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                        // Answers when the dialog closes, so the page keeps its print layout until then.
                        try await PhoneExports.print(webView, title: title.isEmpty ? "Stimma" : String(title.prefix(80)))
                        result = NSNull()
                    case "openFile":
                        guard !connectionScreen else { throw ShellError.message("Open your library to open files.") }
                        guard !model.privacyLocked && !model.privacyCoverVisible else { throw ShellError.message("Unlock your profile first.") }
                        let file = try writeExport(args, tooLarge: "This file is too large to open on the phone")
                        defer { removeExport(file) }
                        try await PhoneExports.preview(file, from: try PhoneExports.presenter(for: webView))
                        result = true
                    case "printFile":
                        guard !connectionScreen else { throw ShellError.message("Open your library to print.") }
                        guard !model.privacyLocked && !model.privacyCoverVisible else { throw ShellError.message("Unlock your profile first.") }
                        let file = try writeExport(args, tooLarge: "This file is too large to print from the phone")
                        defer { removeExport(file) }
                        guard file.pathExtension.lowercased() == "pdf" else { throw ShellError.message("Only PDFs print directly.") }
                        try await PhoneExports.printDocument(file)
                        result = NSNull()
                    case "voiceStatus":
                        result = ["available": dictation.available, "permission": dictation.permissionGranted ? "granted" : "prompt"]
                    case "voiceStart":
                        guard !connectionScreen else { throw ShellError.message(DictationMessage.unavailable) }
                        let voice = dictation
                        if !voice.available {
                            result = ["started": false, "reason": "unavailable"]
                        } else {
                            let asked = voice.session
                            if let denied = await voice.requestPermission() {
                                result = ["started": false, "reason": "denied", "message": denied]
                            } else if asked != voice.session {
                                // Cancelled while a permission prompt was open.
                                result = ["started": false, "reason": "cancelled"]
                            } else {
                                do { let session = try voice.start(); result = ["started": true, "session": session] }
                                catch { result = ["started": false, "reason": "unavailable", "message": error.localizedDescription] }
                            }
                        }
                    case "voiceStop": result = await dictation.stop()
                    case "voiceCancel": dictationInstance?.invalidate(); result = NSNull()
                    default: throw ShellError.message("Unsupported native operation")
                    }
                    replyHandler(result, nil)
                } catch { replyHandler(nil, error.localizedDescription) }
            }
        }

        /// Writes an export to its own temporary folder under its own name.
        private func writeExport(_ args: [String: Any], tooLarge: String) throws -> URL {
            guard let name = args["filename"] as? String, validExportName(name) else { throw ShellError.message("Invalid filename") }
            let data = try exportData(args, tooLarge: tooLarge)
            let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            let file = directory.appendingPathComponent(name)
            do { try data.write(to: file, options: .atomic) }
            catch { try? FileManager.default.removeItem(at: directory); throw error }
            return file
        }

        private func removeExport(_ file: URL) {
            try? FileManager.default.removeItem(at: file.deletingLastPathComponent())
        }

        private func object<T: Encodable>(_ value: T) throws -> Any {
            try JSONSerialization.jsonObject(with: JSONEncoder().encode(value))
        }

        private func connectionInfo() throws -> [String: Any] {
            var info: [String: Any] = [
                "authenticated": model.auth.user != nil || model.auth.hasSavedSession,
                "liveDiscovery": true,
                "discoveryState": model.discoveryState,
                "devices": try object(model.devices),
                "selectedDeviceId": model.selected?.deviceId ?? "",
                "busy": model.busy,
                "restoring": model.restoring,
                "message": model.message ?? model.discoveryError ?? "",
            ]
            #if DEBUG
            info["devServerAvailable"] = true
            info["devServerAddress"] = UserDefaults.standard.string(forKey: "mobile.devServerAddress") ?? ""
            #endif
            if let user = model.auth.user { info["user"] = try object(user) }
            return info
        }

        private var isCurrentOrigin: Bool {
            connectionScreen ? model.origin == origin : model.appOrigin == origin
        }

        private func sameOrigin(_ url: URL) -> Bool {
            url.scheme == origin.scheme && url.host == origin.host && url.port == origin.port
        }

        private func isAppDocument(_ url: URL) -> Bool {
            guard sameOrigin(url) else { return false }
            let path = url.path.removingPercentEncoding ?? url.path
            return !["/api", "/ws", "/assets"].contains(where: { path == $0 || path.hasPrefix($0 + "/") })
                && !path.contains("\\") && !path.components(separatedBy: "/").contains("..")
        }

        func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            guard let url = action.request.url else { decisionHandler(.cancel); return }
            if sameOrigin(url) {
                decisionHandler(action.targetFrame?.isMainFrame == true && !isAppDocument(url) ? .cancel : .allow)
            } else if action.targetFrame?.isMainFrame == true || action.targetFrame == nil {
                decisionHandler(.cancel)
                if ["https", "http"].contains(url.scheme ?? "") { UIApplication.shared.open(url) }
            } else {
                // Untrusted content remains unprivileged; native calls reject subframes.
                decisionHandler(["https", "blob", "about", "data"].contains(url.scheme ?? "") ? .allow : .cancel)
            }
        }

        func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
            // The page that started a dictation is going away and can't reach it again.
            stopListening()
            if !connectionScreen, isCurrentOrigin { model.resetPresentation() }
        }
        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            stopListening()
            if !connectionScreen, isCurrentOrigin { model.resetPresentation() }
            pageNeedsReload = true
            restoreTerminatedPageIfReady()
        }

        func restoreTerminatedPageIfReady() {
            guard pageNeedsReload, isCurrentOrigin,
                  UIApplication.shared.applicationState == .active,
                  connectionScreen ? model.transport?.isListening == true : model.connectionState == "ready" else { return }
            pageNeedsReload = false
            reloadPage()
        }

        /// Load the current page again as a new navigation. iOS can end a
        /// suspended app's WebContent process, and WebKit's reload() of that
        /// page leaves out the transport cookie, so the transport refuses it and
        /// the page never boots. On a PIN profile that left the privacy cover up
        /// until the app was force-quit.
        private func reloadPage() {
            guard let webView else { return }
            let initial = connectionScreen ? origin.appendingPathComponent("mobile.html") : origin
            webView.load(URLRequest(url: webView.url ?? webView.backForwardList.currentItem?.url ?? initial))
        }

        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            guard (error as NSError).code != NSURLErrorCancelled, isCurrentOrigin else { return }
            // A reload interrupted by another suspension must wait for the
            // same foreground transport gate, not open server selection.
            if !connectionScreen && (UIApplication.shared.applicationState != .active || model.connectionState == "connecting") {
                pageNeedsReload = true
                return
            }
            model.message = "Connection interrupted. \(error.localizedDescription)"
            if model.selected != nil { model.showConnections = true }
        }
        func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                     for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
            if let url = navigationAction.request.url, ["https", "http"].contains(url.scheme ?? "") {
                UIApplication.shared.open(url)
            }
            return nil
        }
    }
}

/// Pins the page scale at 1 whatever viewport tag the loaded package carries.
private let fixedScaleScript = """
(() => {
  let meta = document.querySelector('meta[name="viewport"]');
  if (!meta) { meta = document.createElement('meta'); meta.name = 'viewport'; document.head.appendChild(meta); }
  const keep = (meta.content || 'width=device-width, initial-scale=1.0, viewport-fit=cover')
    .split(',').map((part) => part.trim())
    .filter((part) => part && !/^(maximum-scale|minimum-scale|user-scalable)=/.test(part));
  meta.content = keep.concat(['maximum-scale=1', 'user-scalable=no']).join(', ');
})();
"""

/// Removes WebKit's input accessory row by giving the page's content view a
/// subclass whose `inputAccessoryView` is nil (the approach Capacitor's
/// keyboard plugin ships). Only that one view changes class.
enum FormAccessoryBar {
    static func hide(in webView: WKWebView) {
        guard let content = webView.scrollView.subviews.first(where: {
            NSStringFromClass(type(of: $0)).hasPrefix("WKContent")
        }) else { return }
        let base: AnyClass = type(of: content)
        let name = NSStringFromClass(base) + "_StimmaNoAccessory"
        if let existing = NSClassFromString(name) {
            object_setClass(content, existing)
            return
        }
        guard let subclass = objc_allocateClassPair(base, name, 0) else { return }
        let selector = #selector(getter: UIResponder.inputAccessoryView)
        guard let method = class_getInstanceMethod(UIView.self, selector) else { return }
        let none: @convention(block) (AnyObject) -> AnyObject? = { _ in nil }
        class_addMethod(subclass, selector, imp_implementationWithBlock(none), method_getTypeEncoding(method))
        objc_registerClassPair(subclass)
        object_setClass(content, subclass)
    }
}
