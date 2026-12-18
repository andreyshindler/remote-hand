package com.remotehand.agent

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.provider.Settings
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive

/** Process-wide singleton wiring the connection, the flow engine and request handlers. */
class Agent private constructor(private val app: Context) {
    val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    val connection = AgentConnection(app, scope, ::onMessage, ::onAuthenticated)
    val engine = FlowEngine(app, scope, connection)
    private val waker = ScreenWaker(app)

    init {
        scope.launch {
            while (isActive) {
                delay(5 * 60_000L)
                if (connection.isConnected) sendStatus()
            }
        }
    }

    private fun onAuthenticated() = sendStatus()

    fun sendStatus() {
        val battery = app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = battery?.let {
            val l = it.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
            val s = it.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
            if (l >= 0 && s > 0) l * 100 / s else null
        }
        val plugged = battery?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0)?.let { it != 0 }
        connection.send(Protocol.status(isAccessibilityEnabled(app), level, plugged, engine.busy))
    }

    private fun onMessage(msg: JsonObject) {
        when (msg.type) {
            "ping" -> connection.send(Protocol.pong())
            "run_flow" -> {
                val runId = msg["run_id"]?.jsonPrimitive?.contentOrNull ?: return
                val flow = try {
                    Protocol.json.decodeFromJsonElement(FlowSpec.serializer(), msg["flow"] as JsonObject)
                } catch (e: Exception) {
                    connection.send(Protocol.flowResult(runId, false, null, "bad flow: ${e.message}", null), buffer = true)
                    return
                }
                engine.start(runId, flow)
            }
            "abort" -> engine.abort(msg["run_id"]?.jsonPrimitive?.contentOrNull)
            "confirm_response" -> {
                val runId = msg["run_id"]?.jsonPrimitive?.contentOrNull ?: return
                val approved = msg["approved"]?.jsonPrimitive?.booleanOrNull ?: false
                engine.onConfirmResponse(runId, approved)
            }
            "screenshot_req" -> {
                val reqId = msg["req_id"]?.jsonPrimitive?.contentOrNull ?: return
                scope.launch { answerScreenshot(reqId) }
            }
            "dump_ui_req" -> {
                val reqId = msg["req_id"]?.jsonPrimitive?.contentOrNull ?: return
                scope.launch { answerDump(reqId) }
            }
            else -> Log.d(TAG, "ignoring message ${msg.type}")
        }
    }

    private suspend fun wakeForRequest(hand: HandService) {
        if (engine.busy) return // the running flow already holds the screen on
        try {
            waker.wake(hand, holdMs = 60_000)
        } catch (e: ActionException) {
            Log.w(TAG, "wake before request: ${e.message}")
        }
    }

    private suspend fun answerScreenshot(reqId: String) {
        val hand = HandService.instance
        if (hand == null) {
            connection.send(Protocol.screenshot(reqId, null, NO_ACCESSIBILITY))
            return
        }
        wakeForRequest(hand)
        try {
            connection.send(Protocol.screenshot(reqId, hand.screenshotB64(), null))
        } catch (e: Exception) {
            connection.send(Protocol.screenshot(reqId, null, e.message ?: "screenshot failed"))
        }
    }

    private suspend fun answerDump(reqId: String) {
        val hand = HandService.instance
        if (hand == null) {
            connection.send(Protocol.uiDump(reqId, null, NO_ACCESSIBILITY))
            return
        }
        wakeForRequest(hand)
        try {
            val tree = UiFinder.dumpWindows(hand.allWindows(), hand.rootInActiveWindow, hand.screenSize())
            connection.send(Protocol.uiDump(reqId, tree, null))
        } catch (e: Exception) {
            connection.send(Protocol.uiDump(reqId, null, e.message ?: "dump failed"))
        }
    }

    companion object {
        private const val TAG = "RH.Agent"
        private const val NO_ACCESSIBILITY =
            "Accessibility service is not enabled on the device (Settings → Accessibility → RemoteHand)"

        @SuppressLint("StaticFieldLeak") // holds the application context only
        @Volatile private var instance: Agent? = null

        fun get(context: Context): Agent =
            instance ?: synchronized(this) {
                instance ?: Agent(context.applicationContext).also { instance = it }
            }

        /** True if HandService is enabled in system settings (even if not bound yet). */
        fun isAccessibilityEnabled(context: Context): Boolean {
            if (HandService.instance != null) return true
            val enabled = Settings.Secure.getString(
                context.contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES
            ) ?: return false
            val me = "${context.packageName}/${HandService::class.java.name}"
            val meShort = "${context.packageName}/.HandService"
            return enabled.split(':').any { it.equals(me, true) || it.equals(meShort, true) }
        }
    }
}
