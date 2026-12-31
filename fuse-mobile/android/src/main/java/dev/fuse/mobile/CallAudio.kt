package dev.fuse.mobile

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaDataSource
import android.media.MediaPlayer
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.os.Handler
import android.os.Process
import okio.ByteString
import okio.ByteString.Companion.toByteString
import kotlin.concurrent.thread

private class Mp3(private val bytes: ByteArray) : MediaDataSource() {
    override fun getSize() = bytes.size.toLong()
    override fun close() = Unit
    override fun readAt(position: Long, buffer: ByteArray, offset: Int, size: Int): Int {
        if (position < 0 || position >= bytes.size) return -1
        val count = minOf(size, bytes.size - position.toInt())
        bytes.copyInto(buffer, offset, position.toInt(), position.toInt() + count)
        return count
    }
}

internal class CallAudio(
    private val context: Context,
    private val main: Handler,
    private val pause: () -> Unit,
    private val failed: () -> Unit,
) : AudioDeviceCallback() {
    private val manager = context.getSystemService(AudioManager::class.java)!!
    private val attributes = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
    private val focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT)
        .setAudioAttributes(attributes).setWillPauseWhenDucked(true)
        .setOnAudioFocusChangeListener({ change -> if (change < 0) pause() }, main).build()
    private val headsets = setOf(AudioDeviceInfo.TYPE_BLE_HEADSET, AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
        AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_WIRED_HEADPHONES, AudioDeviceInfo.TYPE_USB_HEADSET)
    private var selected: Int? = null
    private var focused = false
    @Volatile private var recorder: AudioRecord? = null
    private var echo: AcousticEchoCanceler? = null
    private var player: MediaPlayer? = null

    private fun route() {
        val choices = manager.availableCommunicationDevices
        val headset = choices.firstOrNull { it.type in headsets }
        val device = headset ?: choices.firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
        if (device != null && manager.setCommunicationDevice(device)) selected = headset?.id
    }

    override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>) {
        if (recorder != null && addedDevices.any { it.type in headsets }) route()
    }

    override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>) {
        if (removedDevices.any { it.id == selected }) pause()
    }

    fun start(send: (ByteString) -> Unit) {
        check(context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED)
        check(manager.requestAudioFocus(focus) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        focused = true
        manager.mode = AudioManager.MODE_IN_COMMUNICATION
        manager.registerAudioDeviceCallback(this, main)
        route()
        val mono = AudioFormat.CHANNEL_IN_MONO
        val pcm = AudioFormat.ENCODING_PCM_16BIT
        val min = AudioRecord.getMinBufferSize(16000, mono, pcm)
        check(min > 0)
        val mic = AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION, 16000, mono, pcm, maxOf(min, 5120))
        recorder = mic
        check(mic.state == AudioRecord.STATE_INITIALIZED)
        if (AcousticEchoCanceler.isAvailable()) {
            echo = AcousticEchoCanceler.create(mic.audioSessionId)
            echo?.setEnabled(true)
        }
        mic.startRecording()
        check(mic.recordingState == AudioRecord.RECORDSTATE_RECORDING)
        thread(name = "Fuse microphone") {
            Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO)
            // Android PCM16 is little endian. Only deliver complete 40 ms frames from this recorder.
            val frame = ByteArray(1280)
            while (recorder === mic) {
                val n = runCatching { mic.read(frame, 0, frame.size, AudioRecord.READ_BLOCKING) }.getOrDefault(-1)
                if (n != frame.size) {
                    main.post { if (recorder === mic) failed() }
                    break
                }
                val bytes = frame.toByteString()
                main.post { if (recorder === mic) send(bytes) }
            }
        }
    }

    fun stop() {
        if (!focused) return
        focused = false
        val mic = recorder
        recorder = null
        runCatching { mic?.stop() }
        echo?.release()
        echo = null
        mic?.release()
        manager.unregisterAudioDeviceCallback(this)
        manager.clearCommunicationDevice()
        selected = null
        manager.mode = AudioManager.MODE_NORMAL
        manager.abandonAudioFocusRequest(focus)
    }

    fun play(bytes: ByteArray, started: () -> Unit, completed: () -> Unit) {
        val next = MediaPlayer()
        player = next
        next.setAudioAttributes(attributes)
        next.setDataSource(Mp3(bytes))
        next.setOnPreparedListener {
            if (player === it) {
                runCatching { it.start(); started() }.onFailure { failed() }
            }
        }
        next.setOnCompletionListener {
            if (player === it) {
                silence()
                completed()
            }
        }
        next.setOnErrorListener { broken, _, _ ->
            if (player === broken) failed()
            true
        }
        next.prepareAsync()
    }

    fun silence() {
        val old = player
        player = null
        old?.release()
    }
}
