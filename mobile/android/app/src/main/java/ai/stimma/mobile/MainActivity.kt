package ai.stimma.mobile

import android.Manifest
import android.app.PendingIntent
import android.content.pm.PackageManager
import android.os.Build
import android.os.CancellationSignal
import android.os.ParcelFileDescriptor
import android.content.ActivityNotFoundException
import android.print.PageRange
import android.print.PrintAttributes
import android.print.PrintDocumentAdapter
import android.print.PrintDocumentInfo
import android.print.PrintManager
import android.util.Base64
import android.webkit.MimeTypeMap
import android.content.BroadcastReceiver
import android.content.Context
import android.content.IntentFilter
import android.content.pm.ActivityInfo
import android.media.AudioManager
import android.view.WindowManager
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.webkit.CookieManager
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.lifecycle.lifecycleScope
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

class MainActivity : ComponentActivity() {
    private val model: ShellModel by viewModels()
    private lateinit var root: FrameLayout
    private lateinit var cover: LinearLayout
    private lateinit var privacyCover: FrameLayout
    private lateinit var waiting: LinearLayout
    private lateinit var setupView: WebView
    private var mainView: WebView? = null
    private var mainTransport: MobileTransport? = null
    private var mainDevOrigin: String? = null
    private val ready = mutableSetOf<WebView>()
    private var coverEpoch = 0
    private var recreatingRenderer = false
    private var showingConnections = true
    private var transportRevision = -1
    /**
     * Older UI packages answer a return to the foreground by asking getState,
     * and replace their socket themselves if it says "ready". Native recovery
     * also sends transport-resumed when it finishes. If it finished first,
     * the first answer after returning says "connecting" (and a fresh
     * connection-state "ready" follows), so exactly one of them replaces the
     * socket. Current packages read the recovery phase instead.
     */
    private var resumeAnswerPending = false
    private var revisionAtResume = -1
    private var publishedRecovery: RecoveryState? = null
    private var foreground = false
    private var slideshowActive = false
    private var keepAwake = false
    private val privacyCoverState = PrivacyCoverState(initialActive = false)
    private var shareResult: CompletableDeferred<Boolean>? = null
    private val shareAction by lazy { "$packageName.SHARE_SELECTED.${UUID.randomUUID()}" }
    private val events = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.action) {
                shareAction -> shareResult?.complete(true)
                AudioManager.ACTION_AUDIO_BECOMING_NOISY -> pauseMedia(interruption = true)
            }
        }
    }
    private var eventsRegistered = false
    private val sharePicker = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        val result = shareResult
        // Selection arrives via IntentSender; RESULT_OK is not a delivery receipt.
        lifecycleScope.launch { delay(300); result?.complete(false) }
    }
    private val dictation by lazy { VoiceDictation(this) { detail ->
        mainView?.evaluateJavascript("window.dispatchEvent(new CustomEvent('stimma:voice',{detail:$detail}))", null)
    } }
    private var microphoneAnswer: CompletableDeferred<Boolean>? = null
    private val microphonePermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        microphoneAnswer?.complete(granted); microphoneAnswer = null
    }
    private var documentAnswer: CompletableDeferred<Uri?>? = null
    private val documentPicker = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        documentAnswer?.complete(result.data?.data.takeIf { result.resultCode == RESULT_OK }); documentAnswer = null
    }
    private var picker: ValueCallback<Array<Uri>>? = null
    private val filePicker = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        picker?.onReceiveValue(pickedFiles(result.resultCode, result.data)); picker = null
    }
    /**
     * Stimma's own picker, share sheet, print dialog or a file it opened is in
     * front. The page keeps working behind it (uploads already started must
     * finish), so the connection is not suspended for that pause, up to
     * [HANDOFF_GRACE_MILLIS]. Anything else that pauses the app suspends it.
     */
    private var handingOff = false
    private var connectionHeld = false
    private var heldConnectionTimeout: Job? = null
    private fun handOff() { handingOff = true }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        volumeControlStream = AudioManager.STREAM_MUSIC
        ContextCompat.registerReceiver(this, events,
            IntentFilter(shareAction).apply { addAction(AudioManager.ACTION_AUDIO_BECOMING_NOISY) },
            ContextCompat.RECEIVER_NOT_EXPORTED)
        eventsRegistered = true
        root = FrameLayout(this).apply { setBackgroundColor(BACKGROUND) }
        setContentView(root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            root.addView(TextView(this).apply { setText(R.string.update_webview); setTextColor(Color.WHITE) })
            return
        }
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        cover = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER; setBackgroundColor(BACKGROUND)
            setPadding(dp(24), dp(24), dp(24), dp(24))
            addView(ProgressBar(this@MainActivity).apply {
                indeterminateTintList = android.content.res.ColorStateList.valueOf(Color.rgb(45, 212, 191))
            }, LinearLayout.LayoutParams(dp(28), dp(28)))
        }
        waiting = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER; visibility = View.INVISIBLE
            addView(TextView(this@MainActivity).apply {
                setText(R.string.connecting)
                setTextColor(Color.LTGRAY)
                textSize = 14f
                gravity = Gravity.CENTER
                maxWidth = dp(360)
            }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT))
            addView(Button(this@MainActivity).apply {
                setText(R.string.choose_server)
                isAllCaps = false
                textSize = 14f
                setTextColor(Color.rgb(45, 212, 191))
                minWidth = 0
                minimumWidth = 0
                minHeight = dp(44)
                minimumHeight = dp(44)
                setPadding(dp(16), 0, dp(16), 0)
                background = android.graphics.drawable.RippleDrawable(
                    android.content.res.ColorStateList.valueOf(Color.argb(32, 45, 212, 191)),
                    android.graphics.drawable.ColorDrawable(Color.TRANSPARENT), null)
                setOnClickListener { model.cancelRestore(); ready.add(setupView); render() }
            }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                topMargin = dp(8)
            })
        }
        cover.addView(waiting, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            topMargin = dp(24)
        })
        privacyCover = FrameLayout(this).apply {
            setBackgroundColor(BACKGROUND)
            visibility = View.GONE
            isClickable = true
            isFocusable = true
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
            addView(ImageView(this@MainActivity).apply {
                setImageResource(R.drawable.ic_stimma)
                alpha = 0.28f
                contentDescription = null
            }, FrameLayout.LayoutParams(dp(72), dp(72), Gravity.CENTER))
        }
        setupView = createWebView(model.setup, "/mobile.html")
        root.addView(setupView, fullSize())
        root.addView(privacyCover, fullSize())
        root.addView(cover, fullSize())
        showCover()
        val debugPort = if (BuildConfig.DEBUG && android.os.Build.HARDWARE in setOf("ranchu", "goldfish")) intent.getIntExtra("localBackendPort", 0).takeIf { it != 0 } else null
        model.start(debugPort)
        lifecycleScope.launch { model.updates.collect { render() } }
        lifecycleScope.launch {
            for (returned in model.browserReturns) {
                startActivity(Intent(this@MainActivity, MainActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP))
            }
        }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val view = if (model.showConnections) setupView else mainView
                when {
                    model.restoring -> model.cancelRestore()
                    model.showConnections && mainView != null -> { model.showConnections = false; model.changed() }
                    view != null && !model.showConnections -> view.evaluateJavascript(
                        """(()=>{const layer=Boolean(document.querySelector('[data-modal-layer]'));const event=new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true});window.dispatchEvent(event);return layer||event.defaultPrevented})()"""
                    ) { consumed ->
                        if (consumed != "true" && view === mainView && !model.showConnections) {
                            if (view.canGoBack()) view.goBack()
                            else moveTaskToBack(true)
                        }
                    }
                    view?.canGoBack() == true -> view.goBack()
                    else -> moveTaskToBack(true)
                }
            }
        })
    }

    private fun fullSize() = FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT)
    private fun showCover() {
        if (cover.visibility == View.VISIBLE && coverEpoch > 0) return
        cover.visibility = View.VISIBLE; waiting.visibility = View.INVISIBLE
        val epoch = ++coverEpoch
        lifecycleScope.launch { delay(4500); if (epoch == coverEpoch && cover.visibility == View.VISIBLE) waiting.visibility = View.VISIBLE }
    }
    private fun render() {
        if (!::setupView.isInitialized) return
        if (model.main !== mainTransport || model.devServerURL != mainDevOrigin) {
            slideshowActive = false; keepAwake = false
            privacyCoverState.reset()
            mainTransport?.let { CookieManager.getInstance().setCookie(it.origin, "${it.cookieName}=; Max-Age=0; Path=/", null) }
            mainView?.let { ready.remove(it); root.removeView(it); it.destroy() }
            mainTransport = model.main
            mainDevOrigin = model.devServerURL
            mainView = if (mainDevOrigin != null) createWebView(model.setup, "/", mainDevOrigin)
                else model.main?.let { createWebView(it, "/") }
            mainView?.let { root.addView(it, 0, fullSize()) }
            publishedRecovery = null
        }
        privacyCoverState.setPresenting(mainView != null && !model.showConnections)
        if (showingConnections != model.showConnections) {
            showingConnections = model.showConnections
            if (showingConnections) pauseMedia()
            else dispatchAppActive(mainView, foreground)
        }
        applyPresentationPolicy()
        setupView.visibility = if (model.showConnections) View.VISIBLE else View.GONE
        mainView?.visibility = if (model.showConnections) View.GONE else View.VISIBLE
        val visible = if (model.showConnections) setupView else mainView
        if (model.restoring || visible !in ready) showCover()
        else { cover.visibility = View.GONE; coverEpoch += 1 }
        // Current UI packages follow this one event; the two after it remain for older packages.
        val recovery = model.recovery.state
        if (recovery != publishedRecovery) {
            publishedRecovery = recovery
            mainView?.evaluateJavascript("window.dispatchEvent(new CustomEvent('stimma:transport-state',{detail:${recovery.toJson()}}))", null)
        }
        mainView?.evaluateJavascript("window.dispatchEvent(new CustomEvent('stimma:connection-state',{detail:${JSONObject.quote(model.connectionState)}}))", null)
        if (transportRevision != model.transportRevision) {
            transportRevision = model.transportRevision
            mainView?.evaluateJavascript("window.dispatchEvent(new Event('stimma:transport-resumed'))", null)
        }
        setupView.evaluateJavascript("window.dispatchEvent(new Event('stimma:connection-info'))", null)
    }

    private fun createWebView(transport: MobileTransport, path: String, devOrigin: String? = null): WebView {
        check(WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER))
        check(devOrigin == null || BuildConfig.DEBUG)
        val allowedOrigin = devOrigin ?: transport.origin
        fun matchesOrigin(uri: Uri): Boolean {
            val expected = Uri.parse(allowedOrigin)
            fun port(value: Uri) = if (value.port != -1) value.port else if (value.scheme == "https") 443 else 80
            return uri.scheme == expected.scheme && uri.host == expected.host && port(uri) == port(expected) && uri.userInfo == null
        }
        val view = WebView(this)
        view.setBackgroundColor(BACKGROUND)
        view.settings.apply {
            javaScriptEnabled = true; domStorageEnabled = true
            allowFileAccess = false; allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            setSupportMultipleWindows(false)
            mediaPlaybackRequiresUserGesture = true
        }
        CookieManager.getInstance().setAcceptThirdPartyCookies(view, false)
        WebViewCompat.addDocumentStartJavaScript(view, "window.stimmaNativeFeatures=Object.freeze(${JSONArray(NATIVE_FEATURES)})", setOf(allowedOrigin))
        WebViewCompat.addWebMessageListener(view, "stimmaAndroid", setOf(allowedOrigin)) { source, message, origin, mainFrame, reply ->
            if (!mainFrame || !matchesOrigin(origin) || source !== view || !isAppDocument(source.url) || source.url?.let { matchesOrigin(Uri.parse(it)) } != true) return@addWebMessageListener
            val request = runCatching { JSONObject(message.data ?: "") }.getOrNull() ?: return@addWebMessageListener
            val id = request.optLong("id", -1)
            if (id < 0) return@addWebMessageListener
            lifecycleScope.launch {
                val response = JSONObject().put("id", id)
                try {
                    val result = command(view, request.getString("method"), request.optJSONObject("args") ?: JSONObject())
                    response.put("result", result ?: JSONObject.NULL)
                } catch (error: Exception) { response.put("error", if (error is PhoneMessage || error is IllegalArgumentException && error.message == DevServerAddress.HELP) error.message else "The mobile request could not be completed. Please try again.") }
                if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) reply.postMessage(response.toString())
            }
        }
        if (transport !== model.setup || devOrigin != null) {
            val preferences = LocalPreferences(this, model.auth.user?.getString("id") ?: "emulator", model.selected!!.getString("deviceId"))
            var bootstrap = WebViewCompat.addDocumentStartJavaScript(view, preferences.script(allowedOrigin), setOf(allowedOrigin))
            WebViewCompat.addWebMessageListener(view, "stimmaPreferences", setOf(allowedOrigin)) { source, message, origin, mainFrame, _ ->
                if (mainFrame && source === view && isAppDocument(source.url) && matchesOrigin(origin) &&
                    source.url?.let { matchesOrigin(Uri.parse(it)) } == true) {
                    runCatching {
                        preferences.save(JSONObject(message.data ?: "{}"))
                        bootstrap.remove()
                        bootstrap = WebViewCompat.addDocumentStartJavaScript(view, preferences.script(allowedOrigin), setOf(allowedOrigin))
                    }
                }
            }
        }
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (!request.isForMainFrame && (request.url.scheme == "blob" || matchesOrigin(request.url))) return false
                if (request.isForMainFrame && matchesOrigin(request.url) && request.url.path.let { it == "/index.html" || it == "/mobile.html" || it == "/" || it?.startsWith("/api/") == false && !it.orEmpty().substringAfterLast('/').contains('.') }) return false
                if (request.isForMainFrame && request.hasGesture() && request.url.scheme in setOf("http", "https")) openExternal(request.url.toString())
                return true
            }
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                if (devOrigin == null && !matchesOrigin(request.url)) return blocked()
                return null
            }
            override fun onReceivedSslError(view: WebView, handler: android.webkit.SslErrorHandler, error: android.net.http.SslError) { handler.cancel() }
            override fun onRenderProcessGone(view: WebView, detail: android.webkit.RenderProcessGoneDetail): Boolean {
                root.removeView(view)
                ready.remove(view)
                view.destroy()
                if (!recreatingRenderer) { recreatingRenderer = true; root.post { recreate() } }
                return true
            }
        }
        view.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(webView: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                picker?.onReceiveValue(null); picker = callback
                return try { handOff(); filePicker.launch(params.createIntent()); true } catch (_: Exception) { picker = null; handingOff = false; false }
            }
        }
        if (devOrigin != null) {
            view.settings.cacheMode = WebSettings.LOAD_NO_CACHE
            view.loadUrl(devOrigin + path)
        } else CookieManager.getInstance().setCookie(transport.origin, transport.cookie) { accepted ->
            if (accepted) view.loadUrl(transport.origin + path)
        }
        return view
    }

    private fun isAppDocument(url: String?): Boolean {
        val path = url?.let { Uri.parse(it).path } ?: return false
        return !Regex("^/(api|ws|assets)(/|$)").containsMatchIn(path)
    }
    private fun blocked() = WebResourceResponse("text/plain", "utf-8", 403, "Forbidden", emptyMap(), "Blocked".byteInputStream())
    private fun openExternal(value: String) {
        val uri = Uri.parse(value)
        require(uri.scheme in setOf("https", "http") && uri.host != null && uri.userInfo == null)
        CustomTabsIntent.Builder().build().launchUrl(this, uri)
    }

    private suspend fun command(view: WebView, method: String, args: JSONObject): Any? = when (method) {
        "interfaceReady" -> {
            ready.add(view)
            render()
            // Keep interfaceReady separate from resume confirmation: if a
            // reloaded page finished booting while still covered, prompt it
            // with the current activation token to confirm.
            if (view === mainView && privacyCoverState.coverVisible && foreground && !model.showConnections) {
                dispatchAppActive(view, true)
            }
            null
        }
        "setSlideshowActive" -> {
            require(view === mainView && !model.showConnections)
            slideshowActive = args.getBoolean("active")
            applyPresentationPolicy(); null
        }
        "setKeepAwake" -> {
            require(view === mainView && !model.showConnections)
            keepAwake = args.getBoolean("active")
            applyPresentationPolicy(); null
        }
        "setPrivacyProtection" -> {
            require(view === mainView)
            privacyCoverState.setProtected(args.getBoolean("enabled"))
            applyPresentationPolicy(); null
        }
        "privacyReady" -> {
            require(view === mainView)
            val token = if (args.has("token") && !args.isNull("token")) args.getLong("token") else null
            if (token != null) {
                privacyCoverState.confirmResume(token)
                applyPresentationPolicy()
            }
            null
        }
        "connectionInfo" -> model.info()
        "cancelRestore" -> { model.cancelRestore(); model.info() }
        "signIn" -> { model.login(::openExternal); model.info() }
        "refreshDevices" -> model.refreshDevices()
        "connectDevServer" -> {
            require(BuildConfig.DEBUG && view === setupView && model.showConnections)
            model.connectDevServer(args.getString("address")); null
        }
        "selectServer" -> { model.select(args.getString("deviceId")); "connecting" }
        "showConnections" -> { model.showConnections = true; model.changed(); null }
        "closeConnections" -> { if (mainView != null) model.showConnections = false; model.changed(); null }
        "reload" -> { if (model.devServerURL != null) mainView?.reload() else model.reload(); null }
        "logout" -> { model.logout(); null }
        "disconnect" -> { model.disconnect(); null }
        "getState" -> JSONObject().put("activeDeviceId", model.selected?.optString("deviceId") ?: "none")
            .put("connectionState", legacyConnectionAnswer(view)).put("localDeviceId", model.clientId).put("devices", model.devices)
            .put("recovery", model.recovery.state.toJson())
        "authStatus" -> JSONObject().put("ok", true).put("status", 200).put("data", JSONObject()
            .put("authenticated", model.auth.user != null).put("privacy_lockdown", false).put("user", model.auth.user ?: JSONObject.NULL))
        "openExternal" -> { openExternal(args.getString("url")); null }
        "share" -> {
            check(shareResult == null) { "A share sheet is already open." }
            val name = args.getString("filename")
            require(validExportName(name))
            val file = withContext(Dispatchers.IO) {
                stagedExport(name) { file ->
                    if (args.has("base64")) file.writeBytes(exportBytes(args))
                    else {
                        val bytes = args.getJSONArray("bytes")
                        require(bytes.length() <= EXPORT_LIMIT)
                        file.outputStream().buffered().use { output -> for (index in 0 until bytes.length()) { val value = bytes.getInt(index); require(value in 0..255); output.write(value) } }
                    }
                }
            }
            val uri = FileProvider.getUriForFile(this, "$packageName.exports", file)
            val result = CompletableDeferred<Boolean>()
            shareResult = result
            val selected = PendingIntent.getBroadcast(this, 0, Intent(shareAction).setPackage(packageName),
                PendingIntent.FLAG_CANCEL_CURRENT or PendingIntent.FLAG_MUTABLE)
            var handedOff = false
            try {
                handOff()
                sharePicker.launch(Intent.createChooser(Intent(Intent.ACTION_SEND).setType(contentResolver.getType(uri) ?: "application/octet-stream")
                    .putExtra(Intent.EXTRA_STREAM, uri).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION), "Share", selected.intentSender))
                handedOff = withTimeoutOrNull(600000) { result.await() } ?: false
                handedOff
            } finally {
                selected.cancel()
                shareResult = null
                if (!handedOff) withContext(Dispatchers.IO) { file.parentFile?.deleteRecursively() }
            }
        }
        "saveFile" -> {
            require(view === mainView && !model.showConnections)
            val name = args.getString("filename")
            require(validExportName(name))
            val data = withContext(Dispatchers.Default) { exportBytes(args) }
            val mimeType = MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substringAfterLast('.', "").lowercase())
                ?: "application/octet-stream"
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                JSONObject().put("location", withContext(Dispatchers.IO) { saveToMediaStore(contentResolver, name, mimeType, data) }.location)
            } else {
                // Android 9 has no shared collections without storage permission: let the person pick the place.
                check(documentAnswer == null) { "A save is already open." }
                val answer = CompletableDeferred<Uri?>()
                documentAnswer = answer
                handOff()
                documentPicker.launch(Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType(mimeType).putExtra(Intent.EXTRA_TITLE, name))
                val uri = answer.await()
                if (uri == null) false
                else {
                    withContext(Dispatchers.IO) { contentResolver.openOutputStream(uri)?.use { it.write(data) } ?: error("No output stream") }
                    JSONObject().put("location", "chosen")
                }
            }
        }
        "print" -> {
            require(view === mainView && !model.showConnections)
            val title = args.optString("title").trim().take(80).ifEmpty { "Stimma" }
            val finished = CompletableDeferred<Unit>()
            // The WebView's own background fills the page margins; paper is white.
            view.setBackgroundColor(Color.WHITE)
            val pages = view.createPrintDocumentAdapter(title)
            // Resolves when the print dialog closes, so the page keeps its print content until then.
            handOff()
            (getSystemService(PRINT_SERVICE) as PrintManager).print(title, object : PrintDocumentAdapter() {
                override fun onStart() = pages.onStart()
                override fun onLayout(old: PrintAttributes?, new: PrintAttributes, cancel: CancellationSignal?, callback: LayoutResultCallback, extras: Bundle?) =
                    pages.onLayout(old, new, cancel, callback, extras)
                override fun onWrite(range: Array<out PageRange>, destination: ParcelFileDescriptor, cancel: CancellationSignal?, callback: WriteResultCallback) =
                    pages.onWrite(range, destination, cancel, callback)
                override fun onFinish() { pages.onFinish(); finished.complete(Unit) }
            }, null)
            try { withTimeoutOrNull(600000) { finished.await() } } finally { view.setBackgroundColor(BACKGROUND) }
            null
        }
        "openFile" -> {
            require(view === mainView && !model.showConnections)
            val name = args.getString("filename")
            require(validExportName(name))
            val file = withContext(Dispatchers.IO) { stagedExport(name) { it.writeBytes(exportBytes(args)) } }
            val uri = FileProvider.getUriForFile(this, "$packageName.exports", file)
            val intent = Intent(Intent.ACTION_VIEW).setDataAndType(uri, exportMime(name, args))
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            try { handOff(); startActivity(intent) }
            catch (_: ActivityNotFoundException) { handingOff = false; throw PhoneMessage("No app on this phone opens ${name.substringAfterLast('.', "these").uppercase()} files.") }
            true
        }
        "printFile" -> {
            require(view === mainView && !model.showConnections)
            val name = args.getString("filename")
            require(validExportName(name))
            if (exportMime(name, args) != "application/pdf") throw PhoneMessage("Only PDFs print directly.")
            val file = withContext(Dispatchers.IO) { stagedExport(name) { it.writeBytes(exportBytes(args)) } }
            val finished = CompletableDeferred<Unit>()
            handOff()
            // A PDF goes to the print system as it is: its own pages, sizes and margins.
            (getSystemService(PRINT_SERVICE) as PrintManager).print(name.substringBeforeLast('.'), object : PrintDocumentAdapter() {
                override fun onLayout(old: PrintAttributes?, new: PrintAttributes, cancel: CancellationSignal?, callback: LayoutResultCallback, extras: Bundle?) {
                    if (cancel?.isCanceled == true) { callback.onLayoutCancelled(); return }
                    callback.onLayoutFinished(PrintDocumentInfo.Builder(name).setContentType(PrintDocumentInfo.CONTENT_TYPE_DOCUMENT)
                        .setPageCount(PrintDocumentInfo.PAGE_COUNT_UNKNOWN).build(), old == null)
                }
                override fun onWrite(range: Array<out PageRange>, destination: ParcelFileDescriptor, cancel: CancellationSignal?, callback: WriteResultCallback) {
                    try {
                        file.inputStream().use { input -> ParcelFileDescriptor.AutoCloseOutputStream(destination).use { input.copyTo(it) } }
                        if (cancel?.isCanceled == true) callback.onWriteCancelled() else callback.onWriteFinished(arrayOf(PageRange.ALL_PAGES))
                    } catch (error: Exception) { callback.onWriteFailed(error.message) }
                }
                override fun onFinish() { finished.complete(Unit) }
            }, null)
            try { withTimeoutOrNull(600000) { finished.await() } } finally { withContext(Dispatchers.IO) { file.parentFile?.deleteRecursively() } }
            null
        }
        "voiceStatus" -> JSONObject().put("available", dictation.available)
            .put("permission", if (microphoneGranted()) "granted" else "prompt")
        "voiceStart" -> {
            require(view === mainView && !model.showConnections)
            if (!dictation.available) JSONObject().put("started", false).put("reason", "unavailable")
            else {
                val asked = dictation.session
                val granted = microphoneGranted() || run {
                    check(microphoneAnswer == null) { "The microphone prompt is already open." }
                    val answer = CompletableDeferred<Boolean>()
                    microphoneAnswer = answer
                    microphonePermission.launch(Manifest.permission.RECORD_AUDIO)
                    answer.await()
                }
                when {
                    !granted -> JSONObject().put("started", false).put("reason", "denied").put("message", VoiceDictation.PERMISSION_MESSAGE)
                    // Cancelled while the prompt was open.
                    asked != dictation.session -> JSONObject().put("started", false).put("reason", "cancelled")
                    else -> JSONObject().put("started", true).put("session", dictation.start())
                }
            }
        }
        "voiceStop" -> dictation.stop()
        "voiceCancel" -> { dictation.invalidate(); null }
        else -> error("Unsupported native command.")
    }

    private fun microphoneGranted() =
        ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    /** Bytes sent as base64, refused before decoding when over the export limit. */
    /** A fresh file under the exports cache, which the FileProvider serves; day-old ones are cleared. */
    private fun stagedExport(name: String, write: (File) -> Unit): File {
        val root = File(cacheDir, "exports").apply { mkdirs() }
        root.listFiles().orEmpty().filter { it.lastModified() < System.currentTimeMillis() - 86400000 }.forEach { it.deleteRecursively() }
        val file = File(File(root, UUID.randomUUID().toString()).apply { mkdirs() }, name)
        write(file)
        return file
    }
    private fun exportMime(name: String, args: JSONObject): String =
        MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substringAfterLast('.', "").lowercase())
            ?: args.optString("mime").takeIf { it.matches(Regex("^[a-z]+/[a-z0-9.+-]+$")) } ?: "application/octet-stream"
    /** Every file the picker returns: several arrive as clip data, which the platform's own parser ignores. */
    private fun pickedFiles(resultCode: Int, data: Intent?): Array<Uri>? {
        if (resultCode != RESULT_OK || data == null) return null
        val clip = data.clipData
        if (clip != null && clip.itemCount > 0) return Array(clip.itemCount) { clip.getItemAt(it).uri }
        return WebChromeClient.FileChooserParams.parseResult(resultCode, data)
    }

    private fun exportBytes(args: JSONObject): ByteArray {
        val encoded = args.getString("base64")
        require(encoded.length <= base64Length(EXPORT_LIMIT.toLong()))
        return Base64.decode(encoded, Base64.DEFAULT)
    }

    private fun applyPresentationPolicy() {
        val presenting = mainView != null && !model.showConnections
        privacyCoverState.setPresenting(presenting)
        val orientation = if (presenting && slideshowActive) ActivityInfo.SCREEN_ORIENTATION_SENSOR
            else ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
        if (requestedOrientation != orientation) requestedOrientation = orientation
        if (foreground && presenting && keepAwake) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        if (privacyCoverState.secureWindow) window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
        if (::privacyCover.isInitialized) {
            privacyCover.visibility = if (privacyCoverState.coverVisible) View.VISIBLE else View.GONE
        }
    }

    private fun dispatchAppActive(view: WebView?, active: Boolean) {
        val token = privacyCoverState.activationGeneration
        view?.evaluateJavascript(
            "window.__stimmaPrivacyToken=$token;window.dispatchEvent(new CustomEvent('stimma:app-active',{detail:$active}))",
            null
        )
    }

    private fun pauseMedia(interruption: Boolean = false) {
        val event = if (interruption) "stimma:media-interruption" else "stimma:app-active"
        val tokenPrefix = if (interruption) "" else "window.__stimmaPrivacyToken=${privacyCoverState.activationGeneration};"
        val script = "document.querySelectorAll('audio,video').forEach(media=>media.pause());${tokenPrefix}window.dispatchEvent(new CustomEvent('$event',{detail:false}))"
        if (::setupView.isInitialized) setupView.evaluateJavascript(script, null)
        mainView?.evaluateJavascript(script, null)
    }

    private fun legacyConnectionAnswer(view: WebView): String {
        val state = model.connectionState
        if (!resumeAnswerPending || view !== mainView) return state
        resumeAnswerPending = false
        if (state != "ready" || model.transportRevision == revisionAtResume) return state
        // transport-resumed already went out for this return; re-send the ready state after this answer.
        lifecycleScope.launch { model.changed() }
        return "connecting"
    }

    override fun onResume() {
        super.onResume()
        foreground = true
        privacyCoverState.setActive(true)
        applyPresentationPolicy()
        resumeAnswerPending = true
        revisionAtResume = model.transportRevision
        if (::setupView.isInitialized) setupView.onResume()
        mainView?.onResume()
        dispatchAppActive(mainView, !model.showConnections)
        handingOff = false
        heldConnectionTimeout?.cancel(); heldConnectionTimeout = null
        // Back from Stimma's own sheet with the connection never suspended: nothing to recover.
        if (connectionHeld) connectionHeld = false else model.foreground(true)
    }
    override fun onPause() {
        foreground = false
        privacyCoverState.setActive(false)
        // Show the native cover synchronously before pausing the WebView or
        // returning to the OS so Recents/resume never expose stale private frames.
        applyPresentationPolicy()
        pauseMedia()
        if (::setupView.isInitialized) setupView.onPause()
        mainView?.onPause()
        if (handingOff && !isFinishing) {
            connectionHeld = true
            heldConnectionTimeout = lifecycleScope.launch {
                delay(HANDOFF_GRACE_MILLIS)
                if (!foreground && connectionHeld) { connectionHeld = false; model.foreground(false) }
            }
        } else model.foreground(false)
        super.onPause()
    }
    override fun onStop() {
        // Never keep listening once the app is out of sight.
        dictation.invalidate()
        super.onStop()
    }
    override fun onDestroy() {
        shareResult?.complete(false)
        microphoneAnswer?.complete(false)
        documentAnswer?.complete(null)
        if (eventsRegistered) unregisterReceiver(events)
        picker?.onReceiveValue(null); picker = null
        if (::setupView.isInitialized) setupView.destroy()
        mainView?.destroy()
        super.onDestroy()
    }
    companion object {
        private val BACKGROUND = Color.rgb(11, 14, 20)
        private const val EXPORT_LIMIT = 64 * 1024 * 1024
        /** How long a picker or share sheet may stay open before the connection is suspended as usual. */
        private const val HANDOFF_GRACE_MILLIS = 5 * 60 * 1000L
    }
}
