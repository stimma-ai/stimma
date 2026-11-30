import Photos
import QuickLook
import UIKit
import WebKit

/// Resumes a continuation once, however many system callbacks report the same ending.
final class ResumeOnce<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<T, Never>?
    init(_ continuation: CheckedContinuation<T, Never>) { self.continuation = continuation }
    func resume(_ value: T) {
        lock.lock(); let pending = continuation; continuation = nil; lock.unlock()
        pending?.resume(returning: value)
    }
}

@MainActor
enum PhoneExports {
    /// The view controller a sheet can be presented from right now.
    static func presenter(for view: UIView?) throws -> UIViewController {
        guard var presenter = view?.window?.rootViewController else { throw ExportError("Cannot open this sheet right now.") }
        while let presented = presenter.presentedViewController { presenter = presented }
        guard !presenter.isBeingDismissed else { throw ExportError("Please close the current sheet and try again.") }
        return presenter
    }

    /// Opens the system print dialog for the page's print layout and returns when the dialog closes.
    static func print(_ webView: WKWebView, title: String) async throws {
        guard !presentingPrint else {
            throw ExportError("A print dialog is already open.")
        }
        let info = UIPrintInfo.printInfo()
        info.jobName = title
        info.outputType = .general
        let printer = UIPrintInteractionController.shared
        printer.printInfo = info
        let pages = FullPageRenderer()
        pages.addPrintFormatter(webView.viewPrintFormatter(), startingAtPageAt: 0)
        printer.printPageRenderer = pages
        // The WebView's own dark background would show around the printed content; paper is white.
        let background = webView.backgroundColor
        let underPage = webView.underPageBackgroundColor
        webView.backgroundColor = .white
        webView.scrollView.backgroundColor = .white
        webView.underPageBackgroundColor = .white
        defer {
            webView.backgroundColor = background
            webView.scrollView.backgroundColor = background
            webView.underPageBackgroundColor = underPage
        }
        await presentPrint(printer)
    }

    /// Prints a PDF as it is, its own pages and sizes, and returns when the dialog closes.
    static func printDocument(_ file: URL) async throws {
        guard !presentingPrint else {
            throw ExportError("A print dialog is already open.")
        }
        let info = UIPrintInfo.printInfo()
        info.jobName = file.deletingPathExtension().lastPathComponent
        info.outputType = .general
        let printer = UIPrintInteractionController.shared
        printer.printInfo = info
        printer.printPageRenderer = nil
        printer.printingItem = file
        defer { printer.printingItem = nil }
        await presentPrint(printer)
    }

