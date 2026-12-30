@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package com.remotehand.agent

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.selects.onTimeout
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.selects.select
import kotlinx.serialization.json.JsonObject
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.util.ArrayDeque
import java.util.concurrent.TimeUnit
import kotlin.math.min
import kotlin.random.Random

enum class LinkStatus { NOT_CONFIGURED, CONNECTING, CONNECTED, DISCONNECTED, AUTH_FAILED }

data class LinkState(
    val status: LinkStatus = LinkStatus.DISCONNECTED,
    val detail: String? = null,
    val since: Long = System.currentTimeMillis(),
    val nextRetryAt: Long? = null,
    /** Increases with every connection attempt. */
    val attempt: Int = 0,
)

/**
 * Keeps one outbound WebSocket to the server alive: hello/welcome handshake,
 * exponential backoff (1 s → 60 s), WebSocket pings every 30 s, immediate retry
 * when the network comes back, and an outbox for results produced while offline.
 */
class AgentConnection(
    private val context: Context,
    private val scope: CoroutineScope,
    private val onMessage: (JsonObject) -> Unit,
    private val onAuthenticated: () -> Unit,
) {
    private val prefs = Prefs(context)
    private val _state = MutableStateFlow(LinkState())
    val state: StateFlow<LinkState> = _state.asStateFlow()

    private val client = OkHttpClient.Builder()
        .pingInterval(30, TimeUnit.SECONDS)
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    @Volatile private var socket: WebSocket? = null
    @Volatile private var authenticated = false
    @Volatile private var attempt = 0
    private val outbox = ArrayDeque<String>()
    private val wake = Channel<Unit>(Channel.CONFLATED)
    private var loop: Job? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    val isConnected: Boolean get() = authenticated

    fun start() {
        if (loop?.isActive == true) {
            reconnectNow()
            return
        }
        registerNetworkCallback()
        loop = scope.launch { runLoop() }
    }

    fun stop() {
        loop?.cancel()
        loop = null
        socket?.close(1000, "agent stopped")
        socket = null
        authenticated = false
        unregisterNetworkCallback()
        _state.value = LinkState(LinkStatus.DISCONNECTED, "stopped", attempt = attempt)
    }

    /**
     * Drop the current socket (if any) and connect again right away, e.g. after a settings
     * change. cancel() rather than close(): close() does nothing for an attempt whose HTTP
     * upgrade is still waiting for an answer, and that is exactly the attempt to abandon.
     */
    fun reconnectNow() {
        socket?.cancel()
        wake.trySend(Unit)
    }

    /**
     * Send a message. If not connected and [buffer] is true, it is queued and
     * delivered after the next successful handshake.
     */
    fun send(msg: JsonObject, buffer: Boolean = false): Boolean {
        val text = msg.toString()
        val ws = socket
        if (authenticated && ws != null && ws.send(text)) return true
        if (buffer) {
            synchronized(outbox) {
                outbox.addLast(text)
                while (outbox.size > MAX_OUTBOX) outbox.removeFirst()
            }
            Log.i(TAG, "queued ${msg.type} until reconnect")
        }
        return false
    }

    private fun flushOutbox(ws: WebSocket) {
        synchronized(outbox) {
            while (outbox.isNotEmpty()) {
                if (!ws.send(outbox.first())) return
                outbox.removeFirst()
            }
        }
    }

    // -- connection loop -------------------------------------------------------

    private sealed interface Event {
        data object Opened : Event
        data object Welcome : Event
        data class Closed(val code: Int, val reason: String) : Event
        data class Failed(val error: String) : Event
    }

    private suspend fun runLoop() {
        var backoffMs = MIN_BACKOFF_MS
        while (scope.isActive) {
            if (!prefs.enabled || !prefs.isConfigured) {
                _state.value = LinkState(LinkStatus.NOT_CONFIGURED, "Enter server URL, name and token", attempt = attempt)
                wake.receive()
                continue
            }
            attempt++
            _state.value = LinkState(LinkStatus.CONNECTING, prefs.serverUrl, attempt = attempt)
            val startedAt = System.currentTimeMillis()
            val outcome = connectOnce()
            val lived = System.currentTimeMillis() - startedAt

            // A connection that stayed up for a while resets the backoff.
            if (lived > 60_000) backoffMs = MIN_BACKOFF_MS
            val authFailed = outcome is Event.Closed && outcome.code == Protocol.CLOSE_AUTH_FAILED
            if (authFailed) backoffMs = MAX_BACKOFF_MS

            val jitter = Random.nextLong(0, backoffMs / 4 + 1)
            val wait = backoffMs + jitter
            val detail = when (outcome) {
                is Event.Closed -> "closed (${outcome.code}) ${outcome.reason}".trim()
                is Event.Failed -> outcome.error
                else -> null
            }
            _state.value = LinkState(
                if (authFailed) LinkStatus.AUTH_FAILED else LinkStatus.DISCONNECTED,
                if (authFailed) "Server rejected the device name or token" else detail,
                nextRetryAt = System.currentTimeMillis() + wait,
                attempt = attempt,
            )
            Log.i(TAG, "disconnected: $detail; retry in ${wait}ms")
            // Wait for the backoff, or wake up early on network change / settings change.
            select<Unit> {
                wake.onReceive { backoffMs = MIN_BACKOFF_MS }
                onTimeout(wait) { backoffMs = min(backoffMs * 2, MAX_BACKOFF_MS) }
            }
        }
    }

    /** Connect, run until the socket closes, and return why it closed. */
    private suspend fun connectOnce(): Event {
        val events = Channel<Event>(Channel.UNLIMITED)
        val request = try {
            Request.Builder().url(prefs.serverUrl).build()
        } catch (e: IllegalArgumentException) {
            return Event.Failed("invalid URL: ${e.message}")
        }
        val listener = object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                webSocket.send(
                    Protocol.hello(prefs.deviceName, prefs.token, appVersion(context),
                        android.os.Build.VERSION.SDK_INT).toString()
                )
                events.trySend(Event.Opened)
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                val msg = Protocol.parse(text) ?: return
                if (msg.type == "welcome") {
                    authenticated = true
                    _state.value = LinkState(LinkStatus.CONNECTED, prefs.serverUrl, attempt = attempt)
                    Log.i(TAG, "connected and authenticated")
                    flushOutbox(webSocket)
                    onAuthenticated()
                    events.trySend(Event.Welcome)
                    return
                }
                try {
                    onMessage(msg)
                } catch (e: Exception) {
                    Log.e(TAG, "error handling ${msg.type}", e)
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(code, null)
                events.trySend(Event.Closed(code, reason))
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                events.trySend(Event.Closed(code, reason))
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                val why = response?.let { "HTTP ${it.code}" } ?: t.message ?: t.javaClass.simpleName
                events.trySend(Event.Failed(why))
            }
        }
        val ws = client.newWebSocket(request, listener)
        socket = ws
        // The upgrade request and the hello/welcome exchange have no timeout of their own
        // (readTimeout is 0 for the long-lived socket, pings only start once it is open), so
        // an answer that never comes would leave us "Connecting…" forever. Give it a deadline.
        val deadline = System.currentTimeMillis() + HANDSHAKE_TIMEOUT_MS
        try {
            while (true) {
                val e = if (authenticated) events.receive() else {
                    val left = deadline - System.currentTimeMillis()
                    (if (left > 0) withTimeoutOrNull(left) { events.receive() } else null)
                        ?: return Event.Failed("no answer from the server within ${HANDSHAKE_TIMEOUT_MS / 1000} s")
                }
                when (e) {
                    is Event.Opened, is Event.Welcome -> continue
                    else -> return e
                }
            }
        } finally {
            authenticated = false
            if (socket === ws) socket = null
            ws.cancel()
        }
    }

    // -- network changes -------------------------------------------------------

    private fun registerNetworkCallback() {
        if (networkCallback != null) return
        val cm = context.getSystemService(ConnectivityManager::class.java) ?: return
        val cb = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                if (!authenticated) wake.trySend(Unit)
            }
        }
        try {
            cm.registerDefaultNetworkCallback(cb)
            networkCallback = cb
        } catch (e: Exception) {
            Log.w(TAG, "could not watch network changes", e)
        }
    }

    private fun unregisterNetworkCallback() {
        val cb = networkCallback ?: return
        try {
            context.getSystemService(ConnectivityManager::class.java)?.unregisterNetworkCallback(cb)
        } catch (_: Exception) {
        }
        networkCallback = null
    }

    companion object {
        private const val TAG = "RH.Connection"
        const val MIN_BACKOFF_MS = 1_000L
        const val MAX_BACKOFF_MS = 60_000L
        const val HANDSHAKE_TIMEOUT_MS = 30_000L
        private const val MAX_OUTBOX = 200

        fun appVersion(context: Context): String = try {
            context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "?"
        } catch (_: Exception) {
            "?"
        }
    }
}
