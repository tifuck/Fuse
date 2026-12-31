package dev.fuse.mobile

import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okio.ByteString
import org.json.JSONObject
import java.util.UUID
import kotlin.math.sqrt

internal fun origin(url: String?): String? {
    if (url == null) return null
    val parsed = url.toHttpUrlOrNull() ?: return null
    if (!parsed.isHttps || parsed.username.isNotEmpty() || parsed.password.isNotEmpty() ||
        '*' in parsed.host || '\\' in url) return null
    return parsed.newBuilder().encodedPath("/").query(null).fragment(null).build().toString().dropLast(1)
}

internal fun trustedChat(server: String, source: String, mainFrame: Boolean, url: String?): Boolean =
    mainFrame && origin(source) == server && origin(url) == server && url?.toHttpUrlOrNull()?.encodedPath == "/chat"

internal fun retryableClose(code: Int) = code in setOf(1001, 1006, 1011, 1012, 1013)

internal fun event(type: String) = JSONObject().put("type", type)

/** Loudness (RMS, 0 to 1) of little-endian PCM16. */
internal fun loudness(pcm: ByteString): Double {
    var sum = 0.0
    for (i in 0 until pcm.size - 1 step 2) {
        val sample = ((pcm[i].toInt() and 255) or (pcm[i + 1].toInt() shl 8)).toDouble()
        sum += sample * sample
    }
    return sqrt(sum / maxOf(1, pcm.size / 2)) / 32768
}

internal interface CallIO {
    fun send(message: JSONObject)
    fun emit(message: JSONObject)
    fun record()
    fun stopRecording()
    fun play(bytes: ByteArray, started: () -> Unit, completed: () -> Unit)
    fun silence()
    fun finish()
}

/** Serialized on the main looper; neither a reconnect nor an interrupt reuses a phrase. */
internal class Call(start: JSONObject, private val io: CallIO) {
    private class Phrase(val id: Long, val bytes: ByteArray)
    private val queue = ArrayDeque<Phrase>()
    private val settings = JSONObject(start, arrayOf(
        "thread_id", "model", "tools", "context", "reasoning_effort", "kind", "host_id", "project_id", "memory_off", "paused"
    )).put("type", "start").put("call_id", UUID.randomUUID().toString())
    private var pendingId: Long? = null
    private var serverState = "listening"
    private var retries = 0
    private var opened = false
    private var resuming = false
    var ready = false
        private set
    var paused = settings.optBoolean("paused")
        private set
    var ended = false
        private set

    val speaking get() = queue.isNotEmpty()

    fun open() {
        opened = true
        resuming = false
        io.send(settings.put("paused", paused))
    }

    private fun state(value: String) {
        if (!ended) io.emit(event("state").put("state", value))
    }

    private fun flush() {
        pendingId = null
        queue.clear()
        io.silence()
    }

    fun command(type: String) {
        if (ended) return
        if (type == "end") return end()
        if (type == "interrupt") {
            flush()
            if (opened) io.send(event(type))
            if (ready && !paused) state(serverState)
            return
        }
        if (type != "pause" && type != "resume" || paused == (type == "pause")) return
        paused = type == "pause"
        resuming = !paused && opened
        if (opened) io.send(event(type))
        if (paused) {
            flush()
            io.stopRecording()
            state("paused")
        } else if (ready) {
            serverState = "listening"
            io.record()
            state(serverState)
        } else state("reconnecting")
    }

    fun receive(message: JSONObject) {
        if (ended) return
        when (message.getString("type")) {
            "ready" -> {
                if (ready) return
                ready = true
                serverState = "listening"
                io.emit(message)
                if (!paused) io.record()
                state(if (paused) "paused" else serverState)
            }
            "audio" -> if (ready && !paused) pendingId = message.getLong("id")
            "interrupt" -> {
                flush()
                if (ready && !paused) state(serverState)
            }
            "state" -> {
                val value = message.getString("state")
                if (value == "paused") {
                    // A delayed pause acknowledgement must not undo a subsequent resume.
                    if (!resuming) {
                        paused = true
                        flush()
                        io.stopRecording()
                        io.emit(message)
                    }
                } else if (value == "thinking" || value == "listening") {
                    resuming = false
                    serverState = value
                    if (queue.isEmpty() && !paused) io.emit(message)
                }
            }
            "bound" -> {
                settings.put("thread_id", message.getString("thread_id"))
                io.emit(message)
            }
            "caption", "notice" -> io.emit(message)
            "ended" -> {
                opened = false
                end()
            }
            "error" -> {
                io.emit(message)
                end()
            }
        }
    }

    fun audio(bytes: ByteArray) {
        val id = pendingId ?: return
        pendingId = null
        if (queue.size >= 64 || bytes.size > 1024 * 1024) return end("Voice playback overflow.")
        queue.addLast(Phrase(id, bytes))
        if (queue.size == 1) playNext()
    }

    private fun playNext() {
        val phrase = queue.firstOrNull() ?: return state(serverState)
        io.play(phrase.bytes, started = {
            if (queue.firstOrNull() === phrase) state("speaking")
        }, completed = {
            if (queue.firstOrNull() === phrase) {
                queue.removeFirst()
                io.send(event("heard").put("id", phrase.id))
                playNext()
            }
        })
    }

    fun disconnected(retryable: Boolean): Long? {
        opened = false
        ready = false
        if (ended) return null
        if (!retryable || retries >= 8) {
            end("Voice connection closed. Check your sign-in and try again.")
            return null
        }
        flush()
        io.stopRecording()
        state(if (paused) "paused" else "reconnecting")
        return minOf(8000L, 1000L shl retries++)
    }

    /** The page made this chat from the blank one the call began in. */
    fun bind(thread: String) {
        if (ended || !settings.isNull("thread_id")) return
        settings.put("thread_id", thread)
        if (opened) io.send(event("bind").put("thread_id", thread))
    }

    /** The connection held for a while: a later drop gets every retry again. */
    fun stable() {
        if (ready) retries = 0
    }

    fun end(error: String? = null) {
        if (ended) return
        ended = true
        flush()
        io.stopRecording()
        if (opened) io.send(event("end"))
        if (error != null) io.emit(event("error").put("text", error))
        io.emit(event("ended"))
        io.finish()
    }
}