    private static func presentPrint(_ printer: UIPrintInteractionController) async {
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            let once = ResumeOnce(continuation)
            presentingPrint = true
            let presented = printer.present(animated: true) { _, _, _ in
                MainActor.assumeIsolated {
                    presentingPrint = false
                    dismissingPrint = false
                    flushDismissWaitersIfClear()
                }
                once.resume(())
            }
            if !presented {
                presentingPrint = false
                dismissingPrint = false
                flushDismissWaitersIfClear()
                once.resume(())
            }
        }
    }

    private static weak var activePreview: QLPreviewController?
    private static weak var activePreviewSource: PreviewSource?
    private static var dismissingPreview = false
    private static var presentingPrint = false
    private static var dismissingPrint = false
    private static var previewDismissWaiters: [@MainActor () -> Void] = []

    private static func hasActivePreview() -> Bool {
        if let controller = activePreview {
            if controller.presentingViewController != nil || controller.viewIfLoaded?.window != nil {
                return true
            }
            finishPreviewDismiss(controller: controller, source: activePreviewSource)
        }
        return activePreview != nil || dismissingPreview
    }

    private static func flushDismissWaitersIfClear() {
        guard activePreview == nil, !dismissingPreview, !presentingPrint else { return }
        let waiters = previewDismissWaiters
        previewDismissWaiters.removeAll()
        for waiter in waiters { waiter() }
    }

    /// Dismisses any open Quick Look or print preview (and any sheet it presented)
    /// behind the privacy cover, invoking `completion` only after all are detached.
    static func dismissActivePreview(completion: @escaping @MainActor () -> Void = {}) {
        let needsPrintDismiss = presentingPrint
        let needsQuickLookDismiss = activePreview != nil || dismissingPreview
        if !needsPrintDismiss && !needsQuickLookDismiss {
            completion()
            return
        }
        previewDismissWaiters.append(completion)

        if presentingPrint && !dismissingPrint {
            dismissingPrint = true
            UIPrintInteractionController.shared.dismiss(animated: false)
        }

        if !dismissingPreview, let controller = activePreview {
            guard let presenter = controller.presentingViewController else {
                if controller.viewIfLoaded?.window == nil {
                    finishPreviewDismiss(controller: controller, source: activePreviewSource)
                }
                return
            }
            dismissingPreview = true
            let source = activePreviewSource
            // Dismiss from the presenting controller so Quick Look and any sheet
            // Quick Look presented (Share, Print, Markup) all close together.
            presenter.dismiss(animated: false) {
                MainActor.assumeIsolated {
                    guard activePreview === controller else { return }
                    dismissingPreview = false
                    if controller.presentingViewController != nil || controller.viewIfLoaded?.window != nil {
                        if let nextPresenter = controller.presentingViewController {
                            dismissingPreview = true
                            nextPresenter.dismiss(animated: false) {
                                MainActor.assumeIsolated {
                                    guard activePreview === controller else { return }
                                    dismissingPreview = false
                                    finishPreviewDismiss(controller: controller, source: source)
                                }
                            }
                        }
                        return
                    }
                    finishPreviewDismiss(controller: controller, source: source)
                }
            }
        }
    }

    static func previewDidDismiss(_ controller: QLPreviewController) {
        let source = activePreview === controller ? activePreviewSource : nil
        finishPreviewDismiss(controller: controller, source: source)
    }

    private static func finishPreviewDismiss(
        controller: QLPreviewController,
        source: PreviewSource?
    ) {
        guard controller.presentingViewController == nil, controller.viewIfLoaded?.window == nil else {
            return
        }
        guard activePreview === controller else {
            source?.closed?.resume(())
            return
        }
        activePreview = nil
        activePreviewSource = nil
        dismissingPreview = false
        source?.closed?.resume(())
        flushDismissWaitersIfClear()
    }

    /// Shows a file in Quick Look, which offers sharing, printing and Files of its own; returns when it closes.
    static func preview(_ file: URL, from presenter: UIViewController) async throws {
        guard !hasActivePreview() else {
            throw ExportError("A preview is already open.")
        }
        let source = PreviewSource(file)
        let controller = QLPreviewController()
        controller.dataSource = source
        activePreview = controller
        activePreviewSource = source
        defer {
            if activePreview === controller && controller.presentingViewController == nil && controller.viewIfLoaded?.window == nil {
                finishPreviewDismiss(controller: controller, source: source)
            }
        }
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            source.closed = ResumeOnce(continuation)
            controller.delegate = source
            presenter.present(controller, animated: true)
        }
        _ = source
    }

    /// Adds a picture or video to Photos. False when Photos access is refused or Photos can't take the file.
    static func saveToPhotos(_ file: URL, video: Bool) async -> Bool {
        var status = PHPhotoLibrary.authorizationStatus(for: .addOnly)
        if status == .notDetermined { status = await PHPhotoLibrary.requestAuthorization(for: .addOnly) }
        guard status == .authorized || status == .limited else { return false }
        let name = file.lastPathComponent
        do {
            try await PHPhotoLibrary.shared().performChanges {
                let options = PHAssetResourceCreationOptions()
                options.originalFilename = name
                PHAssetCreationRequest.forAsset().addResource(with: video ? .video : .photo, fileURL: file, options: options)
            }
            return true
        } catch {
            return false
        }
    }
}

/**
 * Lays the page out on the whole sheet. The page's print layout sets its own
 * margins, and the printer's unprintable edge would otherwise be added on top,
 * pushing a page-sized layout onto a second, blank sheet.
 */
final class FullPageRenderer: UIPrintPageRenderer {
    override var printableRect: CGRect { paperRect }
}

/// The system Files export picker for one file. Resolves true once the person picks a place, false on cancel.
@MainActor
final class FilesExport: NSObject, UIDocumentPickerDelegate {
    private var once: ResumeOnce<Bool>?

    func run(_ file: URL, from presenter: UIViewController, sourceView: UIView?) async -> Bool {
        let picker = UIDocumentPickerViewController(forExporting: [file], asCopy: true)
        picker.delegate = self
        picker.popoverPresentationController?.sourceView = sourceView
        return await withCheckedContinuation { continuation in
            once = ResumeOnce(continuation)
            presenter.present(picker, animated: true)
        }
    }

    func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) { finish(true) }
    func documentPickerWasCancelled(_ controller: UIDocumentPickerViewController) { finish(false) }

    func finish(_ saved: Bool) { once?.resume(saved); once = nil }
}

/// One file for Quick Look, and the signal that its preview closed.
final class PreviewSource: NSObject, QLPreviewControllerDataSource, QLPreviewControllerDelegate {
    let file: URL
    var closed: ResumeOnce<Void>?
    init(_ file: URL) { self.file = file }
    func numberOfPreviewItems(in controller: QLPreviewController) -> Int { 1 }
    func previewController(_ controller: QLPreviewController, previewItemAt index: Int) -> QLPreviewItem { file as NSURL }
    func previewControllerDidDismiss(_ controller: QLPreviewController) {
        closed?.resume(())
        MainActor.assumeIsolated { PhoneExports.previewDidDismiss(controller) }
    }
}
