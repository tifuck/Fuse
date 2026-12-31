package dev.fuse.mobile

import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.UUID

class CallTest {
    private class Fake : CallIO {
        val sent = mutableListOf<JSONObject>()
        val events = mutableListOf<JSONObject>()
        val played = mutableListOf<Byte>()
        var recording = false
        var completed: (() -> Unit)? = null
        var closed = false
        val state get() = events.last().getString("state")
        override fun send(message: JSONObject) { sent.add(JSONObject(message.toString())) }
        override fun emit(message: JSONObject) { events.add(message) }
        override fun record() { recording = true }
        override fun stopRecording() { recording = false }
        override fun play(bytes: ByteArray, started: () -> Unit, completed: () -> Unit) {
            assertNull(this.completed)
            played.add(bytes.single())
            this.completed = completed
            started()
        }
        fun drain() {
            val callback = checkNotNull(completed)
            completed = null
            callback()
        }
        override fun silence() { completed = null }
        override fun finish() { closed = true }
    }

    private val io = Fake()
    private val call = Call(event("start").put("model", "chosen").put("thread_id", JSONObject.NULL), io)
    private fun open() {
        call.open()
        assertFalse(io.recording)
        call.receive(event("ready"))
    }
    private fun phrase(id: Int) {
        call.receive(event("audio").put("id", id))
        call.audio(byteArrayOf(id.toByte()))
    }

    @Test fun loudnessReadsSignedLittleEndianSamples() {
        assertEquals(0.5, loudness(byteArrayOf(0, 64, 0, -64).toByteString()), 0.0)
        assertEquals(0.0, loudness(ByteArray(4).toByteString()), 0.0)
    }

    @Test fun playbackOverridesEarlyListeningAndAcknowledgesOnlyCompletion() {
        open()
        phrase(1)
        phrase(2)
        call.receive(event("state").put("state", "listening"))
        assertTrue(io.recording)
        assertEquals("speaking", io.state)
        assertEquals(listOf<Byte>(1), io.played)
        assertEquals(1, io.sent.size)
        io.drain()
        assertEquals("speaking", io.state)
        assertEquals(listOf<Byte>(1, 2), io.played)
        io.drain()
        assertEquals("listening", io.state)
        assertEquals(listOf(1, 2), io.sent.filter { it.getString("type") == "heard" }.map { it.getInt("id") })
    }

    @Test fun interruptDiscardsEveryPhraseAndStaleMediaCallbacks() {
        open()
        phrase(7)
        phrase(8)
        val stale = checkNotNull(io.completed)
        call.receive(event("interrupt"))
        assertNull(io.completed)
        phrase(7)
        stale()
        assertEquals(1, io.sent.size)
        io.drain()
        assertEquals(listOf<Byte>(7, 7), io.played)
        assertEquals(2, io.sent.size)
    }

    @Test fun pauseAndBoundThreadSurviveReconnectWithoutReplayingAudio() {
        open()
        val id = io.sent.first().getString("call_id")
        UUID.fromString(id)
        call.receive(event("bound").put("thread_id", "public"))
        phrase(4)
        call.command("pause")
        assertFalse(io.recording)
        assertNull(io.completed)
        assertEquals("paused", io.state)
        assertEquals(1000L, call.disconnected(true))
        open()
        val start = io.sent.last()
        assertEquals("public", start.getString("thread_id"))
        assertEquals("chosen", start.getString("model"))
        assertEquals(id, start.getString("call_id"))
        assertTrue(start.getBoolean("paused"))
        assertFalse(io.recording)
        call.command("resume")
        assertTrue(io.recording)
        assertEquals("listening", io.state)
        assertEquals(listOf("start", "pause", "start", "resume"), io.sent.map { it.getString("type") })
    }

    @Test fun localEndClosesOnceAndNextCallGetsFreshIdentity() {
        open()
        val first = io.sent.first().getString("call_id")
        call.command("end")
        call.command("end")
        assertEquals(listOf("start", "end"), io.sent.map { it.getString("type") })
        assertFalse(io.recording)
        val next = Fake()
        Call(event("start").put("call_id", first).put("other", true), next).open()
        assertNotEquals(first, next.sent.single().getString("call_id"))
        assertFalse(next.sent.single().has("other"))
    }

    @Test fun serverHangupIsFinal() {
        open()
        phrase(3)
        call.receive(event("ended"))
        assertTrue(io.closed)
        assertFalse(io.recording)
        assertNull(io.completed)
        assertNull(call.disconnected(true))
        assertEquals("ended", io.events.last().getString("type"))
    }

    @Test fun fatalErrorDoesNotReconnect() {
        open()
        call.receive(event("error").put("text", "unavailable"))
        assertTrue(io.closed)
        assertNull(call.disconnected(true))
        assertEquals("unavailable", io.events.first { it.has("text") }.getString("text"))
    }

    @Test fun retriesAreBoundedAndOnlyForTransientCloses() {
        for (code in listOf(4401, 4403, 4400, 4404, 4409, 4429, 1000)) assertFalse(retryableClose(code))
        for (code in listOf(1012, 1006, 1001, 1011)) assertTrue(retryableClose(code))
        repeat(7) { assertNotNull(call.disconnected(true)) }
        open()
        call.stable() // the connection held: every retry is available again
        repeat(8) { assertNotNull(call.disconnected(true)) }
        assertNull(call.disconnected(true))
        assertTrue(io.closed)
    }

    @Test fun bridgeOnlyAcceptsSelectedHttpsMainChat() {
        val server = "https://fuse.invalid:8443"
        val page = "$server/chat?t=test"
        assertTrue(trustedChat(server, server, true, page))
        assertFalse(trustedChat(server, server, false, page))
        assertFalse(trustedChat(server, "https://fuse.invalid", true, page))
        assertFalse(trustedChat(server, server, true, "$server/login"))
        assertFalse(trustedChat(server, server, true, "https://other.invalid/chat"))
        assertNull(origin("http://fuse.invalid"))
        assertNull(origin("https://user@fuse.invalid"))
        assertNull(origin("https://*.invalid"))
    }
}
