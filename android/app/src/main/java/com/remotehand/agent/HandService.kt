package com.remotehand.agent

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Path
import android.os.Build
import android.util.Base64
import android.util.DisplayMetrics
import android.util.Log
import android.view.Display
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import androidx.annotation.RequiresApi
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.suspendCancellableCoroutine
import java.io.ByteArrayOutputStream
import java.util.concurrent.Executors
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlin.math.max
import kotlin.math.roundToInt

class ActionException(message: String) : Exception(message)

/**
 * The accessibility service that performs UI actions inside other apps.
 * The system binds it once the user enables it in Settings → Accessibility.
 */
class HandService : AccessibilityService() {

    companion object {
        private const val TAG = "RH.Hand"

        @Volatile
        var instance: HandService? = null
            private set

        private val _running = MutableStateFlow(false)
        val running: StateFlow<Boolean> = _running

        private val screenshotExecutor = Executors.newSingleThreadExecutor()
    }

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        _running.value = true
        Log.i(TAG, "accessibility service connected")
        // Accessibility services are (re)bound after boot: make sure the agent runs too.
        if (Prefs(this).enabled) AgentService.start(this)
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // We poll the window tree when needed instead of reacting to events.
    }

    override fun onInterrupt() {}

    override fun onUnbind(intent: Intent?): Boolean {
        clear()
        return super.onUnbind(intent)
    }

    override fun onDestroy() {
        clear()
        super.onDestroy()
    }

    private fun clear() {
        if (instance === this) instance = null
        _running.value = false
    }

    // -- windows ----------------------------------------------------------------

    /** Window roots to search, topmost first (dialogs before the app below them). Excludes the keyboard. */
    fun roots(): List<AccessibilityNodeInfo> {
        val ws = try {
            windows
        } catch (e: Exception) {
            emptyList<AccessibilityWindowInfo>()
        }
        val list = ws
            .filter { it.type != AccessibilityWindowInfo.TYPE_INPUT_METHOD &&
                it.type != AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY }
            .sortedByDescending { it.layer }
            .mapNotNull { it.root }
        if (list.isNotEmpty()) return list
        return listOfNotNull(rootInActiveWindow)
    }

    fun allWindows(): List<AccessibilityWindowInfo> = try {
        windows.sortedByDescending { it.layer }
    } catch (e: Exception) {
        emptyList()
    }

    fun activePackage(): String? = rootInActiveWindow?.packageName?.toString()
        ?: allWindows().firstOrNull { it.isActive }?.root?.packageName?.toString()

    fun screenSize(): Pair<Int, Int> {
        val wm = getSystemService(WindowManager::class.java)
        return if (Build.VERSION.SDK_INT >= 30) {
            val b = wm.maximumWindowMetrics.bounds
            b.width() to b.height()
        } else {
            val dm = DisplayMetrics()
            @Suppress("DEPRECATION")
            wm.defaultDisplay.getRealMetrics(dm)
            dm.widthPixels to dm.heightPixels
        }
    }

    // -- gestures -----------------------------------------------------------------

    suspend fun tap(x: Float, y: Float, durationMs: Long = 60): Boolean {
        val path = Path().apply { moveTo(x, y) }
        return gesture(path, durationMs)
    }

    suspend fun swipe(x1: Float, y1: Float, x2: Float, y2: Float, durationMs: Long): Boolean {
        val path = Path().apply { moveTo(x1, y1); lineTo(x2, y2) }
        return gesture(path, durationMs)
    }

    private suspend fun gesture(path: Path, durationMs: Long): Boolean =
        suspendCancellableCoroutine { cont ->
            val stroke = GestureDescription.StrokeDescription(path, 0, max(1L, durationMs))
            val g = GestureDescription.Builder().addStroke(stroke).build()
            val ok = dispatchGesture(g, object : GestureResultCallback() {
                override fun onCompleted(gestureDescription: GestureDescription?) {
                    if (cont.isActive) cont.resume(true)
                }

                override fun onCancelled(gestureDescription: GestureDescription?) {
                    if (cont.isActive) cont.resume(false)
                }
            }, null)
            if (!ok && cont.isActive) cont.resume(false)
        }

    // -- screenshots ----------------------------------------------------------------

    /** JPEG of the screen as base64. Requires Android 11 (API 30). */
    suspend fun screenshotB64(maxDim: Int = 1600, quality: Int = 75): String {
        if (Build.VERSION.SDK_INT < 30) throw ActionException("screenshots need Android 11 or newer")
        var lastError: Exception? = null
        repeat(4) { attempt ->
            try {
                val bytes = takeJpeg(maxDim, quality)
                return Base64.encodeToString(bytes, Base64.NO_WRAP)
            } catch (e: ScreenshotTooSoon) {
                lastError = e
                delay(400L * (attempt + 1))
            }
        }
        throw ActionException(lastError?.message ?: "screenshot failed")
    }

    private class ScreenshotTooSoon : Exception("screenshot requested too soon after the previous one")

    @RequiresApi(30)
    private suspend fun takeJpeg(maxDim: Int, quality: Int): ByteArray =
        suspendCancellableCoroutine { cont ->
            takeScreenshot(Display.DEFAULT_DISPLAY, screenshotExecutor, object : TakeScreenshotCallback {
                override fun onSuccess(result: ScreenshotResult) {
                    try {
                        val hb = result.hardwareBuffer
                        val hw = Bitmap.wrapHardwareBuffer(hb, result.colorSpace)
                        val soft = hw?.copy(Bitmap.Config.ARGB_8888, false)
                        hw?.recycle()
                        hb.close()
                        if (soft == null) {
                            cont.resumeWithException(ActionException("could not read the screenshot buffer"))
                            return
                        }
                        val scale = maxDim.toFloat() / max(soft.width, soft.height)
                        val bmp = if (scale < 1f) {
                            Bitmap.createScaledBitmap(
                                soft, (soft.width * scale).roundToInt(), (soft.height * scale).roundToInt(), true
                            ).also { soft.recycle() }
                        } else soft
                        val out = ByteArrayOutputStream()
                        bmp.compress(Bitmap.CompressFormat.JPEG, quality, out)
                        bmp.recycle()
                        if (cont.isActive) cont.resume(out.toByteArray())
                    } catch (e: Exception) {
                        if (cont.isActive) cont.resumeWithException(ActionException("screenshot failed: ${e.message}"))
                    }
                }

                override fun onFailure(errorCode: Int) {
                    if (!cont.isActive) return
                    if (errorCode == ERROR_TAKE_SCREENSHOT_INTERVAL_TIME_SHORT) {
                        cont.resumeWithException(ScreenshotTooSoon())
                    } else {
                        cont.resumeWithException(ActionException("screenshot failed (error $errorCode)"))
                    }
                }
            })
        }
}
