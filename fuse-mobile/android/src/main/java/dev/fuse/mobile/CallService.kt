package dev.fuse.mobile

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.webkit.CookieManager
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONObject
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException

internal class CallService : Service(), CallIO {
    private class Start(val server: String, val settings: JSONObject, val notify: (JSONObject) -> Unit)

    companion object {
        private const val CHANNEL = "voice"
        private const val ID = 1
        private val client = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
            .pingInterval(15, TimeUnit.SECONDS).build()
        private var pending: Start? = null
        private var running: CallService? = null
        val active get() = pending != null || running != null

        // Keep the page callback and call parameters in process, never in persisted intents.
        fun start(context: Context, server: String, settings: JSONObject, notify: (JSONObject) -> Unit) {
            if (active) return
            pending = Start(server, settings, notify)
            try {
                context.startForegroundService(Intent(context, CallService::class.java).setAction("start"))
            } catch (_: RuntimeException) {
                pending = null
                notify(event("error").put("text", "Open Fuse to start the call."))
                notify(event("ended"))
            }
        }

        fun bind(thread: String) {
            pending?.settings?.put("thread_id", thread) ?: running?.call?.bind(thread)
        }

        fun control(command: String) {
            val waiting = pending
            if (waiting != null) {
                when (command) {
                    "end" -> { pending = null; waiting.notify(event("ended")) }
                    "pause", "resume" -> waiting.settings.put("paused", command == "pause")
                }
            } else running?.call?.command(command)
        }
    }

    private val main = Handler(Looper.getMainLooper())
    private val notifications by lazy { getSystemService(NotificationManager::class.java)!! }
    private val wake by lazy {
        getSystemService(PowerManager::class.java)!!.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Fuse:voice")
    }
    private val audio by lazy { CallAudio(this, main, { control("pause") }, ::audioError) }
    private lateinit var start: Start
    private lateinit var call: Call
    private var socket: WebSocket? = null

    override fun onBind(intent: Intent) = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action
        val request = pending
        if (action == "start" && request != null) {
            pending = null
            running = this
            start = request
            call = Call(start.settings, this)
            try {
                notifications.createNotificationChannel(NotificationChannel(CHANNEL, "Voice calls", NotificationManager.IMPORTANCE_LOW))
                startForeground(ID, notification("Connecting"))
                wake.acquire()
                connect()
            } catch (_: RuntimeException) {
                call.end("Unable to start voice. Check microphone and notification permissions.")
            }
        } else if (running === this && action != null) {
            control(action)
        } else {
            if (action == "start" && running == null) {
                // Ended before it began: Android still requires the notification it was promised.
                notifications.createNotificationChannel(NotificationChannel(CHANNEL, "Voice calls", NotificationManager.IMPORTANCE_LOW))
                runCatching {
                    startForeground(ID, Notification.Builder(this, CHANNEL).setSmallIcon(android.R.drawable.ic_btn_speak_now)
                        .setContentTitle("Fuse voice").build())
                }
                stopForeground(STOP_FOREGROUND_REMOVE)
            }
            stopSelf(startId)
        }
        return START_NOT_STICKY
    }

    private fun notification(state: String): Notification {
        val immutable = PendingIntent.FLAG_IMMUTABLE
        fun action(label: String, type: String): Notification.Action {
            val intent = Intent(this, CallService::class.java).setAction(type)
            return Notification.Action.Builder(null, label, PendingIntent.getService(this, ID, intent, immutable)).build()
        }
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now).setContentTitle("Fuse voice").setContentText(state)
            .setOngoing(true).setOnlyAlertOnce(true).setCategory(Notification.CATEGORY_CALL)
            .setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(PendingIntent.getActivity(this, ID, Intent(this, MainActivity::class.java), immutable))
            .addAction(if (call.paused) action("Resume", "resume") else action("Pause", "pause"))
            .addAction(action("End", "end")).build()
    }

    private fun connect() {
        val endpoint = "${start.server}/chat/call"
        val cookie = CookieManager.getInstance().getCookie(endpoint)?.split(';')
            ?.map { it.trim() }?.firstOrNull { it.startsWith("session=") }
            ?: return call.end("Sign in to Fuse to start a call.")
        val request = Request.Builder().url(endpoint).header("Cookie", cookie).header("Origin", start.server).build()
        val ws = client.newWebSocket(request, Listener())
        socket = ws
        main.postDelayed({ if (socket === ws) { if (call.ready) call.stable() else disconnect(true) } }, 20000)
    }

    private inner class Listener : WebSocketListener() {
        private fun post(ws: WebSocket, block: () -> Unit) {
            main.post {
                if (socket === ws) {
                    try { block() } catch (_: Exception) { call.end("Invalid voice response.") }
                }
            }
        }
        override fun onOpen(webSocket: WebSocket, response: Response) = post(webSocket) { call.open() }
        override fun onMessage(webSocket: WebSocket, text: String) = post(webSocket) { call.receive(JSONObject(text)) }
        override fun onMessage(webSocket: WebSocket, bytes: ByteString) = post(webSocket) { call.audio(bytes.toByteArray()) }
        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) = post(webSocket) {
            webSocket.close(1000, null)
            disconnect(retryableClose(code))
        }
        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) = post(webSocket) {
            disconnect(t !is SSLException && (response == null || response.code >= 500))
        }
    }

    private fun disconnect(retryable: Boolean) {
        socket?.cancel()
        socket = null
        val delay = call.disconnected(retryable) ?: return
        main.postDelayed({ if (!call.ended) connect() }, delay)
    }

    override fun send(message: JSONObject) {
        socket?.send(message.toString())
    }

    override fun emit(message: JSONObject) {
        if (message.optString("type") == "state") {
            notifications.notify(ID, notification(message.getString("state").replaceFirstChar { it.uppercase() }))
        }
        start.notify(message)
    }

    override fun record() {
        runCatching {
            audio.start { bytes ->
                val ws = socket
                if (ws != null && ws.queueSize() < 16000) ws.send(bytes)
                if (!call.speaking) emit(event("level").put("value", loudness(bytes)))
            }
        }.onFailure { audioError() }
    }

    private fun audioError() = call.end("Voice audio unavailable. Check your microphone or headset and try again.")
    override fun stopRecording() = audio.stop()
    override fun silence() = audio.silence()
    override fun play(bytes: ByteArray, started: () -> Unit, completed: () -> Unit) {
        runCatching { audio.play(bytes, started, completed) }.onFailure { audioError() }
    }

    override fun finish() {
        main.removeCallbacksAndMessages(null)
        if (call.ready) socket?.close(1000, null) else socket?.cancel()
        socket = null
        if (wake.isHeld) wake.release()
        running = null
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        if (running === this) call.end()
        super.onDestroy()
    }
}
