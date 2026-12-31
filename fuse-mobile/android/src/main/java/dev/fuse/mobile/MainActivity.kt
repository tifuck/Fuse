package dev.fuse.mobile

import android.Manifest.permission.POST_NOTIFICATIONS
import android.Manifest.permission.RECORD_AUDIO
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.pm.PackageManager.PERMISSION_GRANTED
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.view.WindowInsets
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONObject

class MainActivity : Activity() {
    private val preferences by lazy { getPreferences(MODE_PRIVATE) }
    private lateinit var root: FrameLayout
    private var page: WebView? = null
    private var committed = false
    private var inForeground = false
    private var permissionPending = false
    private var resumeStart: (() -> Unit)? = null
    private var waitingStart: JSONObject? = null
    private var files: ValueCallback<Array<Uri>>? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        root = FrameLayout(this)
        window.setDecorFitsSystemWindows(false)
        root.setOnApplyWindowInsetsListener { view, insets ->
            val pad = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout() or WindowInsets.Type.ime())
            view.setPadding(pad.left, pad.top, pad.right, pad.bottom)
            WindowInsets.CONSUMED
        }
        setContentView(root)
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            AlertDialog.Builder(this).setMessage("Update Android System WebView to use Fuse.")
                .setPositiveButton("Close") { _, _ -> finish() }.setOnCancelListener { finish() }.show()
            return
        }
        val server = origin(preferences.getString("server", null))
        if (server == null) chooseServer() else load(server)
    }

    private fun chooseServer() {
        val field = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setText(preferences.getString("server", "https://"))
            setSelection(text.length)
        }
        val dialog = AlertDialog.Builder(this).setTitle("Trusted Fuse server").setView(field)
            .setMessage("Only connect to a server you trust with your microphone and chats.")
            .setPositiveButton("Connect", null).setNegativeButton("Cancel", null)
            .setOnDismissListener { if (page == null) finish() }.show()
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val server = origin(field.text.toString().trim())
            if (server == null) field.error = "Enter an HTTPS address without credentials."
            else {
                preferences.edit().putString("server", server).apply()
                load(server)
                dialog.dismiss()
            }
        }
    }

    private fun leave() {
        committed = false
        resumeStart = null
        CallService.control("end")
    }

    private fun destroyPage() {
        leave()
        val old = page ?: return
        page = null
        root.removeView(old)
        old.destroy()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun load(server: String) {
        destroyPage()
        val web = WebView(this)
        page = web
        root.addView(web)
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = android.webkit.WebSettings.MIXED_CONTENT_NEVER_ALLOW
        }
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean =
                request.isForMainFrame && origin(request.url.toString()) != server

            override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
                if (page !== view) return
                leave()
                if (origin(url) != server) view.stopLoading()
            }

            override fun onPageCommitVisible(view: WebView, url: String) {
                if (page === view) committed = trustedChat(server, server, true, url)
            }

            override fun doUpdateVisitedHistory(view: WebView, url: String, isReload: Boolean) {
                if (page === view && !trustedChat(server, server, true, url)) leave()
            }

            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                if (page === view) { destroyPage(); chooseServer() }
                return true
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(view: WebView, chosen: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                files?.onReceiveValue(null)
                files = chosen
                return runCatching { startActivityForResult(params.createIntent(), FILES) }.onFailure { files = null }.isSuccess
            }

            // Dictation: the page may use the microphone once the app itself may.
            override fun onPermissionRequest(request: PermissionRequest) {
                val audio = arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
                if (origin(request.origin.toString()) != server || !request.resources.contentEquals(audio)) request.deny()
                else if (checkSelfPermission(RECORD_AUDIO) == PERMISSION_GRANTED) request.grant(audio)
                else {
                    request.deny()
                    requestPermissions(arrayOf(RECORD_AUDIO), DICTATION)
                }
            }
        }
        val allowed = setOf(server)
        WebViewCompat.addWebMessageListener(web, "FuseVoicePort", allowed) { view, message, source, mainFrame, reply ->
            if (view === page && committed && trustedChat(server, source.toString(), mainFrame, view.url) &&
                message.type == WebMessageCompat.TYPE_STRING) {
                val data = runCatching { JSONObject(message.data ?: "") }.getOrNull()
                if (data != null) handle(server, data, reply)
            }
        }
        // A reply proxy is scoped to the sending document. Never evaluate captions as script.
        WebViewCompat.addDocumentStartJavaScript(web, """
            if (window === window.top && location.pathname === '/chat') {
                const port = window.FuseVoicePort;
                window.FuseVoiceNative = { postMessage: data => port.postMessage(data) };
                port.onmessage = ({data}) => {
                    window.dispatchEvent(new CustomEvent('fuse-voice', { detail: JSON.parse(data) }));
                };
            }
        """.trimIndent(), allowed)
        web.loadUrl("$server/chat")
    }

    private fun handle(server: String, data: JSONObject, reply: JavaScriptReplyProxy) {
        fun emit(message: JSONObject) {
            // The meter is only worth waking the page for while it can be seen.
            if (message.optString("type") == "level" && !inForeground) return
            runCatching { reply.postMessage(message.toString()) }
        }
        val command = data.optString("type")
        if (command == "end") {
            if (resumeStart != null) emit(event("ended"))
            resumeStart = null
            CallService.control(command)
        } else if (command == "bind") {
            data.optString("thread_id").takeIf { it.isNotEmpty() }?.let {
                if (resumeStart != null) waitingStart?.put("thread_id", it)
                CallService.bind(it)
            }
        } else if (command == "pause" || command == "interrupt" || (command == "resume" && inForeground)) {
            CallService.control(command)
        } else if (command == "start" && inForeground && !CallService.active && !permissionPending) {
            val required = mutableListOf(RECORD_AUDIO)
            if (Build.VERSION.SDK_INT >= 33) required.add(POST_NOTIFICATIONS)
            fun permitted() = required.all { checkSelfPermission(it) == PERMISSION_GRANTED }
            if (permitted()) CallService.start(this, server, data, ::emit)
            else {
                waitingStart = data
                resumeStart = {
                    if (permitted()) CallService.start(this, server, data, ::emit)
                    else {
                        emit(event("error").put("text", "Allow microphone and notifications in Settings to make a call."))
                        emit(event("ended"))
                    }
                }
                permissionPending = true
                requestPermissions(required.toTypedArray(), 1)
            }
        }
    }

    @Deprecated("Used by the file chooser")
    override fun onActivityResult(code: Int, result: Int, data: Intent?) {
        super.onActivityResult(code, result, data)
        if (code != FILES) return
        files?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(result, data))
        files = null
    }

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, permissions, results)
        if (code == 1) {
            permissionPending = false
            if (inForeground) startIfPending()
        }
    }

    private fun startIfPending() {
        val start = resumeStart
        resumeStart = null
        if (committed) start?.invoke()
    }

    override fun onResume() {
        super.onResume()
        inForeground = true
        if (!permissionPending) startIfPending()
    }

    override fun onPause() {
        inForeground = false
        super.onPause()
    }

    private companion object {
        const val FILES = 2
        const val DICTATION = 3
    }

    @Deprecated("Handles WebView history")
    override fun onBackPressed() {
        when {
            CallService.active -> moveTaskToBack(true)
            page?.canGoBack() == true -> page?.goBack()
            else -> chooseServer()
        }
    }

    override fun onDestroy() {
        // Android may reclaim the page behind a call; the service carries on,
        // with its notification, until the app is opened again.
        if (isFinishing || !CallService.active) destroyPage()
        else page?.let { page = null; root.removeView(it); it.destroy() }
        super.onDestroy()
    }
}
